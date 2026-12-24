import { z } from "zod";

import type { OperatorSessionResponse } from "@/api/generated/types.gen";

import {
  OPERATOR_DISPLAY_IDENTITY_STORAGE_KEY,
  clearOperatorDisplayIdentity,
  operatorFetch,
  operatorPage,
} from "./api";

export const SYNTHETIC_OPERATOR_ID = "synthetic-operator";
const SESSION_PATH = "/api/operator/session";

const sessionResponseSchema = z
  .object({
    operator_id: z.string().min(1),
    role: z.string().min(1),
    expires_at: z
      .string()
      .refine((value) => !Number.isNaN(Date.parse(value)), "Invalid expiry"),
  })
  .strict();

export const validateOperatorId = (operatorId: string): string | null => {
  const normalized = operatorId.trim();
  return normalized === SYNTHETIC_OPERATOR_ID ? normalized : null;
};

/** The only operator value persisted in the browser: a display label, never an authorization token. */
export const getOperatorDisplayIdentity = (): string | null => {
  try {
    return window.sessionStorage.getItem(OPERATOR_DISPLAY_IDENTITY_STORAGE_KEY);
  } catch {
    return null;
  }
};

const storeOperatorDisplayIdentity = (operatorId: string): void => {
  try {
    window.sessionStorage.setItem(
      OPERATOR_DISPLAY_IDENTITY_STORAGE_KEY,
      operatorId
    );
  } catch {
    // The HTTP-only cookie still authorizes the session when display storage is unavailable.
  }
};

export const signIn = async (
  operatorId: string
): Promise<OperatorSessionResponse> => {
  const normalized = validateOperatorId(operatorId);
  if (normalized === null) {
    throw new Error("Invalid synthetic operator ID");
  }

  // A browser supplies Origin on this same-origin POST, as required by the Task 3 route.
  // Origin is a forbidden header, so script must not try to set or override it.
  const response = await operatorFetch(SESSION_PATH, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ operator_id: normalized }),
  });
  if (!response.ok) {
    throw new Error("Operator sign-in failed");
  }

  let body: unknown;
  try {
    body = await response.json();
  } catch {
    throw new Error("Operator sign-in failed");
  }
  const parsed = sessionResponseSchema.safeParse(body);
  if (!parsed.success) {
    throw new Error("Operator sign-in failed");
  }

  storeOperatorDisplayIdentity(parsed.data.operator_id);
  return parsed.data;
};

export const signOut = async (): Promise<void> => {
  const response = await operatorFetch(SESSION_PATH, { method: "DELETE" });
  if (!response.ok) {
    throw new Error("Operator sign-out failed");
  }

  // The server's DELETE response revokes the record and clears both cookies. Only after that
  // response do we drop the display label and navigate; script never handles the HTTP-only cookie.
  clearOperatorDisplayIdentity();
  operatorPage.toSignIn();
};
