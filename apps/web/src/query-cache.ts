import {
  environmentManager,
  hashKey,
  QueryClient,
} from "@tanstack/react-query";
import type { Query, QueryKey } from "@tanstack/react-query";

/** Matches any one part of a query key (a scope, a viewer, an id). */
export const ANY: unique symbol = Symbol("any query key part");

export const MINUTE = 60_000;
export const HOUR = 60 * MINUTE;

export interface CacheRule {
  /** A key prefix; a part may be `ANY`. */
  readonly key: readonly unknown[];
  /** How long data stays fresh. `Infinity` is allowed, `"static"` is not: a mutation's
   * `invalidateQueries` must still refetch in the editing tab. */
  readonly staleTime: number;
  /** How long an unused entry is kept. Only on keys without `ANY`: `setQueryDefaults` matches plain
   * prefixes. */
  readonly gcTime?: number;
  /** Match only keys of exactly this length. */
  readonly exact?: boolean;
}

/** What a module under `query-cache-rules/` default-exports: `owner` is the file's name
 * (`app` for the app's own, else the capability's id). */
export interface CacheRules {
  readonly owner: string;
  readonly rules: readonly CacheRule[];
}

export interface CachePolicyOptions {
  /** For a key no rule matches. */
  readonly defaultStaleTime?: number;
  /** For every entry no rule names. */
  readonly gcTime?: number;
  /** Per-request clients on the server would hold the timers: leave `gcTime` at TanStack's default
   * there. Defaults to what the runtime is. */
  readonly server?: boolean;
}

export const APP_OWNER = "app";
export const DEFAULT_STALE_TIME = MINUTE;
export const DEFAULT_GC_TIME = 24 * HOUR;

interface Candidate {
  readonly owner: string;
  readonly rule: CacheRule;
  readonly specificity: readonly [number, number, number, number];
}

type KeyPart = QueryKey[number];

const isAny = (part: KeyPart): boolean => part === ANY;

const describe = (key: readonly unknown[]): string =>
  JSON.stringify(key.map((part) => (isAny(part) ? "*" : part)));

/** A rule's key as one string: literals hashed as `matches()` compares them, `ANY` as a token no
 * hash can produce, so `["data", ANY]` and `["data", "*"]` are different keys. */
const identity = (rule: CacheRule): string =>
  `${rule.key.map((part) => (isAny(part) ? "\0ANY" : hashKey([part]))).join("\0")}${rule.exact === true ? "!" : ""}`;

// A globbed rule is unparsed input: `null` or `""` would pass a bare `>= 0`.
const isValidTime = (value: number): boolean =>
  // oxlint-disable-next-line anti-slop/no-runtime-typeof -- see above
  typeof value === "number" && !Number.isNaN(value) && value >= 0;

const isPlainPart = (part: KeyPart): boolean =>
  // oxlint-disable-next-line anti-slop/no-runtime-typeof -- key parts are untyped values
  typeof part === "string" ||
  // oxlint-disable-next-line anti-slop/no-runtime-typeof -- key parts are untyped values
  typeof part === "boolean" ||
  // oxlint-disable-next-line anti-slop/no-runtime-typeof -- key parts are untyped values
  (typeof part === "number" && Number.isFinite(part));

const validate = (owner: string, rule: CacheRule): void => {
  const where = `query-cache-rules/${owner}: rule ${describe(rule.key)}`;

  if (rule.key.length === 0) {
    throw new TypeError(`${where} has an empty key.`);
  }

  if (!isValidTime(rule.staleTime)) {
    throw new TypeError(
      `${where} needs a staleTime of 0 or more (Infinity is fine, "static" is not).`
    );
  }

  if (rule.gcTime === undefined) {
    return;
  }

  if (!isValidTime(rule.gcTime)) {
    throw new TypeError(`${where} needs a gcTime of 0 or more.`);
  }

  // `setQueryDefaults` matches an object part by the fields the rule names and tells `null` from
  // `undefined`, where `staleTime` compares hashes: only plain parts select the same queries in both.
  if (!rule.key.every(isPlainPart) || rule.exact === true) {
    throw new TypeError(
      `${where} sets gcTime on a key with ANY, exact, or a part that is not a string, finite number or boolean: gcTime goes through setQueryDefaults, which matches plain prefixes only. Name the plain prefix instead.`
    );
  }
};

const matches = (rule: CacheRule, key: QueryKey): boolean => {
  if (
    rule.exact === true
      ? key.length !== rule.key.length
      : key.length < rule.key.length
  ) {
    return false;
  }

  return rule.key.every(
    (part, index) => isAny(part) || hashKey([part]) === hashKey([key[index]])
  );
};

