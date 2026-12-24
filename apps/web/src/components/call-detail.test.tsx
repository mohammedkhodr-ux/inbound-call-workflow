import { afterEach, beforeEach, describe, expect, spyOn, test } from "bun:test";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

import type { CallDetail as CallDetailData } from "@/api/generated/types.gen";
import { OperatorI18nProvider } from "@/operator/i18n";
import { callDetailQuery } from "@/operator/queries";

import { CallDetail } from "./call-detail";
import { OperatorShell } from "./operator-shell";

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

const callId = "synthetic-call/101?<unsafe>";
const summary = "Synthetic grounded summary";
const detail: CallDetailData = {
  call_id: callId,
  language: "en",
  summary,
  tickets: [
    {
      ticket_id: "INC-1001",
      subject: "Synthetic password reset",
      state: "open",
      sentiment: "negative",
      work_notes: "Synthetic baseline work note",
    },
  ],
  consent_evidence: {
    ticket_id: "INC-1001",
    question: "Synthetic consent question",
    answer: "Yes",
    turn_index: 2,
  },
  delivery: [
    {
      channel: "email",
      state: "sent",
      created_at: "2026-12-23T10:42:00Z",
      updated_at: "2026-12-23T10:43:00Z",
      delivered_at: "2026-12-23T10:43:00Z",
    },
  ],
  survey: {
    call_id: callId,
    rating: 5,
    comment: "Synthetic survey comment",
    submitted_at: "2026-12-23T10:44:00Z",
  },
  review_state: "open",
};

const renderDetail = (
  id = callId,
  client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
) => {
  render(
    <QueryClientProvider client={client}>
      <OperatorI18nProvider>
        <OperatorShell>
          <CallDetail callId={id} />
        </OperatorShell>
      </OperatorI18nProvider>
    </QueryClientProvider>
  );
  return client;
};

