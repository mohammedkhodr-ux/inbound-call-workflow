import { afterEach, beforeEach, describe, expect, spyOn, test } from "bun:test";

import type { OperatorActionResult } from "@/api/generated/types.gen";

import { addWorkNote, escalateTicket } from "./actions";

const fetchStub = (
  implementation: (input: string | URL | Request, init?: RequestInit) => Promise<Response>,
): typeof fetch => Object.assign(implementation, { preconnect: () => {} });

const jsonResponse = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const ticket = {
  ticket_id: "INC-1001",
  description: "Synthetic description",
  subject: "Synthetic subject",
  state: "open",
  sentiment: "negative",
  work_notes: "Synthetic baseline",
  updated_at: "2026-12-23T10:42:00Z",
};

const actionResult = (
  action: "work_note" | "escalation",
  header: string,
  status: "completed" | "failed" | "review" = "completed",
): OperatorActionResult => ({
  action,
  idempotency_key: `operator:${action === "work_note" ? "work-note" : "escalation"}:${header}`,
  status,
  ticket: status === "completed" ? ticket : null,
});

const rejection = async (promise: Promise<unknown>): Promise<Error> => {
  try {
    await promise;
  } catch (error) {
    if (error instanceof Error) {
      return error;
    }
    throw error;
  }

  throw new Error("Expected the operator action to reject");
};

describe("operator ticket action client", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
    document.cookie = "dda_operator_csrf=synthetic-csrf; Path=/";
  });

  afterEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
    document.cookie = "dda_operator_csrf=; Max-Age=0; Path=/";
  });

  test("addWorkNote uses generated encoded paths, stripped input, CSRF, cookies, and the stable key", async () => {
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => jsonResponse(actionResult("work_note", "stable-key"))),
    );

    const result = await addWorkNote({
      callId: "  synthetic-call-101  ",
      ticketId: "  INC/1001?<unsafe>  ",
      note: "  Synthetic note  ",
      reason: "  Synthetic reason  ",
      idempotencyKey: "  stable-key  ",
    });

    expect(result).toEqual(actionResult("work_note", "stable-key"));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const call = fetchMock.mock.calls[0];
    if (call === undefined) {
      throw new Error("Expected one work-note request");
    }
    const url = new URL(String(call[0]));
    expect(url.origin).toBe("http://localhost");
    expect(url.pathname).toBe("/api/operator/tickets/INC%2F1001%3F%3Cunsafe%3E/work-notes");
    expect(url.search).toBe("");
    expect(call[1]?.method).toBe("POST");
    expect(call[1]?.credentials).toBe("include");
    expect(JSON.parse(String(call[1]?.body))).toEqual({
      call_id: "synthetic-call-101",
      note: "Synthetic note",
      reason: "Synthetic reason",
    });
    const headers = new Headers(call[1]?.headers);
    expect(headers.get("x-operator-csrf")).toBe("synthetic-csrf");
    expect(headers.get("Idempotency-Key")).toBe("stable-key");
  });

  test("escalateTicket uses the escalation route and never sends a note or close action", async () => {
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => jsonResponse(actionResult("escalation", "escalation-key"))),
    );

    const result = await escalateTicket({
      callId: "synthetic-call-101",
      ticketId: "INC-1001",
      reason: "  Synthetic escalation reason  ",
      idempotencyKey: "escalation-key",
    });

    expect(result.action).toBe("escalation");
    const call = fetchMock.mock.calls[0];
    if (call === undefined) {
      throw new Error("Expected one escalation request");
    }
    expect(new URL(String(call[0])).pathname).toBe("/api/operator/tickets/INC-1001/escalations");
    expect(JSON.parse(String(call[1]?.body))).toEqual({
      call_id: "synthetic-call-101",
      reason: "Synthetic escalation reason",
    });
    expect(String(call[0])).not.toContain("close");
    expect(new Headers(call[1]?.headers).get("Idempotency-Key")).toBe("escalation-key");
  });

  test("rejects blank and overlong stripped note, reason, and key values before fetching", async () => {
    const fetchMock = spyOn(globalThis, "fetch");
    const valid = {
      callId: "synthetic-call-101",
      ticketId: "INC-1001",
      note: "Synthetic note",
      reason: "Synthetic reason",
      idempotencyKey: "stable-key",
    };

    for (const input of [
      { ...valid, note: "   " },
      { ...valid, note: "x".repeat(4001) },
      { ...valid, reason: "\n" },
      { ...valid, reason: "x".repeat(501) },
      { ...valid, idempotencyKey: "   " },
      { ...valid, idempotencyKey: "x".repeat(256) },
    ]) {
      const error = await rejection(addWorkNote(input));
      expect(error.message).toBe("Operator work note input is invalid");
    }
    const escalationError = await rejection(escalateTicket({ ...valid, reason: " " }));
    expect(escalationError.message).toBe("Operator escalation input is invalid");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  test("strictly validates results and keeps server and network values out of errors", async () => {
    const sensitive = "sensitive-upstream-value";
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () =>
        jsonResponse({
          ...actionResult("work_note", "stable-key"),
          unexpected: sensitive,
        }),
      ),
    );
    const input = {
      callId: "synthetic-call-101",
      ticketId: "INC-1001",
      note: "Synthetic note",
      reason: "Synthetic reason",
      idempotencyKey: "stable-key",
    };

    const malformed = await rejection(addWorkNote(input));
    expect(malformed.message).toBe("Operator work note request failed");
    expect(malformed.message).not.toContain(sensitive);

    fetchMock.mockImplementation(fetchStub(async () => jsonResponse({ detail: sensitive }, 500)));
    const refused = await rejection(addWorkNote(input));
    expect(refused.message).toBe("Operator work note request failed");
    expect(refused.message).not.toContain(sensitive);

    fetchMock.mockImplementation(
      fetchStub(async () => {
        throw new Error(sensitive);
      }),
    );
    const network = await rejection(addWorkNote(input));
    expect(network.message).toBe("Operator work note request failed");
    expect(network.message).not.toContain(sensitive);
  });

  test("rejects a mismatched or incomplete completed result", async () => {
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () =>
        jsonResponse({ ...actionResult("work_note", "another-key"), ticket: null }),
      ),
    );

    const error = await rejection(
      addWorkNote({
        callId: "synthetic-call-101",
        ticketId: "INC-1001",
        note: "Synthetic note",
        reason: "Synthetic reason",
        idempotencyKey: "stable-key",
      }),
    );

    expect(error.message).toBe("Operator work note request failed");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
