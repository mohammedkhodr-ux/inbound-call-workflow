/**
 * Operator console accessibility verification (plan task 10).
 *
 * Meaningful checks against the real Task 6–9 components, not presence-only assertions:
 *
 * - Keyboard: every rendered interactive control is a natively focusable element with
 *   tabIndex 0, an accessible name through the standard labelling mechanisms, and a visible
 *   focus indicator (the focus-visible outline utilities); focusing each control actually
 *   moves document.activeElement. Key controls are additionally located through testing
 *   library's own accessible-name computation, by role and name, in English and Arabic.
 * - Arabic: switching the language selector sets dir="rtl" and lang="ar" on the document and
 *   on every operator region while every control keeps an accessible name.
 * - Contrast: for every foreground/background pair the rendered components actually use,
 *   the WCAG contrast ratio — computed from the installed Tailwind v4 palette
 *   (node_modules/tailwindcss/theme.css oklch/hex values, converted to linear sRGB here) —
 *   is at least 4.5:1.
 */
import { afterEach, beforeEach, describe, expect, spyOn, test } from "bun:test";

import { existsSync, readFileSync } from "node:fs";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

import type {
  CallDetail as CallDetailData,
  CallQueueItem,
} from "@/api/generated/types.gen";
import { CallDetail } from "@/components/call-detail";
import { CallQueue } from "@/components/call-queue";
import { OperatorShell } from "@/components/operator-shell";
import { TicketActions } from "@/components/ticket-actions";
import { OPERATOR_DISPLAY_IDENTITY_STORAGE_KEY } from "@/operator/api";
import { OperatorI18nProvider } from "@/operator/i18n";
import { callDetailQuery } from "@/operator/queries";

const fetchStub = (
  implementation: (
    input: string | URL | Request,
    init?: RequestInit
  ) => Promise<Response>
): typeof fetch => Object.assign(implementation, { preconnect: () => {} });

const jsonResponse = (body: unknown, status = 200): Response =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const callId = "5eed0000-0000-4000-8000-000000000001";
const ticketId = "INC-DEMO-0001";
const actionKey = "11111111-1111-4111-8111-111111111111";

const queueItems: CallQueueItem[] = [
  {
    call_id: callId,
    created_at: "2026-12-23T10:42:00Z",
    language: "en",
    disposition: "closed",
    ticket_count: 1,
    delivery_health: "sent",
    review_state: "open",
  },
  {
    call_id: "5eed0000-0000-4000-8000-000000000002",
    created_at: "2026-12-23T10:37:00Z",
    language: "ar",
    disposition: "closed",
    ticket_count: 1,
    delivery_health: "failed",
    review_state: "required",
  },
];

const detail: CallDetailData = {
  call_id: callId,
  language: "en",
  summary: "caller: Synthetic grounded quote",
  tickets: [
    {
      ticket_id: ticketId,
      subject: "Synthetic password reset",
      state: "open",
      sentiment: "negative",
      work_notes: "Synthetic baseline work note one",
    },
  ],
  consent_evidence: {
    ticket_id: ticketId,
    question: "Synthetic consent question",
    answer: "Yes",
    turn_index: 0,
  },
  delivery: [
    {
      channel: "email",
      state: "sent",
      created_at: "2026-12-23T10:42:00Z",
      updated_at: "2026-12-23T10:43:00Z",
      delivered_at: "2026-12-23T10:43:00Z",
    },
  ],
  survey: {
    call_id: callId,
    rating: 5,
    comment: "Synthetic survey comment",
    submitted_at: "2026-12-23T10:44:00Z",
  },
  review_state: "open",
};

const renderWithProviders = (children: React.ReactNode, primeDetail = false) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  if (primeDetail) {
    client.setQueryData(callDetailQuery(callId).queryKey, detail);
  }
  return render(
    <QueryClientProvider client={client}>
      <OperatorI18nProvider>
        <OperatorShell>{children}</OperatorShell>
      </OperatorI18nProvider>
    </QueryClientProvider>
  );
};

