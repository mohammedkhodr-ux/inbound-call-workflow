import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import type { ReactNode } from "react";

import { useOperatorI18n } from "@/operator/i18n";
import { CALL_QUEUE_DEFAULT_LIMIT, callQueueQuery } from "@/operator/queries";
import type { CallQueueFilter } from "@/operator/queries";

const queueCopy = {
  en: {
    title: "Post-call queue",
    reviewState: "Review state",
    all: "All",
    open: "Open",
    reviewRequired: "Review required",
    callLanguage: "Call language",
    allLanguages: "All languages",
    disposition: "Disposition",
    dispositionPlaceholder: "Filter by disposition",
    loading: "Loading calls…",
    empty: "No calls match these filters.",
    loadError: "The call queue could not be loaded. Try again.",
    createdAt: "Created at",
    callId: "Call ID",
    language: "Language",
    tickets: "Tickets",
    ticketUnavailable: "Unavailable",
    delivery: "Delivery",
    review: "Review",
    required: "Required",
    notProvided: "Not provided",
  },
  ar: {
    title: "قائمة المكالمات اللاحقة",
    reviewState: "حالة المراجعة",
    all: "الكل",
    open: "مفتوحة",
    reviewRequired: "تتطلب مراجعة",
    callLanguage: "لغة المكالمة",
    allLanguages: "كل اللغات",
    disposition: "التصرف",
    dispositionPlaceholder: "تصفية حسب التصرف",
    loading: "جارٍ تحميل المكالمات…",
    empty: "لا توجد مكالمات تطابق عوامل التصفية.",
    loadError: "تعذر تحميل قائمة المكالمات. حاول مرة أخرى.",
    createdAt: "وقت الإنشاء",
    callId: "معرّف المكالمة",
    language: "اللغة",
    tickets: "التذاكر",
    ticketUnavailable: "غير متاح",
    delivery: "سلامة التسليم",
    review: "المراجعة",
    required: "مطلوبة",
    notProvided: "غير متوفر",
  },
} as const;

const deliveryCopy = {
  en: { sent: "Sent", pending: "Pending", failed: "Failed" },
  ar: { sent: "تم الإرسال", pending: "قيد الانتظار", failed: "فشل" },
} as const;

const reviewCopy = {
  en: { open: "Open", required: "Required" },
  ar: { open: "مفتوحة", required: "مطلوبة" },
} as const;

const controlClass =
  "rounded-md border border-slate-300 bg-white px-3 py-2 text-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-700";

export const CallQueue = () => {
  const { dir, language, texts } = useOperatorI18n();
  const copy = queueCopy[language];
  const [filter, setFilter] = useState<CallQueueFilter>({
    review: "all",
    limit: CALL_QUEUE_DEFAULT_LIMIT,
  });
  const { data, isError, isPending } = useQuery(callQueueQuery(filter));
  const items = data ?? [];

  let content: ReactNode;
  if (isPending) {
    content = (
      <p role="status" className="rounded-md bg-white p-4">
        {copy.loading}
      </p>
    );
  } else if (isError) {
    content = (
      <p
        role="alert"
        aria-label={copy.loadError}
        className="rounded-md border border-red-200 bg-red-50 p-4 text-red-900"
      >
        {copy.loadError}
      </p>
    );
  } else if (items.length === 0) {
    content = (
      <p role="status" className="rounded-md bg-white p-4">
        {copy.empty}
      </p>
    );
  } else {
    content = (
      <div className="overflow-x-auto rounded-lg border border-slate-200 bg-white">
        <table className="min-w-full border-collapse text-start text-sm">
          <thead className="bg-slate-100 text-slate-800">
            <tr>
              <th scope="col" className="px-4 py-3 text-start">
                {copy.createdAt}
              </th>
              <th scope="col" className="px-4 py-3 text-start">
                {copy.callId}
              </th>
              <th scope="col" className="px-4 py-3 text-start">
                {copy.language}
              </th>
              <th scope="col" className="px-4 py-3 text-start">
                {copy.disposition}
              </th>
              <th scope="col" className="px-4 py-3 text-start">
                {copy.tickets}
              </th>
              <th scope="col" className="px-4 py-3 text-start">
                {copy.delivery}
              </th>
              <th scope="col" className="px-4 py-3 text-start">
                {copy.review}
              </th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-200">
            {items.map((call) => (
              <tr key={call.call_id}>
                <td className="px-4 py-3 whitespace-nowrap">
                  <time dateTime={call.created_at} dir="ltr">
                    {call.created_at}
                  </time>
                </td>
                <td className="px-4 py-3">
                  <a
                    href={`/operator/calls/${encodeURIComponent(call.call_id)}`}
                    className="font-medium text-slate-900 underline decoration-slate-400 underline-offset-4 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-700"
                  >
                    <span dir="ltr">{call.call_id}</span>
                  </a>
                </td>
                <td className="px-4 py-3" dir="ltr">
                  {call.language}
                </td>
                <td className="px-4 py-3">
                  {call.disposition ?? copy.notProvided}
                </td>
                <td className="px-4 py-3">
                  {call.ticket_count === null || call.ticket_count === undefined
                    ? copy.ticketUnavailable
                    : call.ticket_count}
                </td>
                <td className="px-4 py-3">
                  {deliveryCopy[language][call.delivery_health]}
                </td>
                <td className="px-4 py-3">
                  {reviewCopy[language][call.review_state]}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    );
  }

  return (
    <section dir={dir} lang={language} aria-labelledby="call-queue-title">
      <h2 id="call-queue-title" className="text-2xl font-semibold">
        {copy.title}
      </h2>
      <div className="my-4 flex flex-wrap items-end gap-4 rounded-lg border border-slate-200 bg-white p-4">
        <label className="flex flex-col gap-1.5 text-sm font-medium">
          <span>{copy.reviewState}</span>
          <select
            aria-label={copy.reviewState}
            className={controlClass}
            value={filter.review ?? "all"}
            onChange={(event) => {
              const next = event.target.value;
              if (next === "all" || next === "open" || next === "required") {
                setFilter((current) => ({ ...current, review: next }));
              }
            }}
          >
            <option value="all">{copy.all}</option>
            <option value="open">{copy.open}</option>
            <option value="required">{copy.reviewRequired}</option>
          </select>
        </label>
        <label className="flex flex-col gap-1.5 text-sm font-medium">
          <span>{copy.callLanguage}</span>
          <select
            aria-label={copy.callLanguage}
            className={controlClass}
            value={filter.language ?? ""}
            onChange={(event) => {
              const next = event.target.value;
              if (next === "" || next === "en" || next === "ar") {
                setFilter((current) => ({
                  ...current,
                  language: next === "" ? undefined : next,
                }));
              }
            }}
          >
            <option value="">{copy.allLanguages}</option>
            <option value="en">{texts.english}</option>
            <option value="ar">{texts.arabic}</option>
          </select>
        </label>
        <label className="flex flex-col gap-1.5 text-sm font-medium">
          <span>{copy.disposition}</span>
          <input
            type="text"
            aria-label={copy.disposition}
            className={controlClass}
            maxLength={64}
            placeholder={copy.dispositionPlaceholder}
            value={filter.disposition ?? ""}
            onChange={(event) => {
              const next = event.target.value;
              setFilter((current) => ({
                ...current,
                disposition: next === "" ? undefined : next,
              }));
            }}
          />
        </label>
      </div>
      {content}
    </section>
  );
};
