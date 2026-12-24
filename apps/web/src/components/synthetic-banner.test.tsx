import { afterEach, beforeEach, describe, expect, test } from "bun:test";

import { render, screen } from "@testing-library/react";

import { OperatorI18nProvider } from "@/operator/i18n";

import { SyntheticBanner } from "./synthetic-banner";

describe("SyntheticBanner", () => {
  beforeEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "en";
    document.documentElement.dir = "ltr";
  });

  afterEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "en";
    document.documentElement.dir = "ltr";
  });

  test("always makes the synthetic-only scope visible", () => {
    render(
      <OperatorI18nProvider>
        <SyntheticBanner />
      </OperatorI18nProvider>
    );

    expect(
      screen.getByRole("status", {
        name: "Synthetic demo: no real citizen data.",
      })
    ).toBeTruthy();
  });
});