// --- WCAG contrast from the installed Tailwind v4 palette ---------------------

type LinearRgb = [number, number, number];

const clamp01 = (value: number): number => Math.min(1, Math.max(0, value));

/** OKLCH → linear sRGB, via OKLab (Björn Ottosson's public-domain matrices). */
const oklchToLinearRgb = (
  lightness: number,
  chroma: number,
  hueDegrees: number
): LinearRgb => {
  const hue = (hueDegrees * Math.PI) / 180;
  const a = chroma * Math.cos(hue);
  const b = chroma * Math.sin(hue);
  const lRoot = lightness + 0.3963377774 * a + 0.2158037573 * b;
  const mRoot = lightness - 0.1055613458 * a - 0.0638541728 * b;
  const sRoot = lightness - 0.0894841775 * a - 1.291485548 * b;
  const l = lRoot ** 3;
  const m = mRoot ** 3;
  const s = sRoot ** 3;
  return [
    clamp01(4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s),
    clamp01(-1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s),
    clamp01(-0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s),
  ];
};

const hexToLinearRgb = (hex: string): LinearRgb => {
  const expanded =
    hex.length === 3
      ? hex
          .split("")
          .map((channel) => `${channel}${channel}`)
          .join("")
      : hex;
  const channels = [0, 2, 4].map((offset) =>
    parseInt(expanded.slice(offset, offset + 2), 16)
  );
  return channels.map((channel) => {
    const c = channel / 255;
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  }) as LinearRgb;
};

const parseColor = (value: string): LinearRgb => {
  const oklch =
    /oklch\(\s*([\d.]+)%\s+([\d.]+)\s+([\d.]+)(?:\s*\/\s*[\d.]+%?)?\s*\)/.exec(
      value
    );
  if (oklch !== null) {
    const [, lightness, chroma, hue] = oklch;
    if (lightness === undefined || chroma === undefined || hue === undefined) {
      throw new Error(`Unparseable oklch value: ${value}`);
    }
    return oklchToLinearRgb(Number(lightness) / 100, Number(chroma), Number(hue));
  }
  const hex = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(value);
  if (hex?.[1] !== undefined) {
    return hexToLinearRgb(hex[1]);
  }
  throw new Error(`Unsupported palette value: ${value}`);
};

const relativeLuminance = ([r, g, b]: LinearRgb): number =>
  0.2126 * r + 0.7152 * g + 0.0722 * b;

const contrastRatio = (first: LinearRgb, second: LinearRgb): number => {
  const a = relativeLuminance(first);
  const b = relativeLuminance(second);
  const lighter = Math.max(a, b);
  const darker = Math.min(a, b);
  return (lighter + 0.05) / (darker + 0.05);
};

const loadPalette = (): Map<string, string> => {
  // The hoisted workspace linker places tailwindcss at the root node_modules; an app-local
  // install would sit two levels up from this file instead.
  const candidates = [
    `${import.meta.dir}/../../node_modules/tailwindcss/theme.css`,
    `${import.meta.dir}/../../../../node_modules/tailwindcss/theme.css`,
  ];
  const path = candidates.find((candidate) => existsSync(candidate));
  if (path === undefined) {
    throw new Error("tailwindcss/theme.css not found");
  }
  const css = readFileSync(path, "utf-8");
  const palette = new Map<string, string>();
  for (const match of css.matchAll(/--color-([a-z]+(?:-\d+)?):\s*([^;]+);/g)) {
    const [, name, value] = match;
    if (name !== undefined && value !== undefined) {
      palette.set(name, value.trim());
    }
  }
  return palette;
};

interface ContrastPair {
  foreground: string;
  background: string;
}

const TEXT_COLOR = /^text-([a-z]+-\d+|white|black)$/;
const BG_COLOR = /^bg-([a-z]+-\d+|white|black)$/;
const HOVER_BG_COLOR = /^hover:bg-([a-z]+-\d+|white|black)$/;

const classList = (element: Element): string[] => {
  const className = element.getAttribute("class") ?? "";
  return className.split(/\s+/).filter(Boolean);
};

