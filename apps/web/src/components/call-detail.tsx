import { useQuery } from "@tanstack/react-query";
import { useId } from "react";

import { useOperatorI18n } from "@/operator/i18n";
import { callDetailQuery } from "@/operator/queries";

import { ContactReveal } from "./contact-reveal";

const detailCopy = {
  en: {
    title: "Call detail",
    backToQueue: "Back to post-call queue",
    callId: "Call ID",
    language: "Language",
    reviewState: "Review state",
    open: "Open",
    required: "Required",
    summary: "Grounded summary",
    noSummary: "No summary provided.",
    tickets: "Tickets",
    noTickets: "No tickets.",
    state: "State",
    sentiment: "Sentiment (informational only)",
    workNotes: "Work notes",
    consent: "Consent evidence",
    noConsent: "No consent evidence.",
    question: "Question",
    answer: "Answer",
    ticketId: "Ticket ID",
    turnIndex: "Turn index",
    deliveryTimeline: "Delivery timeline",
    noDelivery: "No delivery events.",
    channel: "Channel",
    deliveryState: "Delivery state",
    createdAt: "Created at",
    updatedAt: "Updated at",
    deliveredAt: "Delivered at",
    survey: "Survey",
    noSurvey: "No survey response.",
    rating: "Rating",
    comment: "Comment",
    submittedAt: "Submitted at",
    notProvided: "Not provided",
    stale: "This detail is stale. The current review context is preserved until you refresh it.",
    refresh: "Refresh call detail",
    refreshing: "Refreshing call detail…",
    refreshError: "The call detail could not be refreshed. The current detail is preserved.",
    loading: "Loading call detail…",
    loadError: "The call detail could not be loaded. Try again.",
    empty: "No call detail is available.",
  },
  ar: {
    title: "تفاصيل المكالمة",
    backToQueue: "العودة إلى قائمة المكالمات اللاحقة",
    callId: "معرّف المكالمة",
    language: "اللغة",
    reviewState: "حالة المراجعة",
    open: "مفتوحة",
    required: "مطلوبة",
    summary: "الملخص المستند إلى البيانات",
    noSummary: "لم يتم تقديم ملخص.",
    tickets: "التذاكر",
    noTickets: "لا توجد تذاكر.",
    state: "الحالة",
    sentiment: "المشاعر (للمعلومات فقط)",
    workNotes: "ملاحظات العمل",
    consent: "دليل الموافقة",
    noConsent: "لا يوجد دليل موافقة.",
    question: "السؤال",
    answer: "الإجابة",
    ticketId: "معرّف التذكرة",
    turnIndex: "ترتيب الدور",
    deliveryTimeline: "الجدول الزمني للتسليم",
    noDelivery: "لا توجد أحداث تسليم.",
    channel: "القناة",
    deliveryState: "حالة التسليم",
    createdAt: "وقت الإنشاء",
    updatedAt: "وقت التحديث",
    deliveredAt: "وقت التسليم",
    survey: "الاستبيان",
    noSurvey: "لا يوجد رد على الاستبيان.",
    rating: "التقييم",
    comment: "التعليق",
    submittedAt: "وقت الإرسال",
    notProvided: "غير متوفر",
    stale: "هذه البيانات قديمة. يبقى سياق المراجعة الحالي محفوظا حتى تحدّثه.",
    refresh: "تحديث تفاصيل المكالمة",
    refreshing: "جارٍ تحديث تفاصيل المكالمة…",
    refreshError: "تعذر تحديث تفاصيل المكالمة. تم الحفاظ على البيانات الحالية.",
    loading: "جارٍ تحميل تفاصيل المكالمة…",
    loadError: "تعذر تحميل تفاصيل المكالمة. حاول مرة أخرى.",
    empty: "لا تتوفر تفاصيل لهذه المكالمة.",
  },
} as const;

const reviewCopy = {
  en: { open: detailCopy.en.open, required: detailCopy.en.required },
  ar: { open: detailCopy.ar.open, required: detailCopy.ar.required },
} as const;

export interface CallDetailProps {
  callId: string;
}

