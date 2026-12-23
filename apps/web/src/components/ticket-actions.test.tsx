import { afterEach, beforeEach, describe, expect, spyOn, test } from "bun:test";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import type { CallDetail as CallDetailData } from "@/api/generated/types.gen";
import { OperatorI18nProvider } from "@/operator/i18n";
import { callDetailQuery } from "@/operator/queries";

import { OperatorShell } from "./operator-shell";
import { TicketActions } from "./ticket-actions";

const fetchStub = (
  implementation: (input: string | URL | Request, init?: RequestInit) => Promise<Response>,
): typeof fetch => Object.assign(implementation, { preconnect: () => {} });

const jsonResponse = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const callId = "synthetic-call-101";
const ticketId = "INC-1001";
const firstKey = "11111111-1111-4111-8111-111111111111";
const secondKey = "22222222-2222-4222-8222-222222222222";

const detail: CallDetailData = {
  call_id: callId,
  language: "en",
  summary: "Synthetic summary",
  tickets: [
    {
      ticket_id: ticketId,
      subject: "Synthetic password reset",
      state: "open",
      sentiment: "negative",
      work_notes: "Synthetic baseline",
    },
  ],
  consent_evidence: null,
  delivery: [],
  survey: null,
  review_state: "open",
};

const resultFor = (
  input: string | URL | Request,
  init: RequestInit | undefined,
  status: "completed" | "failed" | "review",
): Response => {
  const action = String(input).includes("/work-notes") ? "work_note" : "escalation";
  const header = new Headers(init?.headers).get("Idempotency-Key") ?? "";
  return jsonResponse({
    action,
    idempotency_key: `operator:${action === "work_note" ? "work-note" : "escalation"}:${header}`,
    status,
    ticket:
      status === "completed"
        ? {
            ticket_id: ticketId,
            description: "Synthetic description",
            subject: "Synthetic password reset",
            state: "open",
            sentiment: "negative",
            work_notes: "Synthetic baseline",
            updated_at: null,
          }
        : null,
  });
};

const renderActions = (value: CallDetailData = detail) => {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  client.setQueryData(callDetailQuery(callId).queryKey, value);
  render(
    <QueryClientProvider client={client}>
      <OperatorI18nProvider>
        <OperatorShell>
          <TicketActions callId={callId} />
        </OperatorShell>
      </OperatorI18nProvider>
    </QueryClientProvider>,
  );
  return client;
};

const fillWorkNote = (note = "Synthetic note", reason = "Synthetic reason") => {
  fireEvent.change(screen.getByLabelText("Work note"), {
    target: { value: note },
  });
  fireEvent.change(screen.getByLabelText("Work note reason"), {
    target: { value: reason },
  });
};

const requestKey = (call: unknown[]): string => {
  const init = call[1] as RequestInit | undefined;
  const key = new Headers(init?.headers).get("Idempotency-Key");
  if (key === null) {
    throw new Error("Expected an idempotency key");
  }
  return key;
};

