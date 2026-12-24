import { afterEach, beforeEach, describe, expect, spyOn, test } from "bun:test";

import {
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";

import { operatorPage } from "@/operator/api";

import { SignInPage } from "./sign-in";

const fetchStub = (
  implementation: (
    input: string | URL | Request,
    init?: RequestInit
  ) => Promise<Response>
): typeof fetch => Object.assign(implementation, { preconnect: () => {} });

describe("operator sign-in route", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
  });

  afterEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
    document.documentElement.lang = "en";
    document.documentElement.dir = "ltr";
  });

  test("defaults to synthetic-operator and redirects after a successful POST", async () => {
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () =>
        new Response(
          JSON.stringify({
            operator_id: "synthetic-operator",
            role: "operator",
            expires_at: "2026-12-23T14:00:00Z",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } }
        )
      )
    );
    const redirect = spyOn(operatorPage, "toCalls").mockImplementation(() => {
      /* jsdom cannot navigate */
    });
    render(<SignInPage />);

    const input = screen.getByLabelText("Operator ID");
    expect(input).toHaveProperty("value", "synthetic-operator");
    expect(screen.getByText(/Synthetic demo:/u)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    await waitFor(() => expect(redirect).toHaveBeenCalledTimes(1));
    const call = fetchMock.mock.calls[0];
    if (call === undefined) {
      throw new Error("Expected one sign-in request");
    }
    expect(call[1]?.method).toBe("POST");
    expect(JSON.parse(String(call[1]?.body))).toEqual({
      operator_id: "synthetic-operator",
    });
  });

  test("shows localized validation and makes no request for a blank identity", async () => {
    const fetchMock = spyOn(globalThis, "fetch");
    render(<SignInPage />);

    fireEvent.change(screen.getByLabelText("Language"), {
      target: { value: "ar" },
    });
    fireEvent.change(await screen.findByLabelText("معرّف المشغل"), {
      target: { value: " " },
    });
    fireEvent.click(screen.getByRole("button", { name: "تسجيل الدخول" }));

    expect(
      await screen.findByRole("alert", {
        name: "أدخل synthetic-operator لاستخدام هذا العرض التجريبي.",
      })
    ).toBeTruthy();
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
