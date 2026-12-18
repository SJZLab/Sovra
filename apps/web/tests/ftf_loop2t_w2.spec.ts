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
