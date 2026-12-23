import { useQuery } from "@tanstack/react-query";
import { useId, useRef, useState } from "react";
import type { FormEvent } from "react";

import { addWorkNote, escalateTicket } from "@/operator/actions";
import { useOperatorI18n } from "@/operator/i18n";
import { callDetailQuery } from "@/operator/queries";

const actionCopy = {
  en: {
    title: "Ticket actions",
    workNote: "Add work note",
    escalation: "Escalate ticket",
    note: "Work note",
    workNoteReason: "Work note reason",
    escalationReason: "Escalation reason",
    addNote: "Add work note",
    escalate: "Escalate ticket",
    addingNote: "Adding work note…",
    escalating: "Escalating ticket…",
    noteValidation: "Enter a work note between 1 and 4000 characters.",
    reasonValidation: "Enter a reason between 1 and 500 characters.",
    failed: "The action could not be completed. Retry the same action or start a new one.",
    review: "The action needs review. Retry the same action or start a new one.",
    noteCompleted: "Work note completed.",
    escalationCompleted: "Escalation completed.",
    retry: "Retry same action",
    newAction: "Start a new action",
  },
  ar: {
    title: "إجراءات التذكرة",
    workNote: "إضافة ملاحظة عمل",
    escalation: "تصعيد التذكرة",
    note: "ملاحظة العمل",
    workNoteReason: "سبب ملاحظة العمل",
    escalationReason: "سبب التصعيد",
    addNote: "إضافة ملاحظة العمل",
    escalate: "تصعيد التذكرة",
    addingNote: "جارٍ إضافة ملاحظة العمل…",
    escalating: "جارٍ تصعيد التذكرة…",
    noteValidation: "أدخل ملاحظة عمل طولها من 1 إلى 4000 حرف.",
    reasonValidation: "أدخل سببًا طوله من 1 إلى 500 حرف.",
    failed: "تعذر إكمال الإجراء. أعد محاولة الإجراء نفسه أو ابدأ إجراءً جديدًا.",
    review: "يتطلب الإجراء مراجعة. أعد محاولة الإجراء نفسه أو ابدأ إجراءً جديدًا.",
    noteCompleted: "اكتملت ملاحظة العمل.",
    escalationCompleted: "اكتمل التصعيد.",
    retry: "إعادة محاولة الإجراء نفسه",
    newAction: "بدء إجراء جديد",
  },
} as const;

type ActionKind = "work_note" | "escalation";
type ActionStatus = "idle" | "pending" | "failed" | "review" | "completed";

interface ActionFormState {
  key: string | null;
  note: string;
  reason: string;
  status: ActionStatus;
  noteInvalid: boolean;
  reasonInvalid: boolean;
}

const initialFormState = (): ActionFormState => ({
  key: null,
  note: "",
  reason: "",
  status: "idle",
  noteInvalid: false,
  reasonInvalid: false,
});

const validLength = (value: string, maximum: number): boolean =>
  value.length >= 1 && value.length <= maximum;

const controlClass =
  "mt-1 w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-700 disabled:opacity-60";
const buttonClass =
  "rounded-md border border-slate-300 bg-white px-3 py-2 text-sm font-medium hover:bg-slate-100 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-slate-700 disabled:opacity-60";

interface ActionFormViewProps {
  kind: ActionKind;
  state: ActionFormState;
  disabled: boolean;
  onNoteChange: (value: string) => void;
  onReasonChange: (value: string) => void;
  onSubmit: () => Promise<void>;
  onNewAction: () => void;
}

