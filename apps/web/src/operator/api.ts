import { client } from "@/api/generated/client.gen";

export const OPERATOR_DISPLAY_IDENTITY_STORAGE_KEY =
  "dda-operator-display-identity";

const CSRF_COOKIE = "dda_operator_csrf";
const CSRF_HEADER = "x-operator-csrf";
const SAFE_METHODS = new Set(["GET", "HEAD", "OPTIONS"]);

/** Indirection for full-page navigations, which clear in-memory call data; tests can observe them. */
export const operatorPage = {
  toSignIn: () => {
    window.location.replace("/operator/sign-in");
  },
  toCalls: () => {
    window.location.assign("/operator/calls");
  },
};

export const clearOperatorDisplayIdentity = (): void => {
  try {
    window.sessionStorage.removeItem(OPERATOR_DISPLAY_IDENTITY_STORAGE_KEY);
  } catch {
    // Display state is optional; authorization remains entirely server-side.
  }
};

const readCookie = (name: string): string | null => {
  if (typeof document === "undefined") {
    return null;
  }

  const prefix = `${name}=`;
  for (const part of document.cookie.split(";")) {
    const cookie = part.trim();
    if (!cookie.startsWith(prefix)) {
      continue;
    }
    const value = cookie.slice(prefix.length);
    try {
      return decodeURIComponent(value);
    } catch {
      return value;
    }
  }

  return null;
};

/** Resolve through the generated client's base URL, then enforce this prototype's same-origin boundary. */
const operatorUrl = (input: string): string => {
  if (typeof window === "undefined") {
    throw new Error("Operator requests require a browser origin");
  }

  const origin = window.location.origin;
  const direct = new URL(input, origin);
  if (direct.origin !== origin) {
    throw new Error("Cross-origin operator requests are not allowed");
  }

  // Absolute and protocol-relative inputs must not be prefixed by the generated base URL.
  if (/^[a-z][a-z\d+.-]*:/iu.test(input) || input.startsWith("//")) {
    return direct.href;
  }

  const resolved = new URL(client.buildUrl({ url: input }), origin);
  if (resolved.origin !== origin) {
    throw new Error("Cross-origin operator requests are not allowed");
  }

  return resolved.href;
};

export const operatorFetch = async (
  input: string,
  init: RequestInit & { idempotencyKey?: string } = {}
): Promise<Response> => {
  const { idempotencyKey, ...requestInit } = init;
  const method = (requestInit.method ?? "GET").toUpperCase();
  const headers = new Headers(requestInit.headers);

  // The readable cookie is the only accepted source; never trust a caller-supplied CSRF value.
  headers.delete(CSRF_HEADER);
  if (!SAFE_METHODS.has(method)) {
    const csrf = readCookie(CSRF_COOKIE);
    if (csrf !== null && csrf !== "") {
      headers.set(CSRF_HEADER, csrf);
    }
  }
  if (idempotencyKey !== undefined) {
    headers.set("Idempotency-Key", idempotencyKey);
  }

  const response = await fetch(operatorUrl(input), {
    ...requestInit,
    headers,
    credentials: "include",
  });

  if (response.status === 401) {
    clearOperatorDisplayIdentity();
    operatorPage.toSignIn();
    // Do not read or return a 401 body: it must never become a source of call data.
    throw new Error("Operator authentication required");
  }

  return response;
};
