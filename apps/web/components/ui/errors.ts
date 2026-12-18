import { phrase, type Locale } from "./phrases";
import { rbacParts } from "./rbac";

/**
 * What the user should do next. Each kind has its own recovery sentence (`AlertMessage`): a retry
 * is wrong advice for a 403 (ask for access), a 409 (reload first), a missing selection (select
 * it), or a write whose outcome is unknown (check the current state before re-running it).
 */
export type RecoveryKind =
  | "retry"
  | "verify-state"
  | "permission"
  | "signin"
  | "conflict"
  | "input"
  | "rejected"
  | "throttled";

export interface UiError {
  message: string;
  kind: RecoveryKind;
  /** FTF-UX07: an exact recovery line (the shared access map's next step) instead of the kind's. */
  recoveryText?: string;
}

export function uiError(message: string, kind: RecoveryKind = "retry"): UiError {
  return { message, kind };
}

/** The recovery kind a failed HTTP status implies. */
/**
 * FTF-UX07 (certifier N1): an access refusal as a request-level error, from the shared map: the
 * reason is the alert, the next step its recovery line. Null for any other code.
 */
export function accessError(code: string | null | undefined, locale: Locale): UiError | null {
  const parts = rbacParts(code, locale);
  if (parts === null) return null;
  return {
    message: parts.reason,
    kind: code === "not_authenticated" ? "signin" : "permission",
    recoveryText: parts.next,
  };
}

/** FTF-LOOP-2-T-W: the API's code for a busy database (503, `Retry-After`). */
export const DATABASE_BUSY = "database_busy";

/** FTF-LOOP-2-T-W2: the API's code for a database it cannot reach (503, `Retry-After`;
 * FTF-LOOP-0-F1). */
export const DATABASE_UNAVAILABLE = "database_unavailable";

/** FTF-LOOP0-F2: the API's code for a database connection lost during COMMIT (503, no
 * `Retry-After`): the change may have landed, so the user checks before retrying. */
export const DATABASE_OUTCOME_UNKNOWN = "database_outcome_unknown";

/** True for the API's busy-database answer: a 5xx whose code is `database_busy`. */
export function isDatabaseBusy(status: number, detail: string | null | undefined): boolean {
  return isServerFailure(status) && detail === DATABASE_BUSY;
}

/** True for a server-side failure: any 5xx answer. */
export function isServerFailure(status: number): boolean {
  return status >= 500 && status <= 599;
}

/**
 * The shared error for a server-side failure (5xx), never the backend's own `detail` text: a busy
 * database says so and asks for a short wait; an unreachable database says so and asks for a longer
 * one; any other 5xx names the status and asks for a longer one. FTF-LOOP-2-T-W2: every screen
 * shows this for a 5xx whose code it does not map itself. All are retryable (NN/g H9: what happened
 * and what to do next, in the page's language).
 */
export function serverError(
  status: number,
  detail: string | null | undefined,
  locale: Locale,
): UiError {
  if (detail === DATABASE_BUSY) {
    return {
      message: phrase("databaseBusy", locale),
      kind: "retry",
      recoveryText: phrase("databaseBusyNext", locale),
    };
  }
  if (detail === DATABASE_OUTCOME_UNKNOWN) {
    return {
      message: phrase("databaseOutcomeUnknown", locale),
      kind: "verify-state",
      recoveryText: phrase("databaseOutcomeUnknownNext", locale),
    };
  }
  if (detail === DATABASE_UNAVAILABLE) {
    return {
      message: phrase("databaseUnavailable", locale),
      kind: "retry",
      recoveryText: phrase("serverProblemNext", locale),
    };
  }
  return {
    message: phrase("serverProblem", locale, { status }),
    kind: "retry",
    recoveryText: phrase("serverProblemNext", locale),
  };
}

/** `serverError` as one sentence ("<what happened> <what to do next>"), for screens that show a
 * single line of text rather than an `AlertMessage`. */
export function serverFailureText(
  status: number,
  detail: string | null | undefined,
  locale: Locale,
): string {
  const error = serverError(status, detail, locale);
  return `${error.message} ${error.recoveryText}`;
}

export function kindForStatus(status: number): RecoveryKind {
  if (status === 401) return "signin";
  if (status === 403) return "permission";
  if (status === 409) return "conflict";
  if (status === 429) return "throttled";
  if (status === 400 || status === 404 || status === 422) return "rejected";
  return "retry";
}

/**
 * Error for a `fetch` or `response.json()` call that threw.
 *
 * - A body that is not valid JSON surfaces as a `SyntaxError` whose message quotes the parser and
 *   the start of the body; that text is never shown (English, not for the user, echoes server
 *   content). For a read the localized malformed-response message says nothing was changed. For a
 *   WRITE the server answered 200, so the write (or a paid probe) very likely happened: the
 *   message says the result could not be read, and the recovery is to check the current state
 *   before running it again -- never "nothing was changed", never a blind retry.
 * - A `TypeError` is the browser's own fetch failure ("Failed to fetch" / "Load failed" /
 *   "NetworkError ..."), English text that differs per browser: a localized message replaces it.
 * - Any other thrown error keeps the existing "network error: <reason>" form in English; its
 *   message is English text from elsewhere, so under any other locale (or when it carries none) the
 *   localized unknown-error reason is shown instead.
 */
export function networkError(
  caught: unknown,
  locale: Locale,
  options: { write?: boolean } = {},
): UiError {
  const write = options.write === true;
  const kind: RecoveryKind = write ? "verify-state" : "retry";
  if (caught instanceof SyntaxError) {
    return uiError(
      phrase(write ? "malformedWriteResponseMessage" : "malformedResponseMessage", locale),
      kind,
    );
  }
  const reason =
    caught instanceof TypeError
      ? phrase("networkErrorUnreachable", locale)
      : caught instanceof Error && caught.message && locale === "en"
        ? caught.message
        : phrase("networkErrorUnknown", locale);
  return uiError(`${phrase("networkErrorPrefix", locale)} ${reason}`, kind);
}