describe("TicketActions", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    document.documentElement.lang = "en";
    document.documentElement.dir = "ltr";
    document.cookie = "dda_operator_csrf=synthetic-csrf; Path=/";
  });

  afterEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    document.documentElement.lang = "en";
    document.documentElement.dir = "ltr";
    document.cookie = "dda_operator_csrf=; Max-Age=0; Path=/";
  });

  test("requires stripped note and reason values before creating a key or fetching", async () => {
    const fetchMock = spyOn(globalThis, "fetch");
    const uuid = spyOn(crypto, "randomUUID");
    renderActions();
    const noteForm = screen.getByRole("form", { name: "Add work note" });
    const escalationForm = screen.getByRole("form", {
      name: "Escalate ticket",
    });

    fireEvent.submit(noteForm);
    expect(
      await within(noteForm).findByText("Enter a work note between 1 and 4000 characters."),
    ).toBeTruthy();
    expect(within(noteForm).getByText("Enter a reason between 1 and 500 characters.")).toBeTruthy();

    fillWorkNote("Synthetic note", "   ");
    fireEvent.submit(noteForm);
    expect(
      await within(noteForm).findByText("Enter a reason between 1 and 500 characters."),
    ).toBeTruthy();

    fireEvent.submit(escalationForm);
    expect(
      await within(escalationForm).findByText("Enter a reason between 1 and 500 characters."),
    ).toBeTruthy();
    expect(fetchMock).not.toHaveBeenCalled();
    expect(uuid).not.toHaveBeenCalled();
  });

  test("disables every ticket action while pending and prevents duplicate submission", async () => {
    let answer: ((response: Response) => void) | undefined;
    const pending = new Promise<Response>((resolve) => {
      answer = resolve;
    });
    let captured: unknown[] | undefined;
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub((input, init) => {
        captured = [input, init];
        return pending;
      }),
    );
    const uuid = spyOn(crypto, "randomUUID").mockReturnValue(firstKey);
    renderActions();
    fillWorkNote();
    const noteForm = screen.getByRole("form", { name: "Add work note" });

    fireEvent.submit(noteForm);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    expect(uuid).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText("Work note")).toHaveProperty("disabled", true);
    expect(screen.getByLabelText("Work note reason")).toHaveProperty("disabled", true);
    expect(screen.getByLabelText("Escalation reason")).toHaveProperty("disabled", true);
    expect(screen.getByRole("button", { name: "Escalate ticket" })).toHaveProperty(
      "disabled",
      true,
    );
    expect(screen.getByRole("button", { name: "Adding work note…" })).toHaveProperty(
      "disabled",
      true,
    );

    fireEvent.submit(noteForm);
    fireEvent.submit(noteForm);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(uuid).toHaveBeenCalledTimes(1);

    if (answer === undefined || captured === undefined) {
      throw new Error("Expected the action request to be pending");
    }
    answer(resultFor(captured[0] as string, captured[1] as RequestInit, "completed"));
    expect(await screen.findByText("Work note completed.")).toBeTruthy();
  });

  test("retains exactly the same key after failure, resets after success, and freshens only the next action", async () => {
    let attempt = 0;
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async (input, init) => {
        attempt += 1;
        if (attempt === 1) {
          throw new Error("sensitive-network-detail");
        }
        return resultFor(input, init, "completed");
      }),
    );
    const uuid = spyOn(crypto, "randomUUID")
      .mockReturnValueOnce(firstKey)
      .mockReturnValueOnce(secondKey);
    renderActions();
    fillWorkNote();
    const noteForm = screen.getByRole("form", { name: "Add work note" });

    fireEvent.submit(noteForm);
    expect(
      await screen.findByRole("alert", {
        name: "The action could not be completed. Retry the same action or start a new one.",
      }),
    ).toBeTruthy();
    expect(screen.queryByText("sensitive-network-detail")).toBeNull();
    const firstRequestKey = requestKey(fetchMock.mock.calls[0] ?? []);
    expect(screen.getByLabelText("Work note")).toHaveProperty("value", "Synthetic note");

    fireEvent.click(within(noteForm).getByRole("button", { name: "Retry same action" }));
    expect(await screen.findByText("Work note completed.")).toBeTruthy();
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(requestKey(fetchMock.mock.calls[1] ?? [])).toBe(firstRequestKey);
    expect(uuid).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText("Work note")).toHaveProperty("value", "");
    expect(screen.getByLabelText("Work note reason")).toHaveProperty("value", "");

    fillWorkNote("A deliberately new note", "A deliberately new reason");
    fireEvent.submit(noteForm);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    expect(requestKey(fetchMock.mock.calls[2] ?? [])).not.toBe(firstRequestKey);
    expect(uuid).toHaveBeenCalledTimes(2);
  });

  test("renders failed and review outcomes without replacing the retry key or form values", async () => {
    let attempt = 0;
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async (input, init) => {
        attempt += 1;
        return resultFor(input, init, attempt === 1 ? "failed" : "review");
      }),
    );
    const uuid = spyOn(crypto, "randomUUID").mockReturnValue(firstKey);
    renderActions();
    fillWorkNote();
    const noteForm = screen.getByRole("form", { name: "Add work note" });

    fireEvent.submit(noteForm);
    expect(
      await screen.findByRole("alert", {
        name: "The action could not be completed. Retry the same action or start a new one.",
      }),
    ).toBeTruthy();
    const firstRequestKey = requestKey(fetchMock.mock.calls[0] ?? []);

    fireEvent.click(within(noteForm).getByRole("button", { name: "Retry same action" }));
    expect(
      await screen.findByRole("alert", {
        name: "The action needs review. Retry the same action or start a new one.",
      }),
    ).toBeTruthy();
    expect(requestKey(fetchMock.mock.calls[1] ?? [])).toBe(firstRequestKey);
    expect(uuid).toHaveBeenCalledTimes(1);
    expect(screen.getByLabelText("Work note")).toHaveProperty("value", "Synthetic note");
    expect(screen.getByLabelText("Work note reason")).toHaveProperty("value", "Synthetic reason");

    fireEvent.click(within(noteForm).getByRole("button", { name: "Start a new action" }));
    expect(screen.getByLabelText("Work note")).toHaveProperty("value", "");
    expect(screen.getByLabelText("Work note reason")).toHaveProperty("value", "");
  });

  test("submits escalation independently and resets its reason after completion", async () => {
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async (input, init) => resultFor(input, init, "completed")),
    );
    spyOn(crypto, "randomUUID").mockReturnValue(firstKey);
    renderActions();
    const escalationForm = screen.getByRole("form", {
      name: "Escalate ticket",
    });
    fireEvent.change(screen.getByLabelText("Escalation reason"), {
      target: { value: "Synthetic escalation reason" },
    });

    fireEvent.submit(escalationForm);

    expect(await screen.findByText("Escalation completed.")).toBeTruthy();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const call = fetchMock.mock.calls[0];
    if (call === undefined) {
      throw new Error("Expected one escalation request");
    }
    expect(String(call[0])).toContain("/escalations");
    expect(JSON.parse(String((call[1] as RequestInit).body))).toEqual({
      call_id: callId,
      reason: "Synthetic escalation reason",
    });
    expect(screen.getByLabelText("Escalation reason")).toHaveProperty("value", "");
  });

  test("renders Arabic labels and RTL with safe ticket text and no close action", async () => {
    const unsafeSubject = '<img src=x onerror="alert(1)"> Synthetic subject';
    renderActions({
      ...detail,
      tickets: [{ ...detail.tickets[0]!, subject: unsafeSubject }],
    });

    fireEvent.change(screen.getByLabelText("Language"), {
      target: { value: "ar" },
    });

    const region = await screen.findByRole("region", {
      name: "إجراءات التذكرة",
    });
    expect(region.getAttribute("dir")).toBe("rtl");
    expect(region.getAttribute("lang")).toBe("ar");
    expect(screen.getByLabelText("ملاحظة العمل")).toBeTruthy();
    expect(screen.getByLabelText("سبب ملاحظة العمل")).toBeTruthy();
    expect(screen.getByLabelText("سبب التصعيد")).toBeTruthy();
    expect(screen.getByText(unsafeSubject).tagName).toBe("P");
    expect(document.querySelector("img")).toBeNull();
    expect(screen.queryByRole("button", { name: /close ticket|إغلاق التذكرة/iu })).toBeNull();
    expect(document.body.textContent).not.toContain("Close ticket");
  });
});
