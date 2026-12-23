import { z } from "zod";

import type { OperatorActionResult } from "@/api/generated/types.gen";
import { addOperatorTicketWorkNote, escalateOperatorTicket } from "@/api/generated/sdk.gen";

import { operatorFetch } from "./api";

export interface OperatorWorkNoteInput {
  callId: string;
  ticketId: string;
  note: string;
  reason: string;
  idempotencyKey: string;
}

export interface OperatorEscalationInput {
  callId: string;
  ticketId: string;
  reason: string;
  idempotencyKey: string;
}

const ticketSchema = z
  .object({
    description: z.string(),
    sentiment: z.string().nullable().optional(),
    state: z.string(),
    subject: z.string(),
    ticket_id: z.string(),
    updated_at: z.string().nullable().optional(),
    work_notes: z.string().nullable().optional(),
  })
  .strict();

const operatorActionResultSchema = z
  .object({
    action: z.enum(["work_note", "escalation"]),
    idempotency_key: z.string().min(1).max(275),
    status: z.enum(["completed", "failed", "review"]),
    ticket: ticketSchema.nullable(),
  })
  .strict();

// The generated SDK owns path encoding and JSON serialization. This adapter is the only network
// path: operatorFetch re-applies cookie CSRF, credentials, the same-origin boundary, and the key.
const operatorActionFetch = Object.assign(
  async (input: string | URL | Request, init?: RequestInit): Promise<Response> => {
    const request = new Request(input, init);
    if (request.method !== "POST") {
      throw new Error("Operator ticket actions must use POST");
    }
    const idempotencyKey = request.headers.get("Idempotency-Key");
    if (idempotencyKey === null) {
      throw new Error("Operator action idempotency key is required");
    }
    const headers = new Headers(request.headers);
    headers.delete("Idempotency-Key");

    return operatorFetch(request.url, {
      method: "POST",
      headers,
      body: await request.text(),
      signal: request.signal,
      idempotencyKey,
    });
  },
  { preconnect: () => {} },
);

const cleaned = (value: string, maximum: number): string | null => {
  const normalized = value.trim();
  return normalized.length >= 1 && normalized.length <= maximum ? normalized : null;
};

const parseResult = (
  value: unknown,
  action: "work_note" | "escalation",
  idempotencyKey: string,
): OperatorActionResult => {
  const parsed = operatorActionResultSchema.safeParse(value);
  const expectedKey = `operator:${action === "work_note" ? "work-note" : "escalation"}:${idempotencyKey}`;
  if (
    !parsed.success ||
    parsed.data.action !== action ||
    parsed.data.idempotency_key !== expectedKey ||
    (parsed.data.status === "completed" && parsed.data.ticket === null)
  ) {
    throw new Error("Operator ticket action response is invalid");
  }
  return parsed.data;
};

export const addWorkNote = async (input: OperatorWorkNoteInput): Promise<OperatorActionResult> => {
  const callId = input.callId.trim();
  const ticketId = cleaned(input.ticketId, 255);
  const note = cleaned(input.note, 4000);
  const reason = cleaned(input.reason, 500);
  const idempotencyKey = cleaned(input.idempotencyKey, 255);
  if (
    callId === "" ||
    ticketId === null ||
    note === null ||
    reason === null ||
    idempotencyKey === null
  ) {
    throw new Error("Operator work note input is invalid");
  }

  try {
    const result = await addOperatorTicketWorkNote({
      baseUrl: window.location.origin,
      fetch: operatorActionFetch,
      throwOnError: true,
      headers: { "Idempotency-Key": idempotencyKey },
      path: { ticket_id: ticketId },
      body: { call_id: callId, note, reason },
    });
    return parseResult(result.data, "work_note", idempotencyKey);
  } catch {
    // Generated-client errors can contain response bodies; never propagate those values.
    throw new Error("Operator work note request failed");
  }
};

export const escalateTicket = async (
  input: OperatorEscalationInput,
): Promise<OperatorActionResult> => {
  const callId = input.callId.trim();
  const ticketId = cleaned(input.ticketId, 255);
  const reason = cleaned(input.reason, 500);
  const idempotencyKey = cleaned(input.idempotencyKey, 255);
  if (callId === "" || ticketId === null || reason === null || idempotencyKey === null) {
    throw new Error("Operator escalation input is invalid");
  }

  try {
    const result = await escalateOperatorTicket({
      baseUrl: window.location.origin,
      fetch: operatorActionFetch,
      throwOnError: true,
      headers: { "Idempotency-Key": idempotencyKey },
      path: { ticket_id: ticketId },
      body: { call_id: callId, reason },
    });
    return parseResult(result.data, "escalation", idempotencyKey);
  } catch {
    throw new Error("Operator escalation request failed");
  }
};
