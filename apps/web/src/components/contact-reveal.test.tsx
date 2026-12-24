import { afterEach, beforeEach, describe, expect, spyOn, test } from "bun:test";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";

import { OperatorI18nProvider } from "@/operator/i18n";

import { ContactReveal } from "./contact-reveal";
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
const contact = {
  full_name: "Synthetic Caller",
  email: "synthetic.caller@example.invalid",
  phone_number: "+971500000000",
};

const renderReveal = () => {
  const client = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  render(
    <QueryClientProvider client={client}>
      <OperatorI18nProvider>
        <OperatorShell>
          <ContactReveal callId={callId} />
        </OperatorShell>
      </OperatorI18nProvider>
    </QueryClientProvider>
  );
  return client;
};

describe("ContactReveal", () => {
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

  test("reveal-success", async () => {
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () =>
        jsonResponse({
          ...contact,
          session_id: "must-not-be-rendered",
          provider_credentials: "must-not-be-stored",
        })
      )
    );
    const client = renderReveal();

    expect(
      screen.getByRole("button", { name: "Show contact details" })
    ).toBeTruthy();
    for (const value of Object.values(contact)) {
      expect(document.body.textContent).not.toContain(value);
    }

    fireEvent.click(
      screen.getByRole("button", { name: "Show contact details" })
    );

    expect(await screen.findByText(contact.full_name)).toBeTruthy();
    expect(screen.getByText(contact.email)).toBeTruthy();
    expect(screen.getByText(contact.phone_number)).toBeTruthy();
    expect(screen.queryByText("must-not-be-rendered")).toBeNull();
    expect(screen.queryByText("must-not-be-stored")).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const request = fetchMock.mock.calls[0];
    if (request === undefined) {
      throw new Error("Expected one contact-reveal request");
    }
    const url = new URL(String(request[0]));
    expect(url.pathname).toBe(
      "/api/operator/calls/synthetic-call%2F101%3F%3Cunsafe%3E/contact-reveal"
    );
    expect(url.search).toBe("");
    expect(request[1]?.method).toBe("POST");
    expect(request[1]?.credentials).toBe("include");
    expect(new Headers(request[1]?.headers).get("x-operator-csrf")).toBe(
      "synthetic-csrf"
    );
    expect(String(request[0])).not.toContain(contact.email);
    expect(window.localStorage.length).toBe(0);
    expect(window.sessionStorage.length).toBe(0);
    const storedState = JSON.stringify(
      client.getMutationCache().getAll().map((mutation) => mutation.state)
    );
    for (const value of [...Object.values(contact), "must-not-be-stored"]) {
      expect(storedState).not.toContain(value);
    }
  });

  test("reveal-failure", async () => {
    spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () =>
        jsonResponse(
          {
            detail: "Synthetic Caller synthetic.caller@example.invalid",
            full_name: "Synthetic Caller",
          },
          500
        )
      )
    );
    renderReveal();

    fireEvent.click(
      screen.getByRole("button", { name: "Show contact details" })
    );

    expect(
      await screen.findByRole("alert", {
        name: "Contact details could not be revealed. Try again.",
      })
    ).toBeTruthy();
    expect(screen.queryByText("Synthetic Caller")).toBeNull();
    expect(
      screen.queryByText("synthetic.caller@example.invalid")
    ).toBeNull();
    expect(screen.queryByText("Full name")).toBeNull();
    expect(screen.queryByText("Not provided")).toBeNull();
    expect(
      screen.getByRole("button", { name: "Show contact details" })
    ).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Language"), {
      target: { value: "ar" },
    });
    expect(
      await screen.findByRole("alert", {
        name: "تعذر كشف بيانات الاتصال. حاول مرة أخرى.",
      })
    ).toBeTruthy();
    expect(screen.queryByText("Synthetic Caller")).toBeNull();
  });
});
