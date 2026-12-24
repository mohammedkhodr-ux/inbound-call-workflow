import { afterEach, beforeEach, describe, expect, spyOn, test } from "bun:test";

import {
  OPERATOR_DISPLAY_IDENTITY_STORAGE_KEY,
  operatorPage,
} from "./api";
import {
  SYNTHETIC_OPERATOR_ID,
  getOperatorDisplayIdentity,
  signIn,
  signOut,
} from "./session";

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

  throw new Error("Expected the session operation to reject");
};

const sessionResponse = () =>
  new Response(
    JSON.stringify({
      operator_id: SYNTHETIC_OPERATOR_ID,
      role: "operator",
      expires_at: "2026-12-23T14:00:00Z",
    }),
    { status: 200, headers: { "Content-Type": "application/json" } }
  );

describe("operator session flow", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
    document.cookie = "dda_operator_session=; Max-Age=0; Path=/";
    document.cookie = "dda_operator_csrf=; Max-Age=0; Path=/";
  });

  afterEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
    document.cookie = "dda_operator_session=; Max-Age=0; Path=/";
    document.cookie = "dda_operator_csrf=; Max-Age=0; Path=/";
  });

  test("validates the allowlisted synthetic identity before any request", async () => {
    const fetchMock = spyOn(globalThis, "fetch");

    await rejection(signIn(" "));
    await rejection(signIn("another-operator"));

    expect(fetchMock).not.toHaveBeenCalled();
    expect(getOperatorDisplayIdentity()).toBeNull();
  });

  test("signs in with POST and stores only the display identity", async () => {
    document.cookie = "dda_operator_session=synthetic-session; Path=/";
    document.cookie = "dda_operator_csrf=synthetic-csrf; Path=/";
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => sessionResponse())
    );

    const session = await signIn(`  ${SYNTHETIC_OPERATOR_ID}  `);

    expect(session).toEqual({
      operator_id: SYNTHETIC_OPERATOR_ID,
      role: "operator",
      expires_at: "2026-12-23T14:00:00Z",
    });
    const call = fetchMock.mock.calls[0];
    if (call === undefined) {
      throw new Error("Expected one sign-in request");
    }
    expect(String(call[0])).toBe("http://localhost/api/operator/session");
    expect(call[1]?.method).toBe("POST");
    expect(call[1]?.credentials).toBe("include");
    expect(JSON.parse(String(call[1]?.body))).toEqual({
      operator_id: SYNTHETIC_OPERATOR_ID,
    });
    expect(getOperatorDisplayIdentity()).toBe(SYNTHETIC_OPERATOR_ID);
    expect(window.sessionStorage.length).toBe(1);
    const stored = window.sessionStorage.getItem(
      OPERATOR_DISPLAY_IDENTITY_STORAGE_KEY
    );
    expect(stored).toBe(SYNTHETIC_OPERATOR_ID);
    expect(stored).not.toContain("synthetic-session");
    expect(stored).not.toContain("synthetic-csrf");
  });

  test("sign-out sends CSRF and redirects only after the cookie-clearing DELETE answers", async () => {
    document.cookie = "dda_operator_csrf=synthetic-csrf; Path=/";
    window.sessionStorage.setItem(
      OPERATOR_DISPLAY_IDENTITY_STORAGE_KEY,
      SYNTHETIC_OPERATOR_ID
    );
    let answer: ((response: Response) => void) | undefined;
    const pending = new Promise<Response>((resolve) => {
      answer = resolve;
    });
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(() => pending)
    );
    const redirect = spyOn(operatorPage, "toSignIn").mockImplementation(() => {
      /* jsdom cannot navigate */
    });

    const signingOut = signOut();
    await Promise.resolve();
    expect(redirect).not.toHaveBeenCalled();

    if (answer === undefined) {
      throw new Error("Expected the DELETE to be pending");
    }
    // Task 3's route contract clears both dda_operator cookies on this 204 response.
    answer(
      new Response(null, {
        status: 204,
        headers: [
          ["Set-Cookie", "dda_operator_session=; Max-Age=0; Path=/"],
          ["Set-Cookie", "dda_operator_csrf=; Max-Age=0; Path=/"],
        ],
      })
    );
    await signingOut;

    const call = fetchMock.mock.calls[0];
    if (call === undefined) {
      throw new Error("Expected one sign-out request");
    }
    expect(call[1]?.method).toBe("DELETE");
    expect(call[1]?.credentials).toBe("include");
    expect(new Headers(call[1]?.headers).get("x-operator-csrf")).toBe(
      "synthetic-csrf"
    );
    expect(redirect).toHaveBeenCalledTimes(1);
    expect(getOperatorDisplayIdentity()).toBeNull();
  });

  test("does not redirect when the server refuses sign-out", async () => {
    document.cookie = "dda_operator_csrf=synthetic-csrf; Path=/";
    spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => new Response(null, { status: 403 }))
    );
    const redirect = spyOn(operatorPage, "toSignIn").mockImplementation(() => {
      /* jsdom cannot navigate */
    });

    await rejection(signOut());

    expect(redirect).not.toHaveBeenCalled();
  });
});