describe("CallDetail", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    document.documentElement.lang = "en";
    document.documentElement.dir = "ltr";
    document.cookie = "dda_operator_csrf=; Max-Age=0; Path=/";
  });

  afterEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    document.documentElement.lang = "en";
    document.documentElement.dir = "ltr";
    document.cookie = "dda_operator_csrf=; Max-Age=0; Path=/";
  });

  test("initial-contact-exclusion", async () => {
    const privateValues = [
      "Synthetic Caller",
      "synthetic.caller@example.invalid",
      "+971500000000",
      "synthetic-oidc-state",
      "synthetic-pkce-verifier",
      "synthetic-context-token",
      "synthetic-call-session",
      "synthetic-webhook-secret",
      "synthetic-provider-credential",
    ];
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () =>
        jsonResponse({
          ...detail,
          full_name: privateValues[0],
          email: privateValues[1],
          phone_number: privateValues[2],
          oidc_state: privateValues[3],
          code_verifier: privateValues[4],
          context_token: privateValues[5],
          session_id: privateValues[6],
          webhook_secret: privateValues[7],
          provider_credentials: privateValues[8],
        })
      )
    );
    const client = renderDetail();

    expect(await screen.findByText(summary)).toBeTruthy();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const request = fetchMock.mock.calls[0];
    if (request === undefined) {
      throw new Error("Expected one initial detail request");
    }
    const url = new URL(String(request[0]));
    expect(url.pathname).toBe(
      "/api/operator/calls/synthetic-call%2F101%3F%3Cunsafe%3E"
    );
    expect(url.search).toBe("");
    expect(request[1]?.method).toBe("GET");
    expect(request[1]?.body).toBeUndefined();
    for (const value of privateValues) {
      expect(document.body.textContent).not.toContain(value);
      expect(JSON.stringify(client.getQueryData(callDetailQuery(callId).queryKey))).not.toContain(
        value
      );
    }
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
  });

  test("test_arabic_layout_and_untrusted_text_are_safe", async () => {
    const unsafeSummary = '<img src=x onerror="alert(1)"> Summary';
    const unsafeSubject = '<script>alert("ticket")</script> Subject';
    const unsafeConsent = '<svg onload="alert(1)"> Consent';
    const unsafeComment = '<img src=x onerror="alert(2)"> Survey';
    spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () =>
        jsonResponse({
          ...detail,
          summary: unsafeSummary,
          tickets: [{ ...detail.tickets[0], subject: unsafeSubject }],
          consent_evidence: {
            ...detail.consent_evidence,
            question: unsafeConsent,
          },
          survey: { ...detail.survey, comment: unsafeComment },
        })
      )
    );
    renderDetail();

    expect(await screen.findByText(unsafeSummary)).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Language"), {
      target: { value: "ar" },
    });

    const region = await screen.findByRole("region", {
      name: "تفاصيل المكالمة",
    });
    expect(region.getAttribute("dir")).toBe("rtl");
    expect(region.getAttribute("lang")).toBe("ar");
    expect(document.documentElement.dir).toBe("rtl");
    expect(screen.getByText(unsafeSummary).tagName).toBe("P");
    expect(screen.getByText(unsafeSubject).tagName).toBe("P");
    expect(screen.getByText(unsafeConsent).tagName).toBe("P");
    expect(screen.getByText(unsafeComment).tagName).toBe("P");
    expect(document.querySelector("img")).toBeNull();
    expect(document.querySelector("script")).toBeNull();
    expect(document.querySelector("svg")).toBeNull();
  });

  test("delivery-timeline", async () => {
    spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => jsonResponse(detail))
    );
    renderDetail();

    expect(await screen.findByText("Delivery timeline")).toBeTruthy();
    expect(screen.getByText("email")).toBeTruthy();
    expect(screen.getByText("sent")).toBeTruthy();
    expect(screen.getByText("2026-12-23T10:42:00Z")).toBeTruthy();
    expect(screen.getAllByText("2026-12-23T10:43:00Z")).toHaveLength(2);
    expect(screen.getByText("Survey")).toBeTruthy();
    expect(screen.getByText("5")).toBeTruthy();
    expect(screen.getByText("Synthetic survey comment")).toBeTruthy();
    expect(screen.getByText("Synthetic baseline work note")).toBeTruthy();
  });

  test("shows localized loading, error, and empty states without server details", async () => {
    let answer: ((response: Response) => void) | undefined;
    const pending = new Promise<Response>((resolve) => {
      answer = resolve;
    });
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(() => pending)
    );
    renderDetail();
    expect(await screen.findByText("Loading call detail…")).toBeTruthy();
    if (answer === undefined) {
      throw new Error("Expected the detail request to be pending");
    }
    answer(
      jsonResponse({
        ...detail,
        summary: null,
        tickets: [],
        consent_evidence: null,
        delivery: [],
        survey: null,
      })
    );
    expect(await screen.findByText("No summary provided.")).toBeTruthy();
    expect(screen.getByText("No tickets.")).toBeTruthy();
    expect(screen.getByText("No consent evidence.")).toBeTruthy();
    expect(screen.getByText("No delivery events.")).toBeTruthy();
    expect(screen.getByText("No survey response.")).toBeTruthy();

    fetchMock.mockImplementation(
      fetchStub(async () =>
        jsonResponse({ detail: "sensitive upstream value" }, 500)
      )
    );
    renderDetail("another-call");
    expect(
      await screen.findByRole("alert", {
        name: "The call detail could not be loaded. Try again.",
      })
    ).toBeTruthy();
    expect(screen.queryByText("sensitive upstream value")).toBeNull();
  });

  test("test_stale_detail_offers_refresh_without_overwrite", async () => {
    const original = { ...detail, summary: "Original summary" };
    const updated = { ...detail, summary: "Updated summary" };
    let requestCount = 0;
    let answerRefresh: ((response: Response) => void) | undefined;
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(() => {
        requestCount += 1;
        if (requestCount === 1) {
          return Promise.resolve(jsonResponse(original));
        }
        return new Promise<Response>((resolve) => {
          answerRefresh = resolve;
        });
      })
    );
    const client = renderDetail();

    expect(await screen.findByText("Original summary")).toBeTruthy();
    await client.invalidateQueries({
      queryKey: callDetailQuery(callId).queryKey,
      refetchType: "none",
    });
    const refresh = await screen.findByRole("button", {
      name: "Refresh call detail",
    });
    expect(refresh).toBeTruthy();
    expect(callDetailQuery(callId).refetchOnWindowFocus).toBe(false);
    expect(callDetailQuery(callId).refetchOnReconnect).toBe(false);
    expect(callDetailQuery(callId).refetchOnMount).toBe(false);

    window.dispatchEvent(new Event("focus"));
    window.dispatchEvent(new Event("online"));
    await new Promise((resolve) => setTimeout(resolve, 30));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Original summary")).toBeTruthy();

    fireEvent.click(refresh);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(screen.getByText("Original summary")).toBeTruthy();
    expect(screen.queryByText("Updated summary")).toBeNull();
    if (answerRefresh === undefined) {
      throw new Error("Expected the explicit refresh to be pending");
    }
    answerRefresh(jsonResponse(updated));
    expect(await screen.findByText("Updated summary")).toBeTruthy();
    expect(screen.queryByText("Original summary")).toBeNull();
  });
});
