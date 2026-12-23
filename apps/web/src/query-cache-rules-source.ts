import type { CacheRules } from "./query-cache";

/**
 * Every set of query cache rules installed in this app, in filename order. Opt in by adding a module
 * under `./query-cache-rules/` whose default export is a `CacheRules`, its `owner` the file's name:
 * a capability ships `<capability-id>.ts`, the app's own rules go in `app.ts` (no capability ships
 * that name, so an update never touches it).
 *
 * Only `router.tsx` imports this module: `import.meta.glob` is Vite's, and bun's test runner has no
 * such thing, so tests hand `createQueryCachePolicy` their own rules instead.
 */
const modules = import.meta.glob<{ default: CacheRules }>(
  ["./query-cache-rules/*.{ts,tsx}", "!./query-cache-rules/*.test.{ts,tsx}"],
  { eager: true }
);

const stem = (path: string): string =>
  path.slice("./query-cache-rules/".length).replace(/\.tsx?$/u, "");

// A globbed module is unparsed input: its default export is only typed.
const hasKeyArray = (rule: unknown): rule is { key: readonly unknown[] } =>
  // oxlint-disable-next-line anti-slop/no-runtime-typeof -- see above
  typeof rule === "object" &&
  rule !== null &&
  "key" in rule &&
  Array.isArray(rule.key);

const isCacheRules = (value: unknown): value is CacheRules =>
  // oxlint-disable-next-line anti-slop/no-runtime-typeof -- see above
  typeof value === "object" &&
  value !== null &&
  "owner" in value &&
  // oxlint-disable-next-line anti-slop/no-runtime-typeof -- see above
  typeof value.owner === "string" &&
  "rules" in value &&
  Array.isArray(value.rules) &&
  value.rules.every(hasKeyArray);

export const contributedCacheRules: readonly CacheRules[] = Object.entries(
  modules
)
  .toSorted(([left], [right]) => left.localeCompare(right))
  .map(([path, module]) => {
    const file = path.slice(2);

    if (!isCacheRules(module.default)) {
      throw new TypeError(
        `${file} must default-export CacheRules, every rule with a key array.`
      );
    }

    if (module.default.owner !== stem(path)) {
      throw new TypeError(
        `${file} must set owner to "${stem(path)}", its file name.`
      );
    }

    return module.default;
  });