/** The nearest ancestor-or-self color class, mirroring CSS inheritance. */
const nearestColor = (
  element: Element,
  pattern: RegExp
): string | null => {
  let current: Element | null = element;
  while (current !== null) {
    for (const cls of classList(current)) {
      const match = pattern.exec(cls);
      if (match?.[1] !== undefined) {
        return match[1];
      }
    }
    current = current.parentElement;
  }
  return null;
};

/**
 * Collect every foreground/background pair the rendered tree actually uses: each element
 * with direct text contributes its inherited text color on its inherited background, and
 * each hover:bg-* utility contributes that hover pair for the element's text color.
 */
const collectContrastPairs = (
  root: HTMLElement,
  into: Map<string, ContrastPair>
): void => {
  const elements = [root, ...Array.from(root.querySelectorAll("*"))];
  for (const element of elements) {
    const hasDirectText = Array.from(element.childNodes).some(
      (node) =>
        node.nodeType === Node.TEXT_NODE &&
        (node.textContent ?? "").trim().length > 0
    );
    if (hasDirectText) {
      const foreground = nearestColor(element, TEXT_COLOR);
      const background = nearestColor(element, BG_COLOR);
      if (foreground !== null && background !== null) {
        into.set(`${foreground}|${background}`, { foreground, background });
      }
    }
    const foreground = nearestColor(element, TEXT_COLOR);
    if (foreground === null) {
      continue;
    }
    for (const cls of classList(element)) {
      const hover = HOVER_BG_COLOR.exec(cls);
      if (hover?.[1] !== undefined) {
        into.set(`${foreground}|${hover[1]}`, {
          foreground,
          background: hover[1],
        });
      }
    }
  }
};

const assertContrast = (
  pairs: Map<string, ContrastPair>,
  required: string[]
): void => {
  const palette = loadPalette();
  const failures: string[] = [];
  for (const pair of pairs.values()) {
    const foreground = palette.get(pair.foreground);
    const background = palette.get(pair.background);
    if (foreground === undefined || background === undefined) {
      failures.push(
        `missing palette entry for ${pair.foreground} or ${pair.background}`
      );
      continue;
    }
    const ratio = contrastRatio(parseColor(foreground), parseColor(background));
    if (ratio < 4.5) {
      failures.push(
        `${pair.foreground} on ${pair.background} is ${ratio.toFixed(2)}:1, below 4.5:1`
      );
    }
  }
  expect(failures).toEqual([]);
  for (const key of required) {
    expect(pairs.has(key), `expected the UI to render the pair ${key}`).toBe(true);
  }
};

// --- Keyboard and labelling sweep ----------------------------------------------

const INTERACTIVE = "button, select, input, textarea, a[href]";

const accessibleNameMechanism = (element: Element): string => {
  const ariaLabel = element.getAttribute("aria-label");
  if (ariaLabel !== null && ariaLabel.trim() !== "") {
    return ariaLabel.trim();
  }
  const labelledBy = element.getAttribute("aria-labelledby");
  if (labelledBy !== null) {
    const text = labelledBy
      .split(/\s+/)
      .map((id) => document.getElementById(id)?.textContent ?? "")
      .join(" ")
      .trim();
    if (text !== "") {
      return text;
    }
  }
  const labels = (element as HTMLInputElement).labels;
  if (labels != null && labels.length > 0) {
    const text = Array.from(labels)
      .map((label) => label.textContent ?? "")
      .join(" ")
      .trim();
    if (text !== "") {
      return text;
    }
  }
  return (element.textContent ?? "").trim();
};

