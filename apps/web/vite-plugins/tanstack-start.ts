import path from "node:path";
import { fileURLToPath } from "node:url";

import { Visitor } from "vite-plus";
import type { ESTree, Plugin } from "vite-plus";

/** The package whose `lazyRouteComponent` TanStack Start's code splitter imports. */
const ROUTER = "@tanstack/react-router";

/** The name the router exports its loader for code-split route components under. */
const LOADER = "lazyRouteComponent";

/** The template's loader, a drop-in for the router's (see `src/lazy-route.ts`). */
const LAZY_ROUTE = fileURLToPath(
  new URL("../src/lazy-route.ts", import.meta.url)
);

/** The file routes, which the TanStack Start plugin turns into `src/routeTree.gen.ts`. */
const ROUTES_DIR = fileURLToPath(new URL("../src/routes/", import.meta.url));

/**
 * The route generator's `routeFileIgnorePrefix`, which `vite.config.ts` passes to it: a file or
 * directory under `src/routes/` whose name starts with it is not a route.
 */
export const ROUTE_FILE_IGNORE_PREFIX = "-";

/** True for a file the route generator turns into a route. */
const isFileRoute = (file: string): boolean =>
  file.startsWith(ROUTES_DIR) &&
  /\.[cm]?[jt]sx?$/u.test(file) &&
  !path
    .relative(ROUTES_DIR, file)
    .split(path.sep)
    .some((segment) => segment.startsWith(ROUTE_FILE_IGNORE_PREFIX));

/** The name an identifier or a string literal spells, as `"a"` does in `import { "a" as b }`. */
const nameOf = (node: ESTree.ModuleExportName): string =>
  node.type === "Literal" ? node.value : node.name;

/** The local name `specifier` binds the router's loader to, if it imports the loader. */
const loaderBinding = (
  specifier: ESTree.ImportDeclarationSpecifier
): string | undefined =>
  specifier.type === "ImportSpecifier" && nameOf(specifier.imported) === LOADER
    ? specifier.local.name
    : undefined;

const isRouterImport = (
  node: ESTree.Statement | ESTree.Directive | ESTree.ModuleDeclaration
): node is ESTree.ImportDeclaration =>
  node.type === "ImportDeclaration" && node.source.value === ROUTER;

/** `R.lazyRouteComponent` or `R["lazyRouteComponent"]`, for a namespace `R` in `namespaces`. */
const readsLoader = (
  member: ESTree.MemberExpression,
  namespaces: Set<string>
): boolean => {
  const { object, property } = member;

  if (object.type !== "Identifier" || !namespaces.has(object.name)) {
    return false;
  }

  if (member.computed) {
    return property.type === "Literal" && property.value === LOADER;
  }

  return property.type === "Identifier" && property.name === LOADER;
};

/** Why `program` would keep the router's loader through a form no import swap reaches. */
const unswappableUse = (program: ESTree.Program): string | undefined => {
  const reexports = program.body.some(
    (node) =>
      node.type === "ExportNamedDeclaration" &&
      node.source?.value === ROUTER &&
      node.specifiers.some((specifier) => nameOf(specifier.local) === LOADER)
  );

  if (reexports) {
    return `re-exports ${ROUTER}'s ${LOADER}`;
  }

  const namespaces = new Set(
    program.body
      .filter(isRouterImport)
      .flatMap((node) => node.specifiers)
      .flatMap((specifier) =>
        specifier.type === "ImportNamespaceSpecifier"
          ? [specifier.local.name]
          : []
      )
  );

  let readThroughNamespace = false;

  if (namespaces.size > 0) {
    new Visitor({
      MemberExpression: (member) => {
        readThroughNamespace ||= readsLoader(member, namespaces);
      },
    }).visit(program);
  }

  return readThroughNamespace
    ? `reads ${LOADER} through a namespace import`
    : undefined;
};

/**
 * The router import `node` with its `lazyRouteComponent` specifiers moved to an import of
 * `src/lazy-route.ts`, under the same local names, on the same lines; `undefined` when it has none.
 */
