import { afterEach, beforeEach, describe, expect, spyOn, test } from "bun:test";

import { QueryClient } from "@tanstack/react-query";

import type { CallQueueItem } from "@/api/generated/types.gen";

import { callQueueQuery } from "./queries";
import type { CallQueueFilter } from "./queries";

const fetchStub = (
  implementation: (
    input: string | URL | Request,
    init?: RequestInit
  ) => Promise<Response>
): typeof fetch => Object.assign(implementation, { preconnect: () => {} });

const jsonResponse = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const queueItem: CallQueueItem = {
  call_id: "synthetic-call-101",
  created_at: "2026-12-23T10:42:00Z",
  language: "en",
  disposition: "closed",
  ticket_count: 1,
  delivery_health: "sent",
  review_state: "open",
};

const fetchQueue = async (
  filter: CallQueueFilter
): Promise<CallQueueItem[]> => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  return client.fetchQuery(callQueueQuery(filter));
};

describe("callQueueQuery", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    document.cookie = "dda_operator_csrf=; Max-Age=0; Path=/";
  });

  afterEach(() => {
    window.sessionStorage.clear();
    document.cookie = "dda_operator_csrf=; Max-Age=0; Path=/";
  });

  test("uses the complete filter as the operator queue key part", () => {
    const filter = {
      review: "required",
      language: "ar",
      disposition: "closed",
      limit: 25,
    } satisfies CallQueueFilter;

    const query = callQueueQuery(filter);

    expect(query.queryKey).toHaveLength(3);
    expect(query.queryKey[0]).toBe("operator");
    expect(query.queryKey[1]).toBe("calls");
    expect(query.queryKey[2]).toBe(filter);
  });

  test("reads the generated queue endpoint with only approved filter params", async () => {
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => jsonResponse([queueItem]))
    );

    const result = await fetchQueue({
      review: "required",
      language: "ar",
      disposition: "closed",
      limit: 25,
    });

    expect(result).toEqual([queueItem]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const call = fetchMock.mock.calls[0];
    if (call === undefined) {
      throw new Error("Expected one queue request");
    }
    const url = new URL(String(call[0]));
    expect(url.origin).toBe("http://localhost");
    expect(url.pathname).toBe("/api/operator/calls");
    expect(Object.fromEntries(url.searchParams)).toEqual({
      review: "required",
      language: "ar",
      disposition: "closed",
      limit: "25",
    });
    expect(call[1]?.method).toBe("GET");
    expect(call[1]?.credentials).toBe("include");
    expect(call[1]?.body).toBeUndefined();
    expect(new Headers(call[1]?.headers).has("x-operator-csrf")).toBe(false);
  });

  test("defaults and clamps the generated limit contract to 1–50", async () => {
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => jsonResponse([]))
    );

    for (const [limit, expected] of [
      [undefined, "50"],
      [0, "1"],
      [500, "50"],
    ] as const) {
      fetchMock.mockClear();
      await fetchQueue({ limit });

      const call = fetchMock.mock.calls[0];
      if (call === undefined) {
        throw new Error("Expected one bounded queue request");
      }
      const url = new URL(String(call[0]));
      expect(url.searchParams.get("limit")).toBe(expected);
      expect(url.searchParams.get("review")).toBe("all");
      expect(url.searchParams.has("language")).toBe(false);
      expect(url.searchParams.has("disposition")).toBe(false);
    }
  });
});
