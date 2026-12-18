// FTF-LOOP-2-T-W2: the shared server-failure text covers `database_unavailable` (FTF-LOOP-0-F1 A5),
// in both languages, retryable, never the raw code; the busy and generic texts are unchanged.
// Faults this reddens: the unavailable branch removed (it falls to the generic "(503)" text), the
// wrong next step, an untranslated Arabic text, the raw code shown, the busy text reused.
import { describe, expect, test } from "vitest";

import {
  DATABASE_BUSY,
  DATABASE_UNAVAILABLE,
  isServerFailure,
  serverError,
  serverFailureText,
} from "../components/ui/errors";
import { PHRASES } from "../components/ui/phrases";
import { mandateFailureMessage } from "../components/project-mandate/strings_project_mandate";

describe("[LOOP2TW2-UNAVAILABLE] the shared text for a database the API cannot reach", () => {
  test.each(["en", "ar"] as const)("%s: message, next step, retryable, no raw code", (locale) => {
    expect(DATABASE_UNAVAILABLE).toBe("database_unavailable");
    const error = serverError(503, DATABASE_UNAVAILABLE, locale);
    expect(error).toEqual({
      message: PHRASES.databaseUnavailable[locale],
      kind: "retry",
      recoveryText: PHRASES.serverProblemNext[locale],
    });
    const text = serverFailureText(503, DATABASE_UNAVAILABLE, locale);
    expect(text).toBe(
      `${PHRASES.databaseUnavailable[locale]} ${PHRASES.serverProblemNext[locale]}`,
    );
    expect(text).not.toContain("database_unavailable");
    expect(text).not.toContain(PHRASES.databaseBusy[locale]);
    expect(text).not.toContain("503");
  });

  test("the Arabic text is Arabic and differs from the English", () => {
    expect(PHRASES.databaseUnavailable.ar).toMatch(/[؀-ۿ]/);
    expect(PHRASES.databaseUnavailable.ar).not.toBe(PHRASES.databaseUnavailable.en);
  });

  test.each(["en", "ar"] as const)(
    "%s: busy and any other 5xx keep their own shared texts",
    (locale) => {
      expect(serverError(503, DATABASE_BUSY, locale).message).toBe(PHRASES.databaseBusy[locale]);
      expect(serverError(500, "unexpected_code_xyz", locale).message).toBe(
        PHRASES.serverProblem[locale].replace("{status}", "500"),
      );
      expect(serverError(502, null, locale).message).toBe(
        PHRASES.serverProblem[locale].replace("{status}", "502"),
      );
    },
  );

  test("a server failure is exactly 500-599", () => {
    expect([499, 500, 503, 599, 600].map(isServerFailure)).toEqual([
      false,
      true,
      true,
      true,
      false,
    ]);
  });
});

// FTF-LOOP-2-T-W2 (pre-review r2 A1): the project and budget screens hand a 5xx's code to the
// shared server text, so a busy or unreachable database gets its own words (never the raw code);
// any other 5xx is the generic text. Reverting to `detail: null` gives "(503)" for both: red.
describe("[LOOP2TW2-MANDATE] project / budget failures on a 5xx", () => {
  test.each(["en", "ar"] as const)("%s", (locale) => {
    const busy = { kind: "http", status: 503, detail: DATABASE_BUSY } as const;
    const down = { kind: "http", status: 503, detail: DATABASE_UNAVAILABLE } as const;
    const other = { kind: "http", status: 500, detail: "w2_unmapped_code" } as const;
    for (const area of ["project", "budget"] as const) {
      expect(mandateFailureMessage(busy, area, locale)).toBe(
        serverFailureText(503, DATABASE_BUSY, locale),
      );
      expect(mandateFailureMessage(down, area, locale)).toBe(
        serverFailureText(503, DATABASE_UNAVAILABLE, locale),
      );
      expect(mandateFailureMessage(other, area, locale)).toBe(serverFailureText(500, null, locale));
      expect(mandateFailureMessage(other, area, locale)).not.toContain("w2_unmapped_code");
      // Another 5xx status (the default branch) hands its code on too.
      expect(
        mandateFailureMessage({ kind: "http", status: 500, detail: DATABASE_BUSY }, area, locale),
      ).toBe(serverFailureText(500, DATABASE_BUSY, locale));
    }
  });
});
