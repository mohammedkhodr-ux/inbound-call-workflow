import { createFileRoute } from "@tanstack/react-router";
import { useState } from "react";
import type { FormEvent } from "react";

import { OperatorShell } from "@/components/operator-shell";
import { operatorPage } from "@/operator/api";
import { OperatorI18nProvider, useOperatorI18n } from "@/operator/i18n";
import {
  SYNTHETIC_OPERATOR_ID,
  signIn,
  validateOperatorId,
} from "@/operator/session";

type SignInError = "validation" | "request" | null;

const SignInForm = () => {
  const { texts } = useOperatorI18n();
  const [operatorId, setOperatorId] = useState(SYNTHETIC_OPERATOR_ID);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<SignInError>(null);

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const normalized = validateOperatorId(operatorId);
    if (normalized === null) {
      setError("validation");
      return;
    }

    setPending(true);
    setError(null);
    try {
      await signIn(normalized);
      operatorPage.toCalls();
    } catch {
      setPending(false);
      setError("request");
    }
  };

  const message =
    error === "validation"
      ? texts.signInValidation
      : error === "request"
        ? texts.signInError
        : null;

  return (
    <OperatorShell showSessionControls={false}>
      <section className="mx-auto max-w-md rounded-lg border border-slate-200 bg-white p-6 shadow-sm">
        <h2 className="text-2xl font-semibold">{texts.signInTitle}</h2>
        <p className="mt-2 text-sm text-slate-700">{texts.signInDescription}</p>
        <form className="mt-6 flex flex-col gap-4" noValidate onSubmit={submit}>
          <div className="flex flex-col gap-1.5">
            <label htmlFor="operator-id" className="text-sm font-medium">
              {texts.operatorId}
            </label>
            <input
              id="operator-id"
              name="operator-id"
              type="text"
              dir="ltr"
              autoComplete="username"
              required
              aria-invalid={error === "validation"}
              aria-describedby={message === null ? undefined : "sign-in-message"}
              className="rounded-md border border-slate-300 px-3 py-2 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-700"
              value={operatorId}
              disabled={pending}
              onChange={(event) => {
                setOperatorId(event.target.value);
                setError(null);
              }}
            />
          </div>
          {message === null ? null : (
            <p
              id="sign-in-message"
              role="alert"
              aria-label={message}
              className="rounded-md bg-red-50 p-3 text-sm text-red-900"
            >
              {message}
            </p>
          )}
          <button
            type="submit"
            disabled={pending}
            className="rounded-md bg-slate-900 px-4 py-2 font-medium text-white hover:bg-slate-700 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-700 disabled:opacity-60"
          >
            {pending ? texts.signingIn : texts.signIn}
          </button>
        </form>
      </section>
    </OperatorShell>
  );
};

export const SignInPage = () => (
  <OperatorI18nProvider>
    <SignInForm />
  </OperatorI18nProvider>
);

export const Route = createFileRoute("/operator/sign-in")({
  component: SignInPage,
});