const candidate = (owner: string, rule: CacheRule): Candidate => ({
  owner,
  rule,
  // Longest prefix first (`ANY` counts), then the app over a capability, then exact over prefix,
  // then fewer `ANY`: declarative, so the order the files load in never matters.
  specificity: [
    rule.key.length,
    owner === APP_OWNER ? 1 : 0,
    rule.exact === true ? 1 : 0,
    -rule.key.filter(isAny).length,
  ],
});

const bySpecificityDesc = (left: Candidate, right: Candidate): number => {
  for (const [index, value] of left.specificity.entries()) {
    const other = right.specificity[index] ?? 0;

    if (value !== other) {
      return other - value;
    }
  }

  return 0;
};

const sameSpecificity = (left: Candidate, right: Candidate): boolean =>
  left.specificity.every((value, index) => value === right.specificity[index]);

const overlaps = (left: CacheRule, right: CacheRule): boolean =>
  left.key.length === right.key.length &&
  left.key.every(
    (part, index) =>
      isAny(part) ||
      isAny(right.key[index]) ||
      hashKey([part]) === hashKey([right.key[index]])
  );

/** Two rules of equal specificity that can match one key leave the winner to chance. */
const assertUnambiguous = (candidates: readonly Candidate[]): void => {
  for (const [index, left] of candidates.entries()) {
    for (const right of candidates.slice(index + 1)) {
      if (sameSpecificity(left, right) && overlaps(left.rule, right.rule)) {
        throw new Error(
          `query-cache-rules: ${describe(left.rule.key)} (${left.owner}) and ${describe(right.rule.key)} (${right.owner}) can match the same key with equal specificity. Make one of them longer or more specific.`
        );
      }
    }
  }
};

/** A key has one rule per owner, and capabilities may not share one. The app restating a
 * capability's key is how it overrides it. */
const assertUnique = (sources: readonly CacheRules[]): void => {
  const seen = new Map<string, string>();

  for (const { owner, rules } of sources) {
    const scope = owner === APP_OWNER ? APP_OWNER : "capability";

    for (const rule of rules) {
      const id = `${scope}\0${identity(rule)}`;
      const first = seen.get(id);

      if (first !== undefined) {
        throw new Error(
          `query-cache-rules: ${describe(rule.key)} is declared by ${first} and by ${owner}.`
        );
      }

      seen.set(id, owner);
    }
  }
};

export interface QueryCachePolicy {
  readonly staleTimeFor: (key: QueryKey) => number;
  readonly queryDefaults: {
    readonly staleTime: (query: Query) => number;
    readonly gcTime: number;
  };
  /** Registers every rule's `gcTime`, generic to specific, so the most specific prefix wins. */
  readonly applyGcRules: (client: QueryClient) => void;
}

export const createQueryCachePolicy = (
  sources: readonly CacheRules[],
  options: CachePolicyOptions = {}
): QueryCachePolicy => {
  const {
    defaultStaleTime = DEFAULT_STALE_TIME,
    gcTime = DEFAULT_GC_TIME,
    server = environmentManager.isServer(),
  } = options;

  for (const { owner, rules } of sources) {
    for (const rule of rules) {
      validate(owner, rule);
    }
  }

  assertUnique(sources);

  const candidates = sources
    .flatMap(({ owner, rules }) => rules.map((rule) => candidate(owner, rule)))
    .toSorted(bySpecificityDesc);

  assertUnambiguous(candidates);

  const staleTimeFor = (key: QueryKey): number =>
    candidates.find(({ rule }) => matches(rule, key))?.rule.staleTime ??
    defaultStaleTime;

  const gcRules = candidates
    .filter(({ rule }) => rule.gcTime !== undefined)
    .toReversed();

  return {
    staleTimeFor,
    queryDefaults: {
      staleTime: (query) => staleTimeFor(query.queryKey),
      gcTime: server ? Number.POSITIVE_INFINITY : gcTime,
    },
    applyGcRules: (client) => {
      if (server) {
        return;
      }

      for (const { rule } of gcRules) {
        client.setQueryDefaults(rule.key, { gcTime: rule.gcTime });
      }
    },
  };
};

/** The app's `QueryClient`, every query's `staleTime` and `gcTime` coming from the rules the app
 * and its capabilities contribute under `query-cache-rules/`. A hook that sets its own `staleTime`
 * still wins over a rule. */
export const createQueryClient = (
  sources: readonly CacheRules[],
  options: CachePolicyOptions = {}
): QueryClient => {
  const policy = createQueryCachePolicy(sources, options);

  const client = new QueryClient({
    defaultOptions: { queries: policy.queryDefaults },
  });

  policy.applyGcRules(client);

  return client;
};