const ActionFormView = ({
  kind,
  state,
  disabled,
  onNoteChange,
  onReasonChange,
  onSubmit,
  onNewAction,
}: ActionFormViewProps) => {
  const { language } = useOperatorI18n();
  const copy = actionCopy[language];
  const id = useId();
  const noteId = `${id}-note`;
  const reasonId = `${id}-reason`;
  const noteErrorId = `${id}-note-error`;
  const reasonErrorId = `${id}-reason-error`;
  const isNote = kind === "work_note";
  const title = isNote ? copy.workNote : copy.escalation;
  const pendingText = isNote ? copy.addingNote : copy.escalating;
  const submitText = isNote ? copy.addNote : copy.escalate;
  const completedText = isNote ? copy.noteCompleted : copy.escalationCompleted;
  const statusMessage =
    state.status === "failed" ? copy.failed : state.status === "review" ? copy.review : null;

  const submit = (event: FormEvent<HTMLFormElement>): void => {
    event.preventDefault();
    void onSubmit();
  };

  return (
    <form
      aria-label={title}
      className="mt-3 rounded-md border border-slate-200 p-3"
      noValidate
      onSubmit={submit}
    >
      <h3 className="font-medium">{title}</h3>
      {isNote ? (
        <div className="mt-3">
          <label htmlFor={noteId} className="text-sm font-medium">
            {copy.note}
          </label>
          <textarea
            id={noteId}
            required
            minLength={1}
            maxLength={4000}
            rows={3}
            disabled={disabled}
            aria-invalid={state.noteInvalid}
            aria-describedby={state.noteInvalid ? noteErrorId : undefined}
            className={controlClass}
            value={state.note}
            onChange={(event) => onNoteChange(event.target.value)}
          />
          {state.noteInvalid ? (
            <p id={noteErrorId} role="alert" className="mt-1 text-sm text-red-900">
              {copy.noteValidation}
            </p>
          ) : null}
        </div>
      ) : null}
      <div className="mt-3">
        <label htmlFor={reasonId} className="text-sm font-medium">
          {isNote ? copy.workNoteReason : copy.escalationReason}
        </label>
        <textarea
          id={reasonId}
          required
          minLength={1}
          maxLength={500}
          rows={2}
          disabled={disabled}
          aria-invalid={state.reasonInvalid}
          aria-describedby={state.reasonInvalid ? reasonErrorId : undefined}
          className={controlClass}
          value={state.reason}
          onChange={(event) => onReasonChange(event.target.value)}
        />
        {state.reasonInvalid ? (
          <p id={reasonErrorId} role="alert" className="mt-1 text-sm text-red-900">
            {copy.reasonValidation}
          </p>
        ) : null}
      </div>

      {state.status === "pending" ? (
        <p role="status" className="mt-3 text-sm">
          {pendingText}
        </p>
      ) : null}
      {statusMessage === null ? null : (
        <p
          role="alert"
          aria-label={statusMessage}
          className="mt-3 rounded-md border border-amber-300 bg-amber-50 p-3 text-sm text-amber-950"
        >
          {statusMessage}
        </p>
      )}
      {state.status === "completed" ? (
        <p role="status" className="mt-3 text-sm font-medium text-green-900">
          {completedText}
        </p>
      ) : null}

      <div className="mt-3 flex flex-wrap gap-2">
        <button type="submit" disabled={disabled} className={buttonClass}>
          {state.status === "pending"
            ? pendingText
            : state.status === "failed" || state.status === "review"
              ? copy.retry
              : submitText}
        </button>
        {state.status === "failed" || state.status === "review" ? (
          <button type="button" disabled={disabled} className={buttonClass} onClick={onNewAction}>
            {copy.newAction}
          </button>
        ) : null}
      </div>
    </form>
  );
};

interface TicketActionFormsProps {
  callId: string;
  ticketId: string;
}

