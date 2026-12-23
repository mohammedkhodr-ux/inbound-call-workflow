// Start the built server (`.output/`) and render `/`, every route without a parameter, the pages
// they link to, and an unknown path for the not-found page; exit 1 when one answers with a 5xx or a
// component on it threw while the server rendered it. The server prints each error's stack.
//
// Unit tests run components in jsdom and the build only bundles them: neither renders a page on the
// server. A route whose module throws when it loads, or whose server render fails, passes both and
// breaks only once deployed. `web:check` runs this after `web:build`, in a few seconds.
import { spawn } from "node:child_process";
import { once } from "node:events";
import { readFileSync } from "node:fs";
import { createServer } from "node:net";
import { fileURLToPath } from "node:url";

import { parseSync } from "vite-plus";
import { z } from "zod";

const SERVER_ENTRY = fileURLToPath(
  new URL("../.output/server/index.mjs", import.meta.url)
);

/** Written by the TanStack Start plugin, the build included. */
const ROUTE_TREE = fileURLToPath(
  new URL("../src/routeTree.gen.ts", import.meta.url)
);

/** The interface of the route tree that lists each path a link can lead to. */
const LINKABLE_PATHS = "FileRoutesByTo";

const READY_TIMEOUT_MS = 15_000;

const PAGE_TIMEOUT_MS = 30_000;

const NOT_FOUND_PATH = "/__smoke-check-unknown-page";

/** Where the crawl stops, so pages that link to endless variants of themselves (`?page=N`) end. */
const MAX_PAGES = 200;

/**
 * What React writes where a component threw during the server render, while the page still answers
 * 200 and the browser renders that part again or shows the error screen: a boundary marked as
 * failed, or, for one whose fallback had already streamed, the call that marks it failed.
 */
const SERVER_RENDER_ERROR_MARKERS = ["<!--$!-->", '$RX("'];

/** The runtime the deployed image starts the server with, else this one. */
const SERVER_RUNTIME = Bun.which("node") ?? process.execPath;

const freePort = async (): Promise<number> => {
  const probe = createServer().listen(0, "127.0.0.1");
  await once(probe, "listening");
  const { port } = z.object({ port: z.number() }).parse(probe.address());
  probe.close();

  return port;
};

const waitUntilServing = async (
  origin: string,
  deadline: number
): Promise<void> => {
  try {
    await fetch(origin, {
      redirect: "manual",
      signal: AbortSignal.timeout(Math.max(deadline - Date.now(), 1)),
    });
  } catch (error) {
    if (Date.now() > deadline) {
      throw new Error(
        `The built server did not answer on ${origin} within ${String(READY_TIMEOUT_MS / 1000)}s.`,
        { cause: error }
      );
    }

    await Bun.sleep(100);

    await waitUntilServing(origin, deadline);
  }
};

/** How a page reads in the report: its path and query. */
const pathOf = (href: string): string => {
  const { pathname, search } = new URL(href);

  return `${pathname}${search}`;
};

/**
 * Every path of the route tree without a parameter (`$`), so a page no link leads to yet renders
 * too. A route tree without the interface fails the check rather than skipping those pages.
 */
const routePaths = (): string[] => {
  const { program, errors } = parseSync(
    ROUTE_TREE,
    readFileSync(ROUTE_TREE, "utf-8")
  );

  if (errors.length > 0) {
    throw new Error(
      `${ROUTE_TREE} does not parse: ${errors.map(({ message }) => message).join("; ")}`
    );
  }

  const members = program.body.flatMap((statement) =>
    statement.type === "ExportNamedDeclaration" &&
    statement.declaration?.type === "TSInterfaceDeclaration" &&
    statement.declaration.id.name === LINKABLE_PATHS
      ? [statement.declaration.body.body]
      : []
  );

  if (members.length === 0) {
    throw new Error(`${ROUTE_TREE} declares no ${LINKABLE_PATHS} interface.`);
  }

  const paths = z
    .array(z.string())
    .parse(
      members
        .flat()
        .flatMap((member) =>
          member.type === "TSPropertySignature" && member.key.type === "Literal"
            ? [member.key.value]
            : []
        )
    );

  return paths.filter((path) => !path.includes("$"));
};

