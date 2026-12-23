import { afterEach, beforeEach, describe, expect, spyOn, test } from "bun:test";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

import type { CallQueueItem } from "@/api/generated/types.gen";
import { OperatorI18nProvider } from "@/operator/i18n";

import { CallQueue } from "./call-queue";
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

const openCall: CallQueueItem = {
  call_id: "synthetic-call-101",
  created_at: "2026-12-23T10:42:00Z",
  language: "en",
  disposition: "closed",
  ticket_count: 1,
  delivery_health: "sent",
  review_state: "open",
};

const renderQueue = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  return render(
    <QueryClientProvider client={client}>
      <OperatorI18nProvider>
        <OperatorShell>
          <CallQueue />
        </OperatorShell>
      </OperatorI18nProvider>
    </QueryClientProvider>
  );
};

describe("CallQueue", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    document.documentElement.lang = "en";
    document.documentElement.dir = "ltr";
  });

  afterEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    document.documentElement.lang = "en";
    document.documentElement.dir = "ltr";
  });

  test("renders only approved fields, null ticket projections, safe text, and detail hrefs", async () => {
    const unsafeDisposition = '<img src=x onerror="alert(1)">';
    const requiredCall: CallQueueItem = {
      call_id: "synthetic-call/102?<unsafe>",
      created_at: "2026-12-23T10:37:00Z",
      language: "ar",
      disposition: unsafeDisposition,
      ticket_count: null,
      delivery_health: "failed",
      review_state: "required",
    };
    spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => jsonResponse([openCall, requiredCall]))
    );

    renderQueue();

    expect(
      await screen.findByRole("link", { name: openCall.call_id })
    ).toHaveProperty(
      "href",
      "http://localhost/operator/calls/synthetic-call-101"
    );
    expect(
      screen.getByRole("link", { name: requiredCall.call_id })
    ).toHaveProperty(
      "href",
      "http://localhost/operator/calls/synthetic-call%2F102%3F%3Cunsafe%3E"
    );
    expect(
      screen.getAllByRole("columnheader").map((header) => header.textContent)
    ).toEqual([
      "Created at",
      "Call ID",
      "Language",
      "Disposition",
      "Tickets",
      "Delivery",
      "Review",
    ]);
    expect(screen.getByText(openCall.created_at)).toBeTruthy();
    expect(screen.getByText(requiredCall.created_at)).toBeTruthy();
    expect(screen.getByText("Unavailable")).toBeTruthy();
    expect(screen.getByText("Sent")).toBeTruthy();
    expect(screen.getByText("Failed")).toBeTruthy();
    expect(screen.getByText("Required")).toBeTruthy();
    expect(screen.getByText(unsafeDisposition).tagName).toBe("TD");
    expect(document.querySelector("img")).toBeNull();
    expect(screen.getByText(/Synthetic demo:/u)).toBeTruthy();
  });

  test("applies review, language, and disposition filters with the bounded limit", async () => {
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => jsonResponse([]))
    );
    renderQueue();
    expect(
      await screen.findByText("No calls match these filters.")
    ).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Review state"), {
      target: { value: "required" },
    });
    fireEvent.change(screen.getByLabelText("Call language"), {
      target: { value: "ar" },
    });
    fireEvent.change(screen.getByLabelText("Disposition"), {
      target: { value: "closed" },
    });

    await waitFor(() => {
      const call = fetchMock.mock.calls[fetchMock.mock.calls.length - 1];
      if (call === undefined) {
        throw new Error("Expected filtered queue requests");
      }
      const url = new URL(String(call[0]));
      expect(url.searchParams.get("review")).toBe("required");
      expect(url.searchParams.get("language")).toBe("ar");
      expect(url.searchParams.get("disposition")).toBe("closed");
      expect(url.searchParams.get("limit")).toBe("50");
    });
  });

  test("shows localized loading and empty states without losing the synthetic banner", async () => {
    let answer: ((response: Response) => void) | undefined;
    const pending = new Promise<Response>((resolve) => {
      answer = resolve;
    });
    spyOn(globalThis, "fetch").mockImplementation(fetchStub(() => pending));
    renderQueue();

    expect(await screen.findByText("Loading calls…")).toBeTruthy();
    expect(screen.getByText(/Synthetic demo:/u)).toBeTruthy();
    if (answer === undefined) {
      throw new Error("Expected the queue request to be pending");
    }
    answer(jsonResponse([]));

    expect(
      await screen.findByText("No calls match these filters.")
    ).toBeTruthy();
    expect(screen.queryByText("Loading calls…")).toBeNull();
  });

  test("shows a value-free localized error instead of server details", async () => {
    spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () =>
        jsonResponse({ detail: "internal upstream detail" }, 500)
      )
    );
    renderQueue();

    expect(
      await screen.findByRole("alert", {
        name: "The call queue could not be loaded. Try again.",
      })
    ).toBeTruthy();
    expect(screen.queryByText("internal upstream detail")).toBeNull();
    expect(screen.getByText(/Synthetic demo:/u)).toBeTruthy();
  });

  test("renders complete Arabic copy and RTL while loading and empty", async () => {
    let answer: ((response: Response) => void) | undefined;
    const pending = new Promise<Response>((resolve) => {
      answer = resolve;
    });
    spyOn(globalThis, "fetch").mockImplementation(fetchStub(() => pending));
    renderQueue();

    fireEvent.change(screen.getByLabelText("Language"), {
      target: { value: "ar" },
    });

    const region = await screen.findByRole("region", {
      name: "قائمة المكالمات اللاحقة",
    });
    expect(region.getAttribute("dir")).toBe("rtl");
    expect(region.getAttribute("lang")).toBe("ar");
    expect(screen.getByText("جارٍ تحميل المكالمات…")).toBeTruthy();
    expect(document.documentElement.dir).toBe("rtl");
    if (answer === undefined) {
      throw new Error("Expected the Arabic queue request to be pending");
    }
    answer(jsonResponse([]));

    expect(
      await screen.findByText("لا توجد مكالمات تطابق عوامل التصفية.")
    ).toBeTruthy();
    expect(screen.getByText(/عرض تجريبي اصطناعي:/u)).toBeTruthy();
  });
});