/** Render only the approved CallDetail projection; every API value is plain React text. */
export const CallDetail = ({ callId }: CallDetailProps) => {
  const { dir, language } = useOperatorI18n();
  const copy = detailCopy[language];
  const titleId = useId();
  const {
    data,
    isPending,
    isError,
    isStale,
    isRefetching,
    isRefetchError,
    refetch,
  } = useQuery(callDetailQuery(callId));

  if (isPending) {
    return (
      <section dir={dir} lang={language} aria-labelledby={titleId}>
        <h2 id={titleId} className="text-2xl font-semibold">
          {copy.title}
        </h2>
        <p role="status" className="mt-4 rounded-md bg-white p-4">
          {copy.loading}
        </p>
      </section>
    );
  }

  if (isError && data === undefined) {
    return (
      <section dir={dir} lang={language} aria-labelledby={titleId}>
        <h2 id={titleId} className="text-2xl font-semibold">
          {copy.title}
        </h2>
        <p
          role="alert"
          aria-label={copy.loadError}
          className="mt-4 rounded-md border border-red-200 bg-red-50 p-4 text-red-900"
        >
          {copy.loadError}
        </p>
      </section>
    );
  }

  if (data === undefined) {
    return (
      <section dir={dir} lang={language} aria-labelledby={titleId}>
        <h2 id={titleId} className="text-2xl font-semibold">
          {copy.title}
        </h2>
        <p role="status" className="mt-4 rounded-md bg-white p-4">
          {copy.empty}
        </p>
      </section>
    );
  }

  const consent = data.consent_evidence;
  const survey = data.survey;

  return (
    <section
      dir={dir}
      lang={language}
      aria-labelledby={titleId}
      className="space-y-4"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <a
            href="/operator/calls"
            className="text-sm font-medium text-slate-700 underline decoration-slate-400 underline-offset-4 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-700"
          >
            {copy.backToQueue}
          </a>
          <h2 id={titleId} className="mt-1 text-2xl font-semibold">
            {copy.title}
          </h2>
        </div>
        <dl className="grid gap-3 rounded-lg border border-slate-200 bg-white p-4 text-sm sm:grid-cols-3">
          <div>
            <dt className="font-medium text-slate-700">{copy.callId}</dt>
            <dd dir="ltr" className="mt-1 break-all">
              {data.call_id}
            </dd>
          </div>
          <div>
            <dt className="font-medium text-slate-700">{copy.language}</dt>
            <dd dir="ltr" className="mt-1">
              {data.language}
            </dd>
          </div>
          <div>
            <dt className="font-medium text-slate-700">{copy.reviewState}</dt>
            <dd className="mt-1">{reviewCopy[language][data.review_state]}</dd>
          </div>
        </dl>
      </div>

      {isStale ? (
        <div className="rounded-md border border-amber-300 bg-amber-50 p-4 text-amber-950">
          <p role="status" className="text-sm">
            {copy.stale}
          </p>
          <button
            type="button"
            disabled={isRefetching}
            className="mt-3 rounded-md border border-amber-700 bg-white px-3 py-2 text-sm font-medium hover:bg-amber-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-amber-900 disabled:opacity-60"
            onClick={() => {
              void refetch();
            }}
          >
            {isRefetching ? copy.refreshing : copy.refresh}
          </button>
          {isRefetchError ? (
            <p role="alert" className="mt-3 text-sm font-medium">
              {copy.refreshError}
            </p>
          ) : null}
        </div>
      ) : null}

      <section
        aria-label={copy.summary}
        className="rounded-lg border border-slate-200 bg-white p-4"
      >
        <h3 className="text-lg font-semibold">{copy.summary}</h3>
        {data.summary === null || data.summary === undefined || data.summary === "" ? (
          <p className="mt-2 text-sm text-slate-700">{copy.noSummary}</p>
        ) : (
          <p dir="auto" className="mt-2 whitespace-pre-wrap break-words">
            {data.summary}
          </p>
        )}
      </section>

      <section
        aria-label={copy.tickets}
        className="rounded-lg border border-slate-200 bg-white p-4"
      >
        <h3 className="text-lg font-semibold">{copy.tickets}</h3>
        {data.tickets.length === 0 ? (
          <p className="mt-2 text-sm text-slate-700">{copy.noTickets}</p>
        ) : (
          <ul className="mt-3 space-y-3">
            {data.tickets.map((ticket, index) => (
              <li
                key={`${ticket.ticket_id}-${String(index)}`}
                className="rounded-md border border-slate-200 p-3"
              >
                <p dir="ltr" className="font-medium break-all">
                  {ticket.ticket_id}
                </p>
                <p dir="auto" className="mt-1 whitespace-pre-wrap break-words">
                  {ticket.subject}
                </p>
                <dl className="mt-3 grid gap-3 text-sm sm:grid-cols-2">
                  <div>
                    <dt className="font-medium text-slate-700">{copy.state}</dt>
                    <dd dir="auto" className="mt-1">
                      {ticket.state}
                    </dd>
                  </div>
                  <div>
                    <dt className="font-medium text-slate-700">{copy.sentiment}</dt>
                    <dd dir="auto" className="mt-1">
                      {ticket.sentiment ?? copy.notProvided}
                    </dd>
                  </div>
                </dl>
                {ticket.work_notes === null ||
                ticket.work_notes === undefined ||
                ticket.work_notes === "" ? null : (
                  <div className="mt-3">
                    <h4 className="text-sm font-medium text-slate-700">
                      {copy.workNotes}
                    </h4>
                    <p
                      dir="auto"
                      className="mt-1 whitespace-pre-wrap break-words text-sm"
                    >
                      {ticket.work_notes}
                    </p>
                  </div>
                )}
              </li>
            ))}
          </ul>
        )}
      </section>

      <section
        aria-label={copy.consent}
        className="rounded-lg border border-slate-200 bg-white p-4"
      >
        <h3 className="text-lg font-semibold">{copy.consent}</h3>
        {consent === null || consent === undefined ? (
          <p className="mt-2 text-sm text-slate-700">{copy.noConsent}</p>
        ) : (
          <div className="mt-3 space-y-3 text-sm">
            <div>
              <h4 className="font-medium text-slate-700">{copy.question}</h4>
              <p dir="auto" className="mt-1 whitespace-pre-wrap break-words">
                {consent.question}
              </p>
            </div>
            <div>
              <h4 className="font-medium text-slate-700">{copy.answer}</h4>
              <p dir="auto" className="mt-1 whitespace-pre-wrap break-words">
                {consent.answer}
              </p>
            </div>
            <dl className="grid gap-3 sm:grid-cols-2">
              <div>
                <dt className="font-medium text-slate-700">{copy.ticketId}</dt>
                <dd dir="ltr" className="mt-1 break-all">
                  {consent.ticket_id}
                </dd>
              </div>
              <div>
                <dt className="font-medium text-slate-700">{copy.turnIndex}</dt>
                <dd className="mt-1">{consent.turn_index}</dd>
              </div>
            </dl>
          </div>
        )}
      </section>

      <section
        aria-label={copy.deliveryTimeline}
        className="rounded-lg border border-slate-200 bg-white p-4"
      >
        <h3 className="text-lg font-semibold">{copy.deliveryTimeline}</h3>
        {data.delivery.length === 0 ? (
          <p className="mt-2 text-sm text-slate-700">{copy.noDelivery}</p>
        ) : (
          <ol className="mt-3 space-y-3">
            {data.delivery.map((event, index) => (
              <li
                key={`${event.channel}-${event.created_at}-${String(index)}`}
                className="rounded-md border border-slate-200 p-3"
              >
                <dl className="grid gap-3 text-sm sm:grid-cols-2">
                  <div>
                    <dt className="font-medium text-slate-700">{copy.channel}</dt>
                    <dd dir="auto" className="mt-1">
                      {event.channel}
                    </dd>
                  </div>
                  <div>
                    <dt className="font-medium text-slate-700">{copy.deliveryState}</dt>
                    <dd dir="auto" className="mt-1">
                      {event.state}
                    </dd>
                  </div>
                  <div>
                    <dt className="font-medium text-slate-700">{copy.createdAt}</dt>
                    <dd className="mt-1">
                      <time dir="ltr" dateTime={event.created_at}>
                        {event.created_at}
                      </time>
                    </dd>
                  </div>
                  <div>
                    <dt className="font-medium text-slate-700">{copy.updatedAt}</dt>
                    <dd className="mt-1">
                      <time dir="ltr" dateTime={event.updated_at}>
                        {event.updated_at}
                      </time>
                    </dd>
                  </div>
                  <div>
                    <dt className="font-medium text-slate-700">{copy.deliveredAt}</dt>
                    <dd className="mt-1">
                      {event.delivered_at === null ||
                      event.delivered_at === undefined ? (
                        copy.notProvided
                      ) : (
                        <time dir="ltr" dateTime={event.delivered_at}>
                          {event.delivered_at}
                        </time>
                      )}
                    </dd>
                  </div>
                </dl>
              </li>
            ))}
          </ol>
        )}
      </section>

      <section
        aria-label={copy.survey}
        className="rounded-lg border border-slate-200 bg-white p-4"
      >
        <h3 className="text-lg font-semibold">{copy.survey}</h3>
        {survey === null || survey === undefined ? (
          <p className="mt-2 text-sm text-slate-700">{copy.noSurvey}</p>
        ) : (
          <div className="mt-3 space-y-3 text-sm">
            <dl className="grid gap-3 sm:grid-cols-2">
              <div>
                <dt className="font-medium text-slate-700">{copy.rating}</dt>
                <dd className="mt-1">{survey.rating}</dd>
              </div>
              <div>
                <dt className="font-medium text-slate-700">{copy.submittedAt}</dt>
                <dd className="mt-1">
                  <time dir="ltr" dateTime={survey.submitted_at}>
                    {survey.submitted_at}
                  </time>
                </dd>
              </div>
            </dl>
            <div>
              <h4 className="font-medium text-slate-700">{copy.comment}</h4>
              <p dir="auto" className="mt-1 whitespace-pre-wrap break-words">
                {survey.comment ?? copy.notProvided}
              </p>
            </div>
          </div>
        )}
      </section>

      <ContactReveal callId={callId} />
    </section>
  );
};