/** `url` without its fragment, as the crawl queues it, when it is on `origin`. */
const onOrigin = (url: URL | null, origin: string): string[] => {
  if (url?.origin !== origin) {
    return [];
  }

  url.hash = "";

  return [url.href];
};

/** The pages on `origin` that `html` links to, resolved against the page's own URL. */
const linksIn = async (
  html: string,
  base: string,
  origin: string
): Promise<string[]> => {
  const links: string[] = [];

  await new HTMLRewriter()
    .on("a[href]", {
      element(anchor) {
        const href = anchor.getAttribute("href");

        links.push(
          ...onOrigin(href === null ? null : URL.parse(href, base), origin)
        );
      },
    })
    .transform(new Response(html))
    .arrayBuffer();

  return links;
};

const fetchFailureSchema = z.object({ name: z.string(), message: z.string() });

/** Why a page could not be fetched or read, in the report's words. */
const reasonOf = ({
  name,
  message,
}: z.infer<typeof fetchFailureSchema>): string =>
  name === "TimeoutError"
    ? `did not answer within ${String(PAGE_TIMEOUT_MS / 1000)}s`
    : `could not be fetched: ${message}`;

/**
 * The failures `page` shows and the pages it leads to: a redirect's target when it stays on
 * `origin`, else the links in its HTML.
 */
const inspect = async (href: string, origin: string, page: Response) => {
  const failures =
    page.status >= 500
      ? [`${pathOf(href)} answered ${String(page.status)}`]
      : [];

  const location = page.headers.get("location");

  if (location !== null) {
    return { failures, links: onOrigin(URL.parse(location, href), origin) };
  }

  if (page.headers.get("content-type")?.startsWith("text/html") !== true) {
    return { failures, links: [] };
  }

  const html = await page.text();

  if (SERVER_RENDER_ERROR_MARKERS.some((marker) => html.includes(marker))) {
    failures.push(`${pathOf(href)} threw while the server rendered it`);
  }

  return { failures, links: await linksIn(html, href, origin) };
};

const visit = async (href: string, origin: string) => {
  try {
    const page = await fetch(href, {
      redirect: "manual",
      signal: AbortSignal.timeout(PAGE_TIMEOUT_MS),
    });

    return await inspect(href, origin, page);
  } catch (error) {
    const failure = fetchFailureSchema.safeParse(error);

    const reason = failure.success
      ? reasonOf(failure.data)
      : "could not be fetched";

    return { failures: [`${pathOf(href)} ${reason}`], links: [] };
  }
};

/**
 * Visits `hrefs` side by side, then the pages they link to that `seen` lacks, until none is left or
 * `seen` holds `MAX_PAGES`.
 */
const crawl = async (
  hrefs: readonly string[],
  origin: string,
  seen: Set<string>
): Promise<string[]> => {
  const visits = await Promise.all(
    hrefs.map(async (href) => await visit(href, origin))
  );

  const unseen = [...new Set(visits.flatMap(({ links }) => links))]
    .filter((link) => !seen.has(link))
    .slice(0, Math.max(MAX_PAGES - seen.size, 0));

  for (const link of unseen) {
    seen.add(link);
  }

  const failures = visits.flatMap((result) => result.failures);

  return unseen.length === 0
    ? failures
    : [...failures, ...(await crawl(unseen, origin, seen))];
};

const port = await freePort();

const origin = `http://127.0.0.1:${String(port)}`;

const server = spawn(SERVER_RUNTIME, [SERVER_ENTRY], {
  env: { ...process.env, HOST: "127.0.0.1", PORT: String(port) },
  stdio: ["ignore", "inherit", "inherit"],
});

try {
  await waitUntilServing(origin, Date.now() + READY_TIMEOUT_MS);

  const seen = new Set(
    ["/", ...routePaths(), NOT_FOUND_PATH].map(
      (path) => new URL(path, origin).href
    )
  );

  const failures = await crawl([...seen], origin, seen);

  if (seen.size >= MAX_PAGES) {
    console.log(
      `[smoke] stopped following links at ${String(MAX_PAGES)} pages`
    );
  }

  if (failures.length > 0) {
    console.error(
      `[smoke] ${String(failures.length)} of ${String(seen.size)} pages failed to render:\n${failures.join("\n")}`
    );
    process.exitCode = 1;
  } else {
    console.log(`[smoke] ${String(seen.size)} pages rendered`);
  }
} finally {
  server.kill();
}
