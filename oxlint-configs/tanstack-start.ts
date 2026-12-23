import type { OxlintConfig } from "oxlint";

/**
 * The web app imports its own modules through the `@/` alias (`apps/web/tsconfig.json`), never
 * through `../`: a file moved to another directory keeps every import it makes, so moving pages and
 * components around never breaks the build. Imports within one directory stay `./`.
 */
export default {
  overrides: [
    {
      files: ["apps/web/src/**"],
      rules: {
        "no-restricted-imports": [
          "error",
          {
            patterns: [
              {
                group: ["..", "../**", "**/../**"],
                message:
                  "Import from `@/` (apps/web/src) instead of `../`, so the file keeps its imports when it moves.",
              },
            ],
          },
        ],
      },
    },
  ],
} satisfies OxlintConfig;
