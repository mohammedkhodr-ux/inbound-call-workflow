import { useMutation } from "@tanstack/react-query";
import { useId, useState } from "react";

import type { ContactDetails } from "@/api/generated/types.gen";
import { useOperatorI18n } from "@/operator/i18n";
import { contactRevealMutation } from "@/operator/queries";

const revealCopy = {
  en: {
    title: "Contact details",
    description: "Contact details stay hidden until you explicitly reveal them.",
    show: "Show contact details",
    pending: "Revealing contact details…",
    error: "Contact details could not be revealed. Try again.",
    fullName: "Full name",
    email: "Email",
    phone: "Phone number",
    empty: "No contact details were returned.",
  },
  ar: {
    title: "بيانات الاتصال",
    description: "تبقى بيانات الاتصال مخفية حتى تكشفها صراحة.",
    show: "إظهار بيانات الاتصال",
    pending: "جارٍ إظهار بيانات الاتصال…",
    error: "تعذر كشف بيانات الاتصال. حاول مرة أخرى.",
    fullName: "الاسم الكامل",
    email: "البريد الإلكتروني",
    phone: "رقم الهاتف",
    empty: "لم يتم إرجاع بيانات اتصال.",
  },
} as const;

type RevealState =
  | { callId: string; status: "idle" | "pending" | "error" }
  | { callId: string; status: "success"; details: ContactDetails };

export interface ContactRevealProps {
  callId: string;
}

/** Reveal contact values only through the audited, CSRF-protected mutation. */
export const ContactReveal = ({ callId }: ContactRevealProps) => {
  const { dir, language } = useOperatorI18n();
  const copy = revealCopy[language];
  const titleId = useId();
  const mutation = useMutation(contactRevealMutation(callId));
  const [state, setState] = useState<RevealState>({ callId, status: "idle" });
  // A late response for a previous route must never become the next call's contact details.
  const current: RevealState =
    state.callId === callId ? state : { callId, status: "idle" };

  const reveal = async (): Promise<void> => {
    setState({ callId, status: "pending" });
    try {
      const details = await mutation.mutateAsync();
      // Keep the revealed values only in this component's transient render state, not in the
      // mutation cache after the audited request has completed.
      mutation.reset();
      setState({ callId, status: "success", details });
    } catch {
      // Do not read or render the mutation error: server responses are not safe copy.
      mutation.reset();
      setState({ callId, status: "error" });
    }
  };

  const details = current.status === "success" ? current.details : null;
  const hasDetails =
    details !== null &&
    (details.full_name !== null && details.full_name !== undefined
      ? true
      : details.email !== null && details.email !== undefined
        ? true
        : details.phone_number !== null && details.phone_number !== undefined);

  return (
    <section
      dir={dir}
      lang={language}
      aria-labelledby={titleId}
      className="rounded-lg border border-slate-200 bg-white p-4"
    >
      <h3 id={titleId} className="text-lg font-semibold">
        {copy.title}
      </h3>
      {details === null ? <p className="mt-2 text-sm">{copy.description}</p> : null}
      {details !== null && !hasDetails ? (
        <p className="mt-2 text-sm">{copy.empty}</p>
      ) : null}
      {details !== null ? (
        <dl className="mt-3 grid gap-3 sm:grid-cols-3">
          {details.full_name !== null && details.full_name !== undefined ? (
            <div>
              <dt className="text-sm font-medium text-slate-700">{copy.fullName}</dt>
              <dd dir="auto" className="mt-1 break-words">
                {details.full_name}
              </dd>
            </div>
          ) : null}
          {details.email !== null && details.email !== undefined ? (
            <div>
              <dt className="text-sm font-medium text-slate-700">{copy.email}</dt>
              <dd dir="auto" className="mt-1 break-words">
                {details.email}
              </dd>
            </div>
          ) : null}
          {details.phone_number !== null && details.phone_number !== undefined ? (
            <div>
              <dt className="text-sm font-medium text-slate-700">{copy.phone}</dt>
              <dd dir="auto" className="mt-1 break-words">
                {details.phone_number}
              </dd>
            </div>
          ) : null}
        </dl>
      ) : null}
      {current.status === "error" ? (
        <p
          role="alert"
          aria-label={copy.error}
          className="mt-3 rounded-md border border-red-200 bg-red-50 p-3 text-sm text-red-900"
        >
          {copy.error}
        </p>
      ) : null}
      {current.status !== "success" ? (
        <button
          type="button"
          disabled={current.status === "pending"}
          className="mt-3 rounded-md border border-slate-300 bg-white px-3 py-2 text-sm font-medium hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-700 disabled:opacity-60"
          onClick={() => {
            void reveal();
          }}
        >
          {current.status === "pending" ? copy.pending : copy.show}
        </button>
      ) : null}
    </section>
  );
};
