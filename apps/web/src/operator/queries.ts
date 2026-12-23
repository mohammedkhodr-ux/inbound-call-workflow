import { mutationOptions, queryOptions } from "@tanstack/react-query";

import { unwrap } from "@/api/unwrap";
import type {
  CallDetail,
  ContactDetails,
  ListOperatorCallsData,
  ListOperatorCallsResponse,
} from "@/api/generated/types.gen";
import {
  getOperatorCall,
  listOperatorCalls,
  revealOperatorCallContact,
} from "@/api/generated/sdk.gen";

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

// Detail reads use the same generated-client path serializer as the queue, which encodes each
// path parameter with encodeURIComponent. No contact-reveal data is part of this request.
const operatorDetailFetch = Object.assign(
  async (
    input: string | URL | Request,
    init?: RequestInit
  ): Promise<Response> => {
    const request = new Request(input, init);
    if (request.method !== "GET") {
      throw new Error("Operator detail reads must use GET");
    }

    return operatorFetch(request.url, {
      method: "GET",
      headers: request.headers,
      signal: request.signal,
    });
  },
  { preconnect: () => {} }
);

// Contact reveal has no request body. operatorFetch alone supplies the readable-cookie CSRF
// header, overwriting any caller-provided value, and enforces credentials/same-origin policy.
const operatorContactRevealFetch = Object.assign(
  async (
    input: string | URL | Request,
    init?: RequestInit
  ): Promise<Response> => {
    const request = new Request(input, init);
    if (request.method !== "POST") {
      throw new Error("Operator contact reveal must use POST");
    }

    return operatorFetch(request.url, {
      method: "POST",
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

/**
 * Keep only fields explicitly approved by the Task 4 CallDetail DTO. Besides making the UI's
 * trust boundary explicit, this prevents an accidental extra response field from entering the
 * query cache or a later render.
 */
const approvedCallDetail = (value: CallDetail): CallDetail => ({
  call_id: value.call_id,
  language: value.language,
  summary: value.summary,
  tickets: value.tickets.map((ticket) => ({
    ticket_id: ticket.ticket_id,
    subject: ticket.subject,
    state: ticket.state,
    sentiment: ticket.sentiment,
    work_notes: ticket.work_notes,
  })),
  consent_evidence:
    value.consent_evidence === null || value.consent_evidence === undefined
      ? value.consent_evidence
      : {
          ticket_id: value.consent_evidence.ticket_id,
          question: value.consent_evidence.question,
          answer: value.consent_evidence.answer,
          turn_index: value.consent_evidence.turn_index,
        },
  delivery: value.delivery.map((event) => ({
    channel: event.channel,
    state: event.state,
    created_at: event.created_at,
    updated_at: event.updated_at,
    delivered_at: event.delivered_at,
  })),
  survey:
    value.survey === null || value.survey === undefined
      ? value.survey
      : {
          call_id: value.survey.call_id,
          rating: value.survey.rating,
          comment: value.survey.comment,
          submitted_at: value.survey.submitted_at,
        },
  review_state: value.review_state,
});

const approvedContactDetails = (value: ContactDetails): ContactDetails => ({
  full_name: value.full_name,
  email: value.email,
  phone_number: value.phone_number,
});

export const callDetailQuery = (callId: string) =>
  queryOptions({
    queryKey: ["operator", "calls", callId, "detail"] as const,
    queryFn: async (): Promise<CallDetail> => {
      try {
        const value = await unwrap<CallDetail>(
          getOperatorCall({
            baseUrl: window.location.origin,
            fetch: operatorDetailFetch,
            throwOnError: true,
            path: { call_id: callId },
          })
        );
        return approvedCallDetail(value);
      } catch {
        // Do not retain or expose a server response as an error: it can contain request data.
        throw new Error("Operator call detail request failed");
      }
    },
    // A detail can become stale, but only the operator's Refresh button may fetch it again.
    // In particular, focus/reconnect and remounts must not replace the displayed review context.
    staleTime: 30_000,
    retry: false,
    refetchOnMount: false,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
    refetchInterval: false,
    refetchIntervalInBackground: false,
  });

export const contactRevealMutation = (callId: string) =>
  mutationOptions({
    mutationKey: ["operator", "calls", callId, "contact-reveal"] as const,
    mutationFn: async (): Promise<ContactDetails> => {
      try {
        const value = await unwrap<ContactDetails>(
          revealOperatorCallContact({
            baseUrl: window.location.origin,
            fetch: operatorContactRevealFetch,
            throwOnError: true,
            path: { call_id: callId },
          })
        );
        return approvedContactDetails(value);
      } catch {
        // The UI shows its own localized message; never propagate a value-bearing response.
        throw new Error("Operator contact reveal request failed");
      }
    },
    retry: false,
    // Revealed values are intentionally short-lived in memory, never persisted by this module.
    gcTime: 0,
  });
