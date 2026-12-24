import { afterEach, beforeEach, describe, expect, spyOn, test } from "bun:test";

import { fireEvent, render, screen } from "@testing-library/react";
import { act } from "react";
import { hydrateRoot } from "react-dom/client";
import { renderToString } from "react-dom/server";

import {
  OPERATOR_LANGUAGE_STORAGE_KEY,
  OperatorI18nProvider,
  useOperatorI18n,
} from "./i18n";

const Probe = () => {
  const { dir, language, setLanguage, texts } = useOperatorI18n();

  return (
    <section dir={dir} data-language={language}>
      <h1>{texts.consoleTitle}</h1>
      <p>{texts.loading}</p>
      <button type="button" onClick={() => setLanguage("ar")}>
        Arabic
      </button>
    </section>
  );
};

const page = (
  <OperatorI18nProvider>
    <Probe />
  </OperatorI18nProvider>
);

describe("operator i18n", () => {
  beforeEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "en";
    document.documentElement.dir = "ltr";
  });

  afterEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    document.documentElement.lang = "en";
    document.documentElement.dir = "ltr";
  });

  test("server rendering always uses the complete English default", () => {
    window.localStorage.setItem(OPERATOR_LANGUAGE_STORAGE_KEY, "ar");

    const html = renderToString(page);

    expect(html).toContain("DDA Operator");
    expect(html).toContain("Loading operator console…");
    expect(html).toContain('dir="ltr"');
    expect(html).not.toContain("لوحة مشغل DDA");
    expect(html).not.toContain("جارٍ تحميل لوحة المشغل…");
  });

  test("switches to real Arabic copy and RTL, then persists the choice", async () => {
    render(page);

    expect(screen.getByRole("heading", { name: "DDA Operator" })).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Arabic" }));

    expect(
      await screen.findByRole("heading", { name: "لوحة مشغل DDA" })
    ).toBeTruthy();
    expect(screen.getByText("جارٍ تحميل لوحة المشغل…")).toBeTruthy();
    expect(document.documentElement.lang).toBe("ar");
    expect(document.documentElement.dir).toBe("rtl");
    expect(window.localStorage.getItem(OPERATOR_LANGUAGE_STORAGE_KEY)).toBe(
      "ar"
    );
  });

  test("restores a persisted language after the initial English render", async () => {
    window.localStorage.setItem(OPERATOR_LANGUAGE_STORAGE_KEY, "ar");

    render(page);

    expect(
      await screen.findByRole("heading", { name: "لوحة مشغل DDA" })
    ).toBeTruthy();
    expect(document.documentElement.dir).toBe("rtl");
  });

  test("hydrates the English SSR markup before applying Arabic without a mismatch", async () => {
    window.localStorage.setItem(OPERATOR_LANGUAGE_STORAGE_KEY, "ar");
    const container = document.createElement("div");
    container.innerHTML = renderToString(page);
    document.body.appendChild(container);
    const consoleError = spyOn(console, "error").mockImplementation(() => {
      /* Capture React hydration diagnostics for the assertion below. */
    });
    const roots: ReturnType<typeof hydrateRoot>[] = [];

    await act(async () => {
      roots.push(hydrateRoot(container, page));
    });

    expect(container.querySelector("h1")?.textContent).toBe("لوحة مشغل DDA");
    expect(document.documentElement.lang).toBe("ar");
    expect(document.documentElement.dir).toBe("rtl");
    expect(
      consoleError.mock.calls.filter(([message]) =>
        String(message).toLowerCase().includes("hydrat")
      )
    ).toEqual([]);

    const root = roots[0];
    if (root !== undefined) {
      await act(async () => root.unmount());
    }
    container.remove();
  });
});