const TicketActionForms = ({ callId, ticketId }: TicketActionFormsProps) => {
  const [workNote, setWorkNote] = useState<ActionFormState>(initialFormState);
  const [escalation, setEscalation] = useState<ActionFormState>(initialFormState);
  // The ref closes the small interval before React renders the pending state. It prevents double
  // clicks and simultaneous note/escalation submissions from ever creating two provider writes.
  const pendingRef = useRef<ActionKind | null>(null);
  const pending = workNote.status === "pending" || escalation.status === "pending";

  const updateForm = (
    kind: ActionKind,
    update: (current: ActionFormState) => ActionFormState,
  ): void => {
    if (kind === "work_note") {
      setWorkNote(update);
    } else {
      setEscalation(update);
    }
  };

  const changeField = (kind: ActionKind, field: "note" | "reason", value: string): void => {
    updateForm(kind, (current) => ({
      ...current,
      [field]: value,
      noteInvalid: field === "note" ? false : current.noteInvalid,
      reasonInvalid: field === "reason" ? false : current.reasonInvalid,
      status: current.status === "completed" ? "idle" : current.status,
    }));
  };

  const submit = async (kind: ActionKind): Promise<void> => {
    if (pendingRef.current !== null) {
      return;
    }
    const current = kind === "work_note" ? workNote : escalation;
    const note = current.note.trim();
    const reason = current.reason.trim();
    const noteInvalid = kind === "work_note" && !validLength(note, 4000);
    const reasonInvalid = !validLength(reason, 500);
    if (noteInvalid || reasonInvalid) {
      updateForm(kind, (state) => ({ ...state, noteInvalid, reasonInvalid }));
      return;
    }

    // A key is created only for a valid intended action. Every uncertain/failed/review retry
    // reuses it; only confirmed completion or the explicit new-action button clears it.
    const idempotencyKey = current.key ?? crypto.randomUUID();
    pendingRef.current = kind;
    updateForm(kind, (state) => ({
      ...state,
      key: idempotencyKey,
      note: kind === "work_note" ? note : state.note,
      reason,
      status: "pending",
      noteInvalid: false,
      reasonInvalid: false,
    }));

    try {
      const result =
        kind === "work_note"
          ? await addWorkNote({
              callId,
              ticketId,
              note,
              reason,
              idempotencyKey,
            })
          : await escalateTicket({ callId, ticketId, reason, idempotencyKey });
      updateForm(kind, (state) =>
        result.status === "completed"
          ? { ...initialFormState(), status: "completed" }
          : { ...state, key: idempotencyKey, status: result.status },
      );
    } catch {
      // The error is deliberately value-free. Keeping the key makes retry a reconciliation.
      updateForm(kind, (state) => ({
        ...state,
        key: idempotencyKey,
        status: "failed",
      }));
    } finally {
      pendingRef.current = null;
    }
  };

  return (
    <div className="mt-3 grid gap-3 lg:grid-cols-2">
      <ActionFormView
        kind="work_note"
        state={workNote}
        disabled={pending}
        onNoteChange={(value) => changeField("work_note", "note", value)}
        onReasonChange={(value) => changeField("work_note", "reason", value)}
        onSubmit={() => submit("work_note")}
        onNewAction={() => updateForm("work_note", initialFormState)}
      />
      <ActionFormView
        kind="escalation"
        state={escalation}
        disabled={pending}
        onNoteChange={() => {
          /* Escalation has no note field. */
        }}
        onReasonChange={(value) => changeField("escalation", "reason", value)}
        onSubmit={() => submit("escalation")}
        onNewAction={() => updateForm("escalation", initialFormState)}
      />
    </div>
  );
};

export interface TicketActionsProps {
  callId: string;
}

/** Render one safe-text work-note and escalation pair per projected ticket. */
export const TicketActions = ({ callId }: TicketActionsProps) => {
  const { dir, language } = useOperatorI18n();
  const copy = actionCopy[language];
  const titleId = useId();
  const { data } = useQuery(callDetailQuery(callId));

  if (data === undefined || data.tickets.length === 0) {
    return null;
  }

  return (
    <section
      dir={dir}
      lang={language}
      aria-labelledby={titleId}
      className="mt-4 rounded-lg border border-slate-200 bg-white p-4"
    >
      <h2 id={titleId} className="text-xl font-semibold">
        {copy.title}
      </h2>
      <ul className="mt-3 space-y-4">
        {data.tickets.map((ticket, index) => (
          <li
            key={`${callId}-${ticket.ticket_id}-${String(index)}`}
            className="rounded-md border border-slate-200 p-3"
          >
            <p dir="ltr" className="font-medium break-all">
              {ticket.ticket_id}
            </p>
            <p dir="auto" className="mt-1 whitespace-pre-wrap break-words">
              {ticket.subject}
            </p>
            <TicketActionForms callId={callId} ticketId={ticket.ticket_id} />
          </li>
        ))}
      </ul>
    </section>
  );
};
