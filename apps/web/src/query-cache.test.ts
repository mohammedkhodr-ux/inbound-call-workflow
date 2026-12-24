import { describe, expect, test } from "bun:test";

import type { QueryClient } from "@tanstack/react-query";

import {
  ANY,
  createQueryCachePolicy,
  createQueryClient,
  HOUR,
  MINUTE,
} from "./query-cache";
import type { CacheRules } from "./query-cache";

const capability = (
  owner: string,
  ...rules: CacheRules["rules"]
): CacheRules => ({
  owner,
  rules,
});

const policy = (...sources: CacheRules[]) =>
  createQueryCachePolicy(sources, { server: false });

const gcTimeOf = (client: QueryClient, key: readonly unknown[]) =>
  client.getQueryCache().build(client, { queryKey: key }).gcTime;

const counted = () => {
  let calls = 0;

  return {
    calls: () => calls,
    queryFn: () => {
      calls += 1;

      return calls;
    },
  };
};

describe("staleTimeFor", () => {
  test("the longest matching prefix wins whatever the order", () => {
    const broad = capability("a", { key: ["data"], staleTime: HOUR });
    const narrow = capability("b", { key: ["data", "live"], staleTime: 1 });

    for (const sources of [
      [broad, narrow],
      [narrow, broad],
    ]) {
      const p = policy(...sources);

      expect(p.staleTimeFor(["data", "live", 3])).toBe(1);
      expect(p.staleTimeFor(["data", "other"])).toBe(HOUR);
    }
  });

  test("ANY matches one part of any value and counts toward length", () => {
    const p = policy(
      capability(
        "a",
        { key: ["access", ANY], staleTime: HOUR },
        { key: ["access", ANY, "me"], staleTime: 5 }
      )
    );

    expect(p.staleTimeFor(["access", "scope-1", "me"])).toBe(5);
    expect(p.staleTimeFor(["access", { id: 1 }, "users"])).toBe(HOUR);
    expect(p.staleTimeFor(["access"])).toBe(MINUTE);
  });

  test("the app beats a capability on a tie, in either load order", () => {
    const cap = capability("kpis", { key: ["kpis", "board"], staleTime: HOUR });
    const app = capability("app", { key: ["kpis", ANY], staleTime: 7 });

    expect(policy(cap, app).staleTimeFor(["kpis", "board"])).toBe(7);
    expect(policy(app, cap).staleTimeFor(["kpis", "board"])).toBe(7);
  });
});

describe("validation", () => {
  test("two capabilities cannot declare the same key", () => {
    expect(() =>
      policy(
        capability("a", { key: ["x"], staleTime: 1 }),
        capability("b", { key: ["x"], staleTime: 2 })
      )
    ).toThrow(/declared by a and by b/u);
  });

  test("gcTime is rejected on a key with ANY or exact", () => {
    expect(() =>
      policy(capability("a", { key: ["x", ANY], staleTime: 1, gcTime: 1 }))
    ).toThrow(/gcTime/u);
    expect(() =>
      policy(
        capability("a", { key: ["x"], staleTime: 1, gcTime: 1, exact: true })
      )
    ).toThrow(/gcTime/u);
  });

  test("a staleTime that is not a number of milliseconds is rejected", () => {
    expect(() =>
      policy(capability("a", { key: ["x"], staleTime: -1 }))
    ).toThrow(/staleTime/u);
    expect(() =>
      policy(capability("a", { key: ["x"], staleTime: Number.NaN }))
    ).toThrow(/staleTime/u);
    // A globbed rule is unparsed input, so null can reach the policy despite the type.
    const unparsed = { key: ["x"], staleTime: 0 };
    Reflect.set(unparsed, "staleTime", null);
    expect(() => policy(capability("a", unparsed))).toThrow(/staleTime/u);
  });
});

describe("gcTime", () => {
  const heavy = capability(
    "app",
    { key: ["transactions"], staleTime: MINUTE, gcTime: 10 * MINUTE },
    { key: ["transactions", "summary"], staleTime: MINUTE, gcTime: 99 }
  );

  test("the default is 24 h, a rule's value wins on its prefix, the most specific rule wins", () => {
    const client = createQueryClient([heavy], { server: false });

    expect(gcTimeOf(client, ["pnl"])).toBe(24 * HOUR);
    expect(gcTimeOf(client, ["transactions", 1])).toBe(10 * MINUTE);
    expect(gcTimeOf(client, ["transactions", "summary", 1])).toBe(99);
  });
});

describe("a real QueryClient", () => {
  test("an Infinity rule is not refetched until it is invalidated", async () => {
    const client = createQueryClient(
      [
        capability("a", {
          key: ["static"],
          staleTime: Number.POSITIVE_INFINITY,
        }),
      ],
      { server: false }
    );

    const { calls, queryFn } = counted();

    await client.query({ queryKey: ["static", 1], queryFn });
    await client.query({ queryKey: ["static", 1], queryFn });

    expect(calls()).toBe(1);

    await client.invalidateQueries({ queryKey: ["static"] });
    await client.query({ queryKey: ["static", 1], queryFn });

    expect(calls()).toBe(2);
  });

  test("a key no rule names is fresh for 60 s and a hook's own staleTime wins", async () => {
    const client = createQueryClient([], { server: false });
    const { calls, queryFn } = counted();

    await client.query({ queryKey: ["live"], queryFn });
    await client.query({ queryKey: ["live"], queryFn });

    expect(calls()).toBe(1);

    await client.query({ queryKey: ["live"], queryFn, staleTime: 0 });

    expect(calls()).toBe(2);
  });
});
