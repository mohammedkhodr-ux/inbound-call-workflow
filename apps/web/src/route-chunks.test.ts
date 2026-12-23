import { afterAll, beforeAll, describe, expect, test } from "bun:test";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { tanstackStart } from "@tanstack/react-start/plugin/vite";
import { createServer, parseSync } from "vite-plus";
import type { Plugin, ViteDevServer } from "vite-plus";

// oxlint-disable-next-line no-restricted-imports -- the build's plugins live beside `src/`, outside the alias
import appPlugins from "../vite-plugins/tanstack-start";

// The app's pinned TanStack Start code splitter and the plugin that swaps the loader it imports,
// run on route files as the dev server runs them. A splitter upgrade that changes what it writes
// fails here rather than leaving a page that reloads offline when its chunk is gone.

/** `apps/web`: the fixture app lives under it so that its imports resolve the app's packages. */
const WEB_ROOT = fileURLToPath(new URL("../", import.meta.url));
const LAZY_ROUTE = fileURLToPath(new URL("lazy-route.ts", import.meta.url));

const FIXTURE_FILES = {
  "router.tsx": `import { createRouter } from "@tanstack/react-router";

import { routeTree } from "./routeTree.gen";

export const getRouter = () => createRouter({ routeTree });
`,
  "routes/__root.tsx": `import { createRootRoute, Outlet } from "@tanstack/react-router";

export const Route = createRootRoute({ component: () => <Outlet /> });
`,
  // The splitter moves the component into a chunk of its own.
  "routes/page.tsx": `import { createFileRoute } from "@tanstack/react-router";

const Page = () => <main>Page</main>;

export const Route = createFileRoute("/page")({ component: Page });
`,
  // The loader imported by the route itself, renamed among other names, after non-ASCII text.
  "routes/renamed.tsx": `// Répertoire, 目录
import { createFileRoute, lazyRouteComponent as loadPage } from "@tanstack/react-router";

const Renamed = () => <main>Renamed</main>;

export const preloadPage = () => loadPage(() => import("./page"), "Route");

export const Route = createFileRoute("/renamed")({ component: Renamed });
`,
  "routes/namespace.tsx": `import * as Router from "@tanstack/react-router";
import { createFileRoute } from "@tanstack/react-router";

export const preloadPage = () => Router.lazyRouteComponent(() => import("./page"), "Route");

export const Route = createFileRoute("/namespace")({ component: () => <main>Namespace</main> });
`,
};

let fixture = "";
let server: ViteDevServer | undefined;

/** Each route module as the plugin left it, by environment and file, before Vite's own rewrites. */
const swapped = new Map<string, string>();

const recordSwapped: Plugin = {
  name: "record-swapped",
  transform(code, id) {
    swapped.set(`${this.environment.name} ${path.basename(id)}`, code);
  },
};

beforeAll(async () => {
  fixture = mkdtempSync(path.join(WEB_ROOT, ".route-chunks-test-"));

  for (const [file, source] of Object.entries(FIXTURE_FILES)) {
    mkdirSync(path.dirname(path.join(fixture, "src", file)), {
      recursive: true,
    });
    writeFileSync(path.join(fixture, "src", file), source);
  }

  server = await createServer({
    root: fixture,
    configFile: false,
    logLevel: "silent",
    server: { middlewareMode: true, hmr: false, watch: null },
    plugins: [tanstackStart(), appPlugins, recordSwapped],
  });
});

afterAll(async () => {
  await server?.close();
  rmSync(fixture, { recursive: true, force: true });
});

/** A route file as the plugin leaves it for the environment. */
const transform = async (
  environment: "client" | "ssr",
  route: string
): Promise<string> => {
  await server?.environments[environment].transformRequest(
    `/src/routes/${route}`
  );

  return swapped.get(`${environment} ${route}`) ?? "";
};

/** Where each binding the module imports under the router's loader name comes from. */
const loaderSources = (code: string): string[] =>
  parseSync("route.js", code).program.body.flatMap((node) =>
    node.type === "ImportDeclaration" &&
    node.specifiers.some(
      (specifier) =>
        specifier.type === "ImportSpecifier" &&
        specifier.imported.type === "Identifier" &&
        specifier.imported.name === "lazyRouteComponent"
    )
      ? [node.source.value]
      : []
  );

// The client gets the splitter's HMR form; the server, like a production build, the plain call.
describe.each(["client", "ssr"] as const)("on the %s", (environment) => {
  test("a split route component loads through the template's loader", async () => {
    const code = await transform(environment, "page.tsx");

    expect(code).toContain("lazyRouteComponent($$splitComponentImporter");
    expect(loaderSources(code)).toEqual([LAZY_ROUTE]);
  });

  test("the loader read through a namespace fails the build", async () => {
    const failure = await transform(environment, "namespace.tsx")
      .then(() => "")
      .catch(String);

    expect(failure).toContain("through a namespace import");
  });
});