const expectKeyboardOperableControls = (
  root: HTMLElement,
  minimum: number
): number => {
  const controls = Array.from(root.querySelectorAll<HTMLElement>(INTERACTIVE));
  expect(controls.length).toBeGreaterThanOrEqual(minimum);
  for (const control of controls) {
    const tag = control.tagName;
    expect(["BUTTON", "SELECT", "INPUT", "TEXTAREA", "A"]).toContain(tag);
    // Natively keyboard focusable, in document order, with a visible focus indicator.
    expect(control.tabIndex, `${tag} must be keyboard focusable`).toBe(0);
    expect(
      classList(control).some((cls) => cls.startsWith("focus-visible:outline")),
      `${tag} must render a visible focus indicator`
    ).toBe(true);
    expect(
      accessibleNameMechanism(control),
      `${tag} must have an accessible name`
    ).not.toBe("");
    control.focus();
    expect(document.activeElement).toBe(control);
  }
  return controls.length;
};

// --- Tests ---------------------------------------------------------------------

describe("operator console accessibility", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    window.sessionStorage.setItem(
      OPERATOR_DISPLAY_IDENTITY_STORAGE_KEY,
      "synthetic-operator"
    );
    document.documentElement.lang = "en";
    document.documentElement.dir = "ltr";
    document.cookie = "dda_operator_csrf=synthetic-csrf; Path=/";
  });

  afterEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    document.documentElement.lang = "en";
    document.documentElement.dir = "ltr";
    document.cookie = "dda_operator_csrf=; Max-Age=0; Path=/";
  });

  test("every control is keyboard operable, labelled, and visibly focused", async () => {
    spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => jsonResponse(queueItems))
    );
    const view = renderWithProviders(
      <>
        <CallQueue />
        <CallDetail callId={callId} />
        <TicketActions callId={callId} />
      </>,
      true
    );
    // Let the queue query resolve so its filter controls and links are rendered.
    expect(await screen.findByText("Post-call queue")).toBeTruthy();
    expect(await screen.findByRole("link", { name: callId })).toBeTruthy();

    expectKeyboardOperableControls(view.container, 12);

    // Authoritative accessible-name checks through testing library's own computation.
    expect(screen.getByRole("button", { name: "Sign out" })).toBeTruthy();
    expect(screen.getByLabelText("Language")).toBeTruthy();
    expect(screen.getByLabelText("Review state")).toBeTruthy();
    expect(screen.getByLabelText("Call language")).toBeTruthy();
    expect(screen.getByLabelText("Disposition")).toBeTruthy();
    expect(screen.getByRole("link", { name: callId })).toBeTruthy();
    expect(screen.getByRole("link", { name: "Back to post-call queue" })).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "Show contact details" })
    ).toBeTruthy();
    expect(screen.getByLabelText("Work note")).toBeTruthy();
    expect(screen.getByLabelText("Work note reason")).toBeTruthy();
    expect(screen.getByLabelText("Escalation reason")).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "Add work note" })
    ).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "Escalate ticket" })
    ).toBeTruthy();
  });

  test("Arabic switches the document and every region to RTL with labelled controls", async () => {
    spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => jsonResponse(queueItems))
    );
    const view = renderWithProviders(<CallQueue />);
    expect(await screen.findByRole("link", { name: callId })).toBeTruthy();
    expect(document.documentElement.dir).toBe("ltr");

    fireEvent.change(screen.getByLabelText("Language"), {
      target: { value: "ar" },
    });

    await waitFor(() => expect(document.documentElement.dir).toBe("rtl"));
    expect(document.documentElement.lang).toBe("ar");
    const region = screen.getByRole("region", {
      name: "قائمة المكالمات اللاحقة",
    });
    expect(region.getAttribute("dir")).toBe("rtl");
    expect(region.getAttribute("lang")).toBe("ar");
    expect(view.container.querySelector("div[dir='rtl']")).not.toBeNull();
    // Every control keeps an accessible name after the switch.
    expect(screen.getByLabelText("اللغة")).toBeTruthy();
    expect(screen.getByLabelText("حالة المراجعة")).toBeTruthy();
    expect(screen.getByRole("button", { name: "تسجيل الخروج" })).toBeTruthy();
    expectKeyboardOperableControls(view.container, 7);
  });

  test("text contrast is at least 4.5:1 on the shell, queue, and detail surfaces", async () => {
    spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => jsonResponse(queueItems))
    );
    const pairs = new Map<string, ContrastPair>();

    const loaded = renderWithProviders(
      <>
        <CallQueue />
        <CallDetail callId={callId} />
      </>,
      true
    );
    expect(await screen.findByRole("link", { name: callId })).toBeTruthy();
    collectContrastPairs(loaded.container, pairs);
    loaded.unmount();

    const error = render(
      <OperatorI18nProvider>
        <OperatorShell error>
          <p>Call review</p>
        </OperatorShell>
      </OperatorI18nProvider>
    );
    expect(
      screen.getByRole("alert", {
        name: "The operator console could not be loaded. Try again.",
      })
    ).toBeTruthy();
    collectContrastPairs(error.container, pairs);
    error.unmount();

    assertContrast(pairs, [
      "amber-950|amber-100", // the synthetic-demo banner
      "slate-950|slate-50", // page body text
      "slate-950|white", // cards, controls, and buttons
      "slate-950|slate-100", // button hover state
      "slate-700|white", // secondary labels
      "slate-800|slate-100", // queue table header
      "slate-900|white", // queue call-id link
      "red-900|red-50", // error alerts
    ]);
  });

  test("text contrast is at least 4.5:1 on the ticket-action feedback states", async () => {
    const fetchMock = spyOn(globalThis, "fetch").mockImplementation(
      fetchStub(async () => jsonResponse(queueItems))
    );
    spyOn(crypto, "randomUUID").mockReturnValue(actionKey);
    const pairs = new Map<string, ContrastPair>();
    const view = renderWithProviders(<TicketActions callId={callId} />, true);
    expect(await screen.findByText("Ticket actions")).toBeTruthy();

    // Validation messages: red on the white card.
    const noteForm = screen.getByRole("form", { name: "Add work note" });
    fireEvent.submit(noteForm);
    expect(
      await screen.findByText("Enter a work note between 1 and 4000 characters.")
    ).toBeTruthy();
    collectContrastPairs(view.container, pairs);

    // Completed state: green on the white card.
    fetchMock.mockImplementation(
      fetchStub(async (_input, init) => {
        const key = new Headers(init?.headers).get("Idempotency-Key") ?? "";
        return jsonResponse({
          action: "work_note",
          idempotency_key: `operator:work-note:${key}`,
          status: "completed",
          ticket: {
            ticket_id: ticketId,
            description: "Synthetic provider description",
            subject: "Synthetic password reset",
            state: "open",
            sentiment: "negative",
            work_notes: "Synthetic baseline work note one",
            updated_at: null,
          },
        });
      })
    );
    fireEvent.change(screen.getByLabelText("Work note"), {
      target: { value: "Synthetic note" },
    });
    fireEvent.change(screen.getByLabelText("Work note reason"), {
      target: { value: "Synthetic reason" },
    });
    fireEvent.submit(noteForm);
    expect(await screen.findByText("Work note completed.")).toBeTruthy();
    collectContrastPairs(view.container, pairs);

    // Review state: amber on the amber panel.
    fetchMock.mockImplementation(
      fetchStub(async (_input, init) => {
        const key = new Headers(init?.headers).get("Idempotency-Key") ?? "";
        return jsonResponse({
          action: "work_note",
          idempotency_key: `operator:work-note:${key}`,
          status: "review",
          ticket: null,
        });
      })
    );
    fireEvent.change(screen.getByLabelText("Work note"), {
      target: { value: "Synthetic note" },
    });
    fireEvent.change(screen.getByLabelText("Work note reason"), {
      target: { value: "Synthetic reason" },
    });
    fireEvent.submit(noteForm);
    expect(
      await screen.findByText(
        "The action needs review. Retry the same action or start a new one."
      )
    ).toBeTruthy();
    collectContrastPairs(view.container, pairs);

    assertContrast(pairs, [
      "red-900|white", // validation messages
      "green-900|white", // completed status
      "amber-950|amber-50", // failed/review panel
      "slate-950|white", // form labels and buttons
    ]);
  });
});
