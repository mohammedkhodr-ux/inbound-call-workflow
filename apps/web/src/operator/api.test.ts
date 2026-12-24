import { afterEach, beforeEach, describe, expect, spyOn, test } from "bun:test";

import {
  OPERATOR_DISPLAY_IDENTITY_STORAGE_KEY,
  operatorFetch,
  operatorPage,
} from "./api";

const fetchStub = (
  implementation: (
    input: string | URL | Request,
    init?: RequestInit
  ) => Promise<Response>
): typeof fetch => Object.assign(implementation, { preconnect: () => {} });

const rejection = async (promise: Promise<unknown>): Promise<Error> => {
  try {
    await promise;
  } catch (error) {
    if (error instanceof Error) {
      return error;
    }
    throw error;
  }

  throw new Error("Expected the operator request to reject");
};

describe("operatorFetch", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    document.cookie = "dda_operator_csrf=; Max-Age=0; Path=/";
  });

  afterEach(() => {
    window.sessionStorage.clear();
    document.cookie = "dda_operator_csrf=; Max-Age=0; Path=/";
  });

  test("uses same-origin credentials, CSRF, and an idempotency key on mutations", async () => {
    document.cookie = "dda_operator_csrf=synthetic-csrf; Path=/";
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => new Response(null, { status: 200 }))
    );

    await operatorFetch("/api/operator/tickets/INC1/work-notes", {
      method: "POST",
      idempotencyKey: "stable-synthetic-key",
    });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const call = fetchMock.mock.calls[0];
    if (call === undefined) {
      throw new Error("Expected one fetch call");
    }
    const [input, init] = call;
    const headers = new Headers(init?.headers);
    expect(String(input)).toBe(
      "http://localhost/api/operator/tickets/INC1/work-notes"
    );
    expect(init?.credentials).toBe("include");
    expect(headers.get("x-operator-csrf")).toBe("synthetic-csrf");
    expect(headers.get("Idempotency-Key")).toBe("stable-synthetic-key");
    expect(init).not.toHaveProperty("idempotencyKey");
  });

  test("does not send a CSRF header on safe reads", async () => {
    document.cookie = "dda_operator_csrf=synthetic-csrf; Path=/";
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => new Response("[]", { status: 200 }))
    );

    await operatorFetch("/api/operator/calls");

    const call = fetchMock.mock.calls[0];
    if (call === undefined) {
      throw new Error("Expected one fetch call");
    }
    expect(new Headers(call[1]?.headers).has("x-operator-csrf")).toBe(false);
  });

  test("rejects a cross-origin URL before fetching or exposing CSRF", async () => {
    document.cookie = "dda_operator_csrf=synthetic-csrf; Path=/";
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => new Response(null, { status: 200 }))
    );

    await rejection(
      operatorFetch("https://attacker.example/api/operator/calls", {
        method: "POST",
      })
    );

    expect(fetchMock).not.toHaveBeenCalled();
  });

  test("redirects a 401 to sign-in without reading or returning call data", async () => {
    window.sessionStorage.setItem(
      OPERATOR_DISPLAY_IDENTITY_STORAGE_KEY,
      "synthetic-operator"
    );
    const response = new Response('{"call_id":"private-call"}', {
      status: 401,
      headers: { "Content-Type": "application/json" },
    });
    const readBody = spyOn(response, "text");
    spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => response)
    );
    const redirect = spyOn(operatorPage, "toSignIn").mockImplementation(() => {
      /* jsdom cannot navigate */
    });

    const error = await rejection(operatorFetch("/api/operator/calls"));

    expect(redirect).toHaveBeenCalledTimes(1);
    expect(readBody).not.toHaveBeenCalled();
    expect(error.message).not.toContain("private-call");
    expect(
      window.sessionStorage.getItem(OPERATOR_DISPLAY_IDENTITY_STORAGE_KEY)
    ).toBeNull();
  });
});
