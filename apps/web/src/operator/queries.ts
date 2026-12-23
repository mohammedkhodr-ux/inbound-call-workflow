import { queryOptions } from "@tanstack/react-query";

import { unwrap } from "@/api/unwrap";
import type {
  ListOperatorCallsData,
  ListOperatorCallsResponse,
} from "@/api/generated/types.gen";
import { listOperatorCalls } from "@/api/generated/sdk.gen";

import { operatorFetch } from "./api";

export type CallQueueFilter = NonNullable<ListOperatorCallsData["query"]>;

export const CALL_QUEUE_DEFAULT_LIMIT = 50;
const CALL_QUEUE_MAX_LIMIT = 50;

const boundedLimit = (limit: number | undefined): number => {
  if (limit === undefined || !Number.isFinite(limit)) {
    return CALL_QUEUE_DEFAULT_LIMIT;
  }

  return Math.min(CALL_QUEUE_MAX_LIMIT, Math.max(1, Math.trunc(limit)));
};

// The generated client supplies a Request. Task 6's same-origin boundary remains the only
// network path; this adapter is deliberately read-only and never forwards a request body.
const operatorQueueFetch = Object.assign(
  async (
    input: string | URL | Request,
    init?: RequestInit
  ): Promise<Response> => {
    const request = new Request(input, init);
    if (request.method !== "GET") {
      throw new Error("Operator queue reads must use GET");
    }

    return operatorFetch(request.url, {
      method: "GET",
      headers: request.headers,
      signal: request.signal,
    });
  },
  { preconnect: () => {} }
);

export const callQueueQuery = (filter: CallQueueFilter) =>
  queryOptions({
    queryKey: ["operator", "calls", filter] as const,
    queryFn: (): Promise<ListOperatorCallsResponse> =>
      unwrap<ListOperatorCallsResponse>(
        listOperatorCalls({
          baseUrl: window.location.origin,
          fetch: operatorQueueFetch,
          throwOnError: true,
          query: {
            review: filter.review ?? "all",
            language: filter.language || undefined,
            disposition: filter.disposition || undefined,
            limit: boundedLimit(filter.limit),
          },
        })
      ),
  });
