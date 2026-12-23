import { describe, expect, test } from "bun:test";
import { readFileSync } from "node:fs";

import { webAppManifest } from "./web-app-manifest";

const icon = (size: number) =>
  readFileSync(new URL(`assets/app-icon-${size}.png`, import.meta.url));

// The `data:` URLs Vite builds for the manifest route's `?inline` imports.
const ICONS = {
  icon192: `data:image/png;base64,${icon(192).toString("base64")}`,
  icon512: `data:image/png;base64,${icon(512).toString("base64")}`,
};

describe("webAppManifest", () => {
  test("names itself and carries only inline PNG icons", () => {
    const manifest = webAppManifest("Notes", ICONS);

    expect(manifest.id).toBe("/");
    expect(manifest.icons.length).toBeGreaterThan(0);

    for (const entry of manifest.icons) {
      expect(entry.src).toStartWith("data:image/png;base64,");
    }
  });
});