const swapLoaders = (
  code: string,
  node: ESTree.ImportDeclaration
): string | undefined => {
  const bindings = node.specifiers.flatMap(
    (specifier) => loaderBinding(specifier) ?? []
  );

  if (bindings.length === 0) {
    return undefined;
  }

  const source = ({ start, end }: ESTree.Span): string =>
    code.slice(start, end);

  const kept = node.specifiers.filter(
    (specifier) => loaderBinding(specifier) === undefined
  );

  const named = kept.filter(
    (specifier) => specifier.type === "ImportSpecifier"
  );

  // A default or namespace clause comes before the braces.
  const clauses = [
    ...kept
      .filter((specifier) => specifier.type !== "ImportSpecifier")
      .map(source),
    ...(named.length === 0 ? [] : [`{ ${named.map(source).join(", ")} }`]),
  ];

  const swapped = bindings.map((local) => `${LOADER} as ${local}`).join(", ");

  const statements = [
    ...(clauses.length === 0
      ? []
      : [`import ${clauses.join(", ")} from ${JSON.stringify(ROUTER)};`]),
    `import { ${swapped} } from ${JSON.stringify(LAZY_ROUTE)};`,
  ];

  // The line breaks the import spanned, so that every line after it stays where it was.
  return `${statements.join(" ")}${"\n".repeat(source(node).split("\n").length - 1)}`;
};

/**
 * Loads every route component TanStack Start splits out with `src/lazy-route.ts` rather than the
 * router's `lazyRouteComponent`, so a missing chunk reaches `RouteError` (see `lazy-route.ts`).
 * The code splitter runs first (`enforce: "pre"`) and imports the router's loader into each route
 * file it splits; this parses the module and points every import of that loader, alone or among
 * other names, renamed or not, at the template's. It relies on nothing else the splitter writes.
 * A form it cannot swap fails the build: left alone, a page whose chunk is gone would reload
 * offline. `src/route-chunks.test.ts` runs the app's pinned splitter through it.
 */
const routeChunksThroughRouteError: Plugin = {
  name: "tanstack-start:route-chunks-through-route-error",
  transform: {
    // App code only: Nitro's bundle of the built server, in node_modules, has the loader inlined.
    filter: {
      code: new RegExp(`\\b${LOADER}\\b`, "u"),
      id: { exclude: /[\\/]node_modules[\\/]/u },
    },
    handler(code, id) {
      const program = this.parse(code);
      const unswappable = unswappableUse(program);

      if (unswappable !== undefined) {
        this.error(
          `${id} ${unswappable}, so a page whose chunk is gone would not reach RouteError; import { ${LOADER} } from "@/lazy-route" instead.`
        );
      }

      let rewritten = code;

      // From the last import back, so each one's offsets still hold. Every line keeps its place,
      // so the incoming source map still holds.
      for (const node of program.body.filter(isRouterImport).toReversed()) {
        const replacement = swapLoaders(code, node);

        if (replacement !== undefined) {
          rewritten = `${rewritten.slice(0, node.start)}${replacement}${rewritten.slice(node.end)}`;
        }
      }

      return rewritten === code ? null : { code: rewritten, map: null };
    },
  },
};

/**
 * Sends the update for a deleted or renamed file to what imports it. Vite answers a deleted module
 * with an update of the module itself: the browser requests a file that is gone, and its importers
 * keep the code compiled against it, so the page goes stale without a word and breaks on the next
 * reload with no hint of which import. Compiled again, an importer whose import now leads nowhere
 * shows in Vite's error overlay with its file and line, and the edit that fixes it updates the page.
 * A route file is left to the route tree instead: the TanStack Start plugin rewrites
 * `src/routeTree.gen.ts`, which drops the route and reloads the page on its own, whereas an update
 * before that would make the browser and the server render request the gone file. A file the
 * generator skips, such as a `-helper.ts` beside the routes, goes to its importers like any other.
 * Runs last, so the other plugins still drop what they cached for the file.
 */
const deletionsThroughImporters: Plugin = {
  name: "tanstack-start:deletions-through-importers",
  apply: "serve",
  hotUpdate: {
    order: "post",
    handler({ type, file, modules }) {
      if (type !== "delete") {
        return modules;
      }

      return isFileRoute(file)
        ? []
        : [...new Set(modules.flatMap((module) => [...module.importers]))];
    },
  },
};

export default [routeChunksThroughRouteError, deletionsThroughImporters];
