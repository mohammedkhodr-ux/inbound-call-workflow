import { afterEach, beforeEach, describe, expect, spyOn, test } from "bun:test";

import {
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";

import { operatorPage } from "@/operator/api";
import { OperatorI18nProvider } from "@/operator/i18n";

import { OperatorShell } from "./operator-shell";

const fetchStub = (
  implementation: (
    input: string | URL | Request,
    init?: RequestInit
  ) => Promise<Response>
): typeof fetch => Object.assign(implementation, { preconnect: () => {} });

describe("OperatorShell", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
    document.cookie = "dda_operator_csrf=; Max-Age=0; Path=/";
  });

  afterEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
    document.cookie = "dda_operator_csrf=; Max-Age=0; Path=/";
    document.documentElement.lang = "en";
    document.documentElement.dir = "ltr";
  });

  test("keeps the synthetic banner visible through localized loading and error states", async () => {
    const view = render(
      <OperatorI18nProvider>
        <OperatorShell loading>
          <p>Call review</p>
        </OperatorShell>
      </OperatorI18nProvider>
    );

    expect(screen.getByText(/Synthetic demo:/u)).toBeTruthy();
    expect(screen.getByText("Loading operator console…")).toBeTruthy();
    expect(screen.queryByText("Call review")).toBeNull();

    fireEvent.change(screen.getByLabelText("Language"), {
      target: { value: "ar" },
    });
    expect(await screen.findByText("جارٍ تحميل لوحة المشغل…")).toBeTruthy();
    expect(screen.getByText(/عرض تجريبي اصطناعي:/u)).toBeTruthy();
    expect(document.documentElement.dir).toBe("rtl");

    view.rerender(
      <OperatorI18nProvider>
        <OperatorShell error>
          <p>Call review</p>
        </OperatorShell>
      </OperatorI18nProvider>
    );
    expect(
      screen.getByRole("alert", { name: "تعذر تحميل لوحة المشغل. حاول مرة أخرى." })
    ).toBeTruthy();
    expect(screen.getByText(/عرض تجريبي اصطناعي:/u)).toBeTruthy();
  });

  test("uses the real sign-out flow from the shell", async () => {
    document.cookie = "dda_operator_csrf=synthetic-csrf; Path=/";
    spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => new Response(null, { status: 204 }))
    );
    const redirect = spyOn(operatorPage, "toSignIn").mockImplementation(() => {
      /* jsdom cannot navigate */
    });
    render(
      <OperatorI18nProvider>
        <OperatorShell>
          <p>Call review</p>
        </OperatorShell>
      </OperatorI18nProvider>
    );

    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));

    await waitFor(() => expect(redirect).toHaveBeenCalledTimes(1));
  });
});
