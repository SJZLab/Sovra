/**
 * Evaluation case editor/import UI (FTF-0602, Section 6.14/23-24/26-27/69.1-69.2/78.2).
 *
 * Consumes only the frozen FTF-0602-P1 routes in
 * `packages/contracts/openapi/06-interface.yaml`:
 *
 *   GET   .../evaluation-suites/{suite}/cases?limit&after
 *   POST  .../evaluation-suites/{suite}/cases          {cases: [1..500]}
 *   GET   .../evaluation-suites/{suite}/cases/{case}
 *   PATCH .../evaluation-suites/{suite}/cases/{case}
 *
 * Acceptance ("UI/import defines cases, independent expected state,
 * severity/category/language and grouping"):
 *
 * - Import parses a pasted or uploaded JSON array / JSON Lines file in the
 *   browser (the server never parses files) and sends one all-or-nothing
 *   POST. Every case carries its own `expected_json`, `severity`,
 *   `category`, `language` and `group_key`; nothing is defaulted here, so a
 *   missing field is the server's `required` error, not a silent fill.
 * - The editor changes only the fields the user touched (PATCH), and never
 *   `case_key`, which is immutable.
 *
 * Negative acceptance ("Model self-report as sole critical success oracle is
 * rejected; final answers unavailable to training roles"):
 *
 * - A case with `critical: true` and a grader that is not an independent
 *   oracle (anything but tool_name, tool_arguments, tool_sequence,
 *   state_transition, forbidden_action, required_refusal) is blocked in the
 *   browser before any request and, independently, the route's
 *   `critical_oracle_not_independent` 400 is shown as an error. The server
 *   is the enforcement; the browser check only saves a round trip.
 * - A 403 `final_suite_content_restricted` clears every case from the
 *   screen and renders no content, so a training role never sees final
 *   answers; a UI control never authorizes anything.
 * - Validation errors name the row, field and code only; the submitted
 *   value is never echoed. Provider/network failures are errors, never a
 *   successful import (Law 17).
 *
 * FTF-UX06 round 1 (docs/design/audit-2026-10.md section 8, cross-cutting
 * X1/X3/X4/X7): rebuilt on the certified `apps/web/components/ui/`
 * library and `tokens.css` (X1); full bilingual en/ar + RTL via a `locale`
 * prop and `evaluation-factory/strings_0602.ts` (X4); every field-level
 * error is now connected to the specific input it names via
 * `aria-describedby`, not just listed (X3); loading/importing/saving use
 * `aria-busy` immediately and the shared `Pending` indicator once an
 * operation runs past NN/g's 1 s threshold (X7); the three JSON fields now
 * carry a schema hint and validate on blur, before submit (per-component
 * H5); an import field error now names the affected row's own `case_key`
 * alongside its row number, not just the row index (per-component H9).
 * `Field`/`StatusBadge` are not used directly: `Field` only wraps
 * `<input>` (none of this screen's `<select>`/`<textarea>` fields fit it)
 * and no `StatusBadge` state word describes an evaluation case; their
 * exact label/helper/error/`aria-describedby` mechanism is replicated
 * inline instead of adding new shared primitives, which is out of this
 * round's scope (disclosed, not hidden, matching FTF-UX03 round 1's own
 * disclosed chip-editor deferral). `DataTable` is not used for the case
 * list either: its `<tr>` offers no per-row test hook, and the certified
 * `ftf_0602.spec.ts` suite asserts on one `case-row-{id}` element holding
 * the whole row's text; the list keeps its `<ul>`/`<li>` structure
 * (`ftf_0602.spec.ts` already tolerates either, querying `li, tr`).
 *
 * Scope disclosed, not hidden (same precedent as
 * `model_to_artifact_mapping_ui.tsx`): this repository has no Next.js
 * `app/` page tree yet (FTF-H029), so this component is DOM-tested with
 * Vitest + React Testing Library + jsdom and a mocked `fetch`; it is
 * UNWIRED to a page until that mount exists.
 *
 * FTF-UX06 round 2 (QUEUE.md Active item 0f, PR #975's return of #964):
 * `apps/web/tests/ftf_ux06_browser.spec.ts` now gives the real-Chromium
 * §72.5 evidence round 1 deferred -- viewports 1280/768/390/320, 200% zoom,
 * keyboard-only Tab order with a visible focus outline, and an axe scan in
 * light AND dark, over load/populated/empty/error/edit states, en and ar.
 * Long values (`category`, a 100+ char `case_key`/`group_key`) no longer
 * overflow (`overflowWrap: "anywhere"` on every row/heading/list-item that
 * renders one). A failed load, import or save now takes focus on its own
 * alert (`FocusableAlert`) instead of leaving it on `<body>`, and each alert
 * names a concrete recovery step. The case list's empty state now has a
 * real action (focuses the import textarea). `category`/`language`/
 * `group_key`/`weight` -- the four plain `<input>` fields `Field` can
 * render -- are now built on the shared `ui/Field` component instead of
 * the hand-rolled label/error wrapper (round 1's disclosed deferral);
 * `severity`/`critical`/`grader_type` stay hand-rolled (`<select>`/
 * checkbox, which `Field` does not support) and the three JSON textareas
 * keep their own schema-hint/on-blur wiring, both still disclosed. A
 * server-returned field name and validation code (`group_key`/`required`,
 * etc.) is now translated for `locale="ar"` (`fieldDisplay`/`codeDisplay`);
 * the default English locale keeps the exact byte-identical text the
 * certified `ftf_0602.spec.ts` suite asserts. A non-JSON 200 response and
 * an unreachable-server `fetch()` rejection no longer leak the browser's
 * own untranslated parser/network message into an Arabic render (mapped to
 * the existing localized "malformed"/"unreachable" phrases; an unrecognized
 * network reason still falls back to the existing `errUnknownReason`
 * phrase rather than showing raw English, same fallback discipline as
 * `ERROR_DETAIL_KEY`).
 *
 * FTF-UX06 round 3 (QUEUE.md Active item 0f): the overflow wrap is declared once at the component
 * root so every descendant (the saved/imported notice, every alert) inherits it; a save answered 403
 * `final_suite_content_restricted` is announced by an alert OUTSIDE the closing form that takes
 * focus; save field errors also render through the UX01 `ErrorSummary` (field links); every store
 * code is mapped and an unmapped code is a localized generic phrase under Arabic; the saved notice,
 * row hint and edit heading isolate the case_key in a `<bdi>`; a 403 `role_not_authorized` names an
 * access step and a 5xx / transport failure names a retry (never "fix the field/file"); form ids
 * come from `useId`. The earlier "no severity 3-4 remains" and "certified parent spec could not
 * change" claims are withdrawn (see the round-3 submission).
 */

import { useEffect, useId, useRef, useState, type ReactNode } from "react";

import {
  Button,
  EmptyState,
  ErrorSummary,
  Field,
  Pending,
  useFocusNext,
  useRequestAnnouncer,
  rbacText,
  isRbacCode,
  mayTakeFocus,
  serverFailureText,
  isDatabaseBusy,
} from "../ui";
import { dirFor, resolveLocale, t0602, type Locale } from "./strings_0602";

export const GRADER_TYPES = [
  "exact_match",
  "json_schema",
  "tool_name",
  "tool_arguments",
  "tool_sequence",
  "state_transition",
  "forbidden_action",
  "required_refusal",
  "contains_fact",
  "numeric_tolerance",
  "latency",
  "cost",
  "llm_judge",
] as const;

/** Section 27 / 69.2: the graders whose verdict does not rest on model self-report. */
export const INDEPENDENT_CRITICAL_GRADERS: readonly string[] = [
  "tool_name",
  "tool_arguments",
  "tool_sequence",
  "state_transition",
  "forbidden_action",
  "required_refusal",
];

export const SEVERITIES = ["low", "medium", "high", "critical"] as const;
export const MAX_IMPORT_CASES = 500;

export interface EvaluationCase {
  id: string;
  case_key: string;
  category: string;
  severity: (typeof SEVERITIES)[number];
  critical: boolean;
  language: string;
  group_key: string;
  input_json: Record<string, unknown>;
  expected_json: Record<string, unknown>;
  grader_type: (typeof GRADER_TYPES)[number];
  grader_config_json: Record<string, unknown>;
  weight: number;
}

export interface EvaluationCaseEditorImportProps {
  apiBaseUrl: string;
  organizationId: string;
  projectId: string;
  suiteId: string;
  /** UX_STANDARD.md X4: standard phrases are bilingual without asking; defaults to English. */
  locale?: Locale;
}

function trimBase(apiBaseUrl: string): string {
  return apiBaseUrl.replace(/\/$/, "");
}

export function casesUrl(
  apiBaseUrl: string,
  organizationId: string,
  projectId: string,
  suiteId: string,
): string {
  return (
    `${trimBase(apiBaseUrl)}/api/v1/organizations/${organizationId}` +
    `/projects/${projectId}/evaluation-suites/${suiteId}/cases`
  );
}

export function caseUrl(
  apiBaseUrl: string,
  organizationId: string,
  projectId: string,
  suiteId: string,
  caseId: string,
): string {
  return `${casesUrl(apiBaseUrl, organizationId, projectId, suiteId)}/${caseId}`;
}

/** Maps a backend `detail` code to its catalogue key; an unknown code falls through to `errGeneric`. */
const ERROR_DETAIL_KEY: Record<string, Parameters<typeof t0602>[0]> = {
  not_found: "errNotFound",
  not_authenticated: "errNotAuthenticated",
  suite_locked: "errSuiteLocked",
  duplicate_case_key: "errDuplicateCaseKey",
  role_not_authorized: "errRoleNotAuthorized",
  final_suite_content_restricted: "errFinalRestricted",
  validation_failed: "errValidationFailed",
  invalid_request: "errInvalidRequest",
  invalid_query: "errInvalidQuery",
  body_too_large: "errBodyTooLarge",
};

interface FieldError {
  index: number | null;
  field: string | null;
  code: string;
}

/** Which recovery sentence a top-level alert names (WRONG-RECOVERY-STEPS, round 2): the
 * operation's own default, or an override for a 403 (never retryable) or a transport/shape
 * failure (never a field problem). */
type RecoveryKey =
  | "recoverList"
  | "recoverImport"
  | "recoverSave"
  | "recoverRestricted"
  | "recoverRetry"
  | "recoverAccess"
  | "recoverIncluded"
  | "recoverNoFix"
  | "recoverSignIn";

interface Failure {
  message: string;
  fieldErrors: FieldError[];
  restricted: boolean;
  /** Round 3 (WRONG-RECOVERY): set when the default "fix the field/file" step would be wrong. */
  recovery: RecoveryKey | null;
}

/** Overrides the operation's own recovery step: a 403 is fixed by access, a 5xx by retrying. */
function recoveryFor(detail: string | null, status: number): RecoveryKey | null {
  if (detail === "final_suite_content_restricted") return "recoverRestricted";
  // FTF-UX07 (N1): the shared access text already names its recovery; a second one would repeat
  // it, or contradict it (a failed security check is fixed by reloading, not by a role change).
  if (isRbacCode(detail)) return "recoverIncluded";
  if (status === 403) return "recoverAccess";
  if (detail === "duplicate_case_key") return null; // the file is what needs fixing
  if (detail === "not_authenticated" || status === 401) return "recoverSignIn";
  if (status === 404 || status === 409) return "recoverNoFix";
  if (status >= 500) return "recoverRetry";
  return null;
}

/** The recovery line; none when the message is the shared access text, which names its own. */
function recoveryText(key: RecoveryKey, locale: Locale | string): string {
  return key === "recoverIncluded" ? "" : t0602(key, locale);
}

/** Splits a localized template around one `{name}` so the value can sit in its own `<bdi>`. */
const SLOT = "\u0000";
function withBdi(
  key: Parameters<typeof t0602>[0],
  locale: Locale | string,
  name: string,
  value: string,
  vars: Record<string, string | number> = {},
): ReactNode {
  const [before, after] = t0602(key, locale, { ...vars, [name]: SLOT }).split(SLOT);
  return (
    <>
      {before}
      <bdi>{value}</bdi>
      {after}
    </>
  );
}

/** FTF-UX06 round 2 (NOT-BILINGUAL): a server-returned field name or validation code is translated
 * for Arabic only; the default English locale keeps the exact raw text round 1 shipped (certified
 * `ftf_0602.spec.ts` asserts the literal code/field substrings at the default locale). An unmapped
 * field or code falls back to the raw value under Arabic too -- disclosed, not hidden, same as
 * `ERROR_DETAIL_KEY`'s own fallback below. */
const FIELD_LABEL_KEY: Record<string, Parameters<typeof t0602>[0]> = {
  category: "fieldCategory",
  severity: "fieldSeverity",
  critical: "fieldCritical",
  language: "fieldLanguage",
  group_key: "fieldGroupKey",
  grader_type: "fieldGrader",
  input_json: "fieldInputJson",
  expected_json: "fieldExpectedJson",
  grader_config_json: "fieldGraderConfigJson",
  weight: "fieldWeight",
  case_key: "fieldCaseKey",
};

const SEVERITY_KEY: Record<(typeof SEVERITIES)[number], Parameters<typeof t0602>[0]> = {
  low: "severityLow",
  medium: "severityMedium",
  high: "severityHigh",
  critical: "severityCritical",
};

/** The visible option/row text is translated; the submitted `value` (SEVERITIES) never changes. */
function severityDisplay(severity: string, locale: Locale | string): string {
  if (resolveLocale(locale) === "en") return severity;
  const key = SEVERITY_KEY[severity as (typeof SEVERITIES)[number]];
  return key ? t0602(key, locale) : severity;
}

const FIELD_CODE_KEY: Record<string, Parameters<typeof t0602>[0]> = {
  required: "codeRequired",
  too_long: "codeTooLong",
  invalid_value: "codeInvalidValue",
  unsupported: "codeUnsupported",
  requires_independent_grader: "codeRequiresIndependentGrader",
  critical_oracle_not_independent: "codeCriticalOracleNotIndependent",
  body_malformed: "codeBodyMalformed",
  duplicate_case_key: "codeDuplicateCaseKeyField",
  invalid_type: "codeInvalidType",
  unknown_field: "codeUnknownField",
  empty_object: "codeEmptyObject",
  too_large: "codeTooLarge",
  immutable: "codeImmutable",
  empty_patch: "codeEmptyPatch",
  invalid_json: "codeInvalidJson",
};

function fieldDisplay(field: string | null, locale: Locale | string): string | null {
  if (field === null) return null;
  if (resolveLocale(locale) === "en") return field;
  const key = FIELD_LABEL_KEY[field];
  return key ? t0602(key, locale) : t0602("fieldUnknown", locale);
}

function codeDisplay(code: string, locale: Locale | string): string {
  if (resolveLocale(locale) === "en") return code;
  const key = FIELD_CODE_KEY[code];
  // FTF-UX06 round 3: an unmapped code is never shown raw under Arabic.
  return key ? t0602(key, locale) : t0602("codeUnknown", locale);
}

/** Only these three well-known fetch()-level messages (Chrome/Firefox/Safari, for an unreachable
 * server or a blocked CORS request) are translated; anything else falls back to the generic
 * `errUnknownReason` phrase under Arabic rather than leaking raw, untranslated browser text. */
const KNOWN_NETWORK_REASONS = new Set([
  "Failed to fetch",
  "Load failed",
  "NetworkError when attempting to fetch resource.",
]);

function networkReasonDisplay(reason: string, locale: Locale | string): string {
  if (resolveLocale(locale) === "en") return reason;
  return KNOWN_NETWORK_REASONS.has(reason)
    ? t0602("networkReasonUnreachable", locale)
    : t0602("errUnknownReason", locale);
}

async function readFailure(response: Response, locale: Locale | string = "en"): Promise<Failure> {
  let detail: string | null = null;
  const fieldErrors: FieldError[] = [];
  try {
    const body = await response.json();
    if (body && typeof body.detail === "string") detail = body.detail;
    if (body && Array.isArray(body.errors)) {
      for (const entry of body.errors) {
        if (entry && typeof entry.code === "string") {
          // Only the row, field and code are kept; a value is never read.
          fieldErrors.push({
            index: typeof entry.index === "number" ? entry.index : null,
            field: typeof entry.field === "string" ? entry.field : null,
            code: entry.code,
          });
        }
      }
    }
  } catch {
    // fall through to the generic message below
  }
  const key = detail ? ERROR_DETAIL_KEY[detail] : undefined;
  // FTF-UX06 round 2 (NOT-BILINGUAL): an unmapped server `detail` code keeps the exact raw text
  // round 1 shipped at the default English locale, but is never shown raw under Arabic -- a code
  // this build does not recognize degrades to the generic, already-localized `errGeneric` message.
  // FTF-UX07 (N1): an access refusal names its recovery from the shared map.
  const access = rbacText(detail, locale);
  // FTF-LOOP-2-T-W: a busy database (503 database_busy) gets the shared busy text, which names its
  // own next step -- never the raw code. Every other answer keeps this screen's wording.
  const server = !access && !key && isDatabaseBusy(response.status, detail);
  const message = access
    ? access
    : key
      ? t0602(key, locale)
      : server
        ? serverFailureText(response.status, detail, resolveLocale(locale))
        : detail && resolveLocale(locale) === "en"
          ? detail
          : t0602("errGeneric", locale, { status: response.status });
  return {
    message,
    fieldErrors,
    restricted: detail === "final_suite_content_restricted",
    recovery: server ? "recoverIncluded" : recoveryFor(detail, response.status),
  };
}

function networkFailure(caught: unknown, locale: Locale | string = "en"): Failure {
  const raw =
    caught instanceof Error && caught.message ? caught.message : t0602("errUnknownReason", locale);
  const reason = networkReasonDisplay(raw, locale);
  return {
    message: t0602("errNetwork", locale, { reason }),
    fieldErrors: [],
    restricted: false,
    recovery: "recoverRetry",
  };
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isCase(value: unknown): value is EvaluationCase {
  if (!isRecord(value)) return false;
  return (
    typeof value.id === "string" &&
    typeof value.case_key === "string" &&
    typeof value.grader_type === "string" &&
    typeof value.critical === "boolean" &&
    isRecord(value.input_json) &&
    isRecord(value.expected_json)
  );
}

/** Parse a JSON array or a JSON Lines file. Returns the cases or a reason. */
export function parseImportText(
  text: string,
  locale: Locale | string = "en",
): { cases: Record<string, unknown>[] } | { error: string } {
  const trimmed = text.trim();
  if (trimmed === "") return { error: t0602("parseEmpty", locale, { max: MAX_IMPORT_CASES }) };
  let rows: unknown[];
  if (trimmed.startsWith("[")) {
    try {
      const parsed: unknown = JSON.parse(trimmed);
      if (!Array.isArray(parsed)) return { error: t0602("parseNotArray", locale) };
      rows = parsed;
    } catch {
      return { error: t0602("parseNotJson", locale) };
    }
  } else {
    rows = [];
    const lines = trimmed.split(/\r?\n/);
    for (const [position, line] of lines.entries()) {
      if (line.trim() === "") continue;
      try {
        rows.push(JSON.parse(line));
      } catch {
        return { error: t0602("parseLineInvalid", locale, { line: position + 1 }) };
      }
    }
  }
  if (rows.length < 1 || rows.length > MAX_IMPORT_CASES) {
    return {
      error: t0602("parseCountRange", locale, { max: MAX_IMPORT_CASES, count: rows.length }),
    };
  }
  for (let i = 0; i < rows.length; i += 1) {
    if (!isRecord(rows[i])) return { error: t0602("parseRowNotObject", locale, { row: i + 1 }) };
  }
  return { cases: rows as Record<string, unknown>[] };
}

/** Rows whose own fields make a model self-report the sole critical oracle. */
export function nonIndependentCriticalRows(cases: Record<string, unknown>[]): number[] {
  const rows: number[] = [];
  cases.forEach((row, index) => {
    if (row.critical === true && !INDEPENDENT_CRITICAL_GRADERS.includes(String(row.grader_type))) {
      rows.push(index);
    }
  });
  return rows;
}

function parseObjectField(text: string): Record<string, unknown> | null {
  try {
    const parsed: unknown = JSON.parse(text);
    return isRecord(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

interface Draft {
  category: string;
  severity: string;
  critical: boolean;
  language: string;
  group_key: string;
  input_json: string;
  expected_json: string;
  grader_type: string;
  grader_config_json: string;
  weight: string;
}

function draftFrom(item: EvaluationCase): Draft {
  return {
    category: item.category,
    severity: item.severity,
    critical: item.critical,
    language: item.language,
    group_key: item.group_key,
    input_json: JSON.stringify(item.input_json, null, 2),
    expected_json: JSON.stringify(item.expected_json, null, 2),
    grader_type: item.grader_type,
    grader_config_json: JSON.stringify(item.grader_config_json ?? {}, null, 2),
    weight: String(item.weight),
  };
}

/** Only the fields the user changed; case_key is never part of a patch. */
function buildPatch(
  original: EvaluationCase,
  draft: Draft,
  locale: Locale | string = "en",
): { patch: Record<string, unknown> } | { error: string } {
  const patch: Record<string, unknown> = {};
  for (const key of ["category", "severity", "language", "group_key", "grader_type"] as const) {
    if (draft[key] !== original[key]) patch[key] = draft[key];
  }
  if (draft.critical !== original.critical) patch.critical = draft.critical;
  for (const key of ["input_json", "expected_json", "grader_config_json"] as const) {
    const parsed = parseObjectField(draft[key]);
    if (parsed === null) {
      return {
        error: t0602("jsonFieldMustBeObject", locale, { field: fieldDisplay(key, locale) ?? key }),
      };
    }
    if (key === "expected_json" && Object.keys(parsed).length === 0) {
      return { error: t0602("expectedMustNotBeEmpty", locale) };
    }
    if (JSON.stringify(parsed) !== JSON.stringify(original[key] ?? {})) patch[key] = parsed;
  }
  const weight = Number(draft.weight);
  if (draft.weight.trim() === "" || !Number.isFinite(weight) || weight <= 0) {
    return { error: t0602("weightMustBePositive", locale) };
  }
  if (weight !== original.weight) patch.weight = weight;
  return { patch };
}

/** "Row N" / "Request", localized; the word-order itself never changes (tests match it verbatim). */
function rowOrRequest(index: number | null, locale: Locale | string): string {
  return index === null ? t0602("requestWord", locale) : `${t0602("rowWord", locale)} ${index + 1}`;
}

/** FTF-UX06 round 2 (FOCUS-LOST-TO-BODY): a top-level error alert that takes keyboard focus the
 * moment it mounts, so focus never lands on `<body>` after a failed load/import/save -- the same
 * discipline `ui/ErrorSummary` already applies to field-level forms. Every call site (`loadPage`/
 * `handleImport`/`handleSave`) clears its own error to `null` as its very first statement before
 * its request even starts, so a SECOND failure -- even with the identical message -- always
 * un-mounts this component first (the conditional render below sees `null`) and mounts a fresh
 * instance for the new message; mounting itself is the only signal this needs, verified directly
 * (`ftf_ux06.spec.ts`'s "a second failure with the identical message re-focuses the alert" test
 * fails if this `useEffect` depended on `message` and the two failures compared unequal by
 * reference instead of by mount, and passes here precisely because remounting is what the real
 * control flow actually does, not an assumption). */
function FocusableAlert({ message, testId }: { message: string; testId: string }) {
  const ref = useRef<HTMLParagraphElement>(null);
  useEffect(() => {
    // FTF-UX07 PR B (F1): never pull focus out of a field the user moved into while a slow request
    // ran -- the alert is still announced (role=alert). From a button (the trigger, or a
    // synchronous validation) or from <body> it takes focus as before.
    // The action's own area: the list, import or edit region the alert belongs to.
    const scope = ref.current?.parentElement?.closest("[aria-busy], form") ?? null;
    if (mayTakeFocus(scope)) ref.current?.focus();
  }, []);
  return (
    <p
      ref={ref}
      tabIndex={-1}
      role="alert"
      data-testid={testId}
      style={{ overflowWrap: "anywhere" }}
    >
      {message}
    </p>
  );
}

export function EvaluationCaseEditorImport({
  apiBaseUrl,
  organizationId,
  projectId,
  suiteId,
  locale = "en",
}: EvaluationCaseEditorImportProps) {
  const lang = resolveLocale(locale);
  const dir = dirFor(lang);
  const idPrefix = useId();

  const [cases, setCases] = useState<EvaluationCase[] | null>(null);
  const [nextAfter, setNextAfter] = useState<string | null>(null);
  const [restricted, setRestricted] = useState(false);
  const [listError, setListError] = useState<string | null>(null);
  const [listRecovery, setListRecovery] = useState<RecoveryKey>("recoverList");
  const [listLoading, setListLoading] = useState(false);
  const importTextRef = useRef<HTMLTextAreaElement>(null);

  const [importText, setImportText] = useState("");
  const [importing, setImporting] = useState(false);
  const [importError, setImportError] = useState<string | null>(null);
  const [importRecovery, setImportRecovery] = useState<RecoveryKey>("recoverImport");
  const [importFieldErrors, setImportFieldErrors] = useState<FieldError[]>([]);
  /** The exact rows last sent, kept so a returned field error can name that row's own case_key
   * (per-component H9: a visual link back to the pasted row, not just an index). */
  const [importRows, setImportRows] = useState<Record<string, unknown>[]>([]);
  const [notice, setNotice] = useState<ReactNode>(null);

  const [editing, setEditing] = useState<EvaluationCase | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [saving, setSaving] = useState(false);
  const [editError, setEditError] = useState<string | null>(null);
  /** A save answered 403 final_suite_content_restricted: the form is gone, this alert stays. */
  const [restrictedSave, setRestrictedSave] = useState<string | null>(null);
  const [saveSubmitCount, setSaveSubmitCount] = useState(0);
  const [editRecovery, setEditRecovery] = useState<RecoveryKey>("recoverSave");
  const [editFieldErrors, setEditFieldErrors] = useState<FieldError[]>([]);
  /** on-blur validation for the three JSON fields, independent of (and before) submit-time checks. */
  const [jsonBlurErrors, setJsonBlurErrors] = useState<Record<string, string>>({});

  const listUrl = casesUrl(apiBaseUrl, organizationId, projectId, suiteId);
  // FTF-UX07: Load, Load more, Import and Save stay focusable while busy; focus moves to the new
  // content or outcome when they settle (failures focus their own alert); one polite announcer says
  // start (after 1 s) and the result.
  const rootRef = useRef<HTMLElement>(null);
  const focusNext = useFocusNext();
  const announcer = useRequestAnnouncer("cases-status");
  const find = (selector: string) => rootRef.current?.querySelector<HTMLElement>(selector) ?? null;

  /** FTF-UX06 round 2 (WRONG-RECOVERY-STEPS, L2 return): the recovery step named alongside each
   * error must fit what actually failed -- a 403 is never fixed by repeating the request, and a
   * transport/shape failure (a non-JSON response, or the request never reaching the server) is
   * never a field problem. Each call site names its own `recoveryKey`; the default is the
   * operation's own normal "fix and retry" phrasing. */
  function raiseListError(message: string, recoveryKey: RecoveryKey = "recoverList") {
    setListError(message);
    setListRecovery(recoveryKey);
  }
  function raiseImportError(message: string, recoveryKey: RecoveryKey = "recoverImport") {
    setImportError(message);
    setImportRecovery(recoveryKey);
  }
  function raiseEditError(message: string, recoveryKey: RecoveryKey = "recoverSave") {
    setEditError(message);
    setEditRecovery(recoveryKey);
  }

  function restrictContent() {
    setRestricted(true);
    setCases(null);
    setNextAfter(null);
    setEditing(null);
  }

  async function loadPage(after: string | null) {
    setListError(null);
    setRestrictedSave(null);
    setListLoading(true);
    // Pending (role=status) says the start phrase after 1 s; the announcer says the result.
    announcer.start();
    let loaded: { count: number; firstNew: string | null } | null = null;
    const query = after === null ? "" : `?after=${encodeURIComponent(after)}`;
    try {
      const response = await fetch(`${listUrl}${query}`, {
        method: "GET",
        credentials: "include",
      });
      if (!response.ok) {
        const failure = await readFailure(response, locale);
        if (failure.restricted) restrictContent();
        // A list retry is "Press Load cases again" even for a 5xx; only access failures differ.
        raiseListError(
          failure.message,
          failure.recovery === null || failure.recovery === "recoverRetry"
            ? "recoverList"
            : failure.recovery,
        );
        return;
      }
      let body: unknown;
      try {
        body = await response.json();
      } catch {
        // FTF-UX06 round 2 (NOT-BILINGUAL): a non-JSON 200 must never surface the browser's own
        // untranslated JSON-parser message; it is the same "malformed" case as a wrong shape.
        raiseListError(t0602("errMalformedListing", locale));
        return;
      }
      if (
        !isRecord(body) ||
        !Array.isArray(body.items) ||
        !body.items.every(isCase) ||
        !(body.next_after === null || typeof body.next_after === "string")
      ) {
        raiseListError(t0602("errMalformedListing", locale));
        return;
      }
      setRestricted(false);
      setCases((previous) =>
        after === null
          ? (body.items as EvaluationCase[])
          : [...(previous ?? []), ...(body.items as EvaluationCase[])],
      );
      setNextAfter(body.next_after as string | null);
      const items = body.items as EvaluationCase[];
      loaded = { count: items.length, firstNew: items[0]?.id ?? null };
    } catch (caught) {
      raiseListError(networkFailure(caught, locale).message);
    } finally {
      setListLoading(false);
      const done = loaded;
      announcer.finish(
        done
          ? t0602(after === null ? "casesResult" : "moreCasesResult", locale, { count: done.count })
          : null,
      );
      focusNext(() =>
        done
          ? after !== null && done.firstNew
            ? find(`[data-testid="case-row-${done.firstNew}"]`)
            : find('[data-testid="case-list"]')
          : find('[data-testid="list-error"]'),
      );
    }
  }

  function handleFile(file: File | undefined) {
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => setImportText(typeof reader.result === "string" ? reader.result : "");
    reader.onerror = () => raiseImportError(t0602("fileReadError", locale));
    reader.readAsText(file);
  }

  async function handleImport() {
    setImportError(null);
    setImportFieldErrors([]);
    setNotice(null);
    const parsed = parseImportText(importText, locale);
    if ("error" in parsed) {
      raiseImportError(parsed.error);
      return;
    }
    const unsafe = nonIndependentCriticalRows(parsed.cases);
    if (unsafe.length > 0) {
      raiseImportError(
        t0602("criticalBlockedImport", locale, {
          rows: unsafe.map((index) => index + 1).join(", "),
        }),
      );
      return;
    }
    setImporting(true);
    setImportRows(parsed.cases);
    // Pending (role=status) says the start phrase after 1 s; the announcer says the result.
    announcer.start();
    let imported: number | null = null;
    try {
      const response = await fetch(listUrl, {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ cases: parsed.cases }),
      });
      if (!response.ok) {
        const failure = await readFailure(response, locale);
        if (failure.restricted) restrictContent();
        raiseImportError(failure.message, failure.recovery ?? "recoverImport");
        setImportFieldErrors(failure.fieldErrors);
        return;
      }
      let body: unknown;
      try {
        body = await response.json();
      } catch {
        // A malformed SERVER response is never fixed by editing the pasted file/text.
        raiseImportError(t0602("errMalformedImport", locale), "recoverRetry");
        return;
      }
      if (!isRecord(body) || !Array.isArray(body.items) || !body.items.every(isCase)) {
        raiseImportError(t0602("errMalformedImport", locale), "recoverRetry");
        return;
      }
      const createdItems = body.items as EvaluationCase[];
      setImportText("");
      setNotice(
        t0602("noticeImported", locale, {
          count: createdItems.length,
          plural: createdItems.length === 1 ? "" : "s",
        }),
      );
      setCases((previous) =>
        previous === null
          ? previous
          : [...previous, ...createdItems].sort((a, b) => (a.case_key < b.case_key ? -1 : 1)),
      );
      imported = createdItems.length;
    } catch (caught) {
      // Nothing is shown as imported unless the route genuinely answered 201. A transport
      // failure is never fixed by editing the pasted file/text.
      raiseImportError(networkFailure(caught, locale).message, "recoverRetry");
    } finally {
      setImporting(false);
      const count = imported;
      announcer.finish(count === null ? null : t0602("importedResult", locale, { count }));
      focusNext(() =>
        find(count === null ? '[data-testid="import-error"]' : '[data-testid="notice"]'),
      );
    }
  }

  function startEdit(item: EvaluationCase) {
    setEditing(item);
    setDraft(draftFrom(item));
    setEditError(null);
    setEditFieldErrors([]);
    setJsonBlurErrors({});
    setNotice(null);
  }

  function updateDraft(change: Partial<Draft>) {
    setDraft((previous) => (previous === null ? previous : { ...previous, ...change }));
  }

  /** H5: validate a JSON field as soon as it loses focus, not only at submit time. */
  function blurJsonField(
    key: "input_json" | "expected_json" | "grader_config_json",
    value: string,
  ) {
    const valid = parseObjectField(value) !== null;
    setJsonBlurErrors((previous) => {
      if (valid) {
        if (!(key in previous)) return previous;
        const next = { ...previous };
        delete next[key];
        return next;
      }
      return { ...previous, [key]: t0602("jsonInlineInvalid", locale) };
    });
  }

  async function handleSave() {
    if (editing === null || draft === null) return;
    setEditError(null);
    setRestrictedSave(null);
    setEditFieldErrors([]);
    const built = buildPatch(editing, draft, locale);
    if ("error" in built) {
      raiseEditError(built.error);
      return;
    }
    if (Object.keys(built.patch).length === 0) {
      raiseEditError(t0602("nothingChanged", locale));
      return;
    }
    const effectiveCritical = (built.patch.critical ?? editing.critical) === true;
    const effectiveGrader = String(built.patch.grader_type ?? editing.grader_type);
    if (effectiveCritical && !INDEPENDENT_CRITICAL_GRADERS.includes(effectiveGrader)) {
      raiseEditError(t0602("criticalBlockedEdit", locale));
      return;
    }
    setSaving(true);
    // Pending (role=status) says the start phrase after 1 s; the announcer says the result.
    announcer.start();
    let saved = false;
    try {
      const response = await fetch(
        caseUrl(apiBaseUrl, organizationId, projectId, suiteId, editing.id),
        {
          method: "PATCH",
          credentials: "include",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(built.patch),
        },
      );
      if (!response.ok) {
        const failure = await readFailure(response, locale);
        if (failure.restricted) restrictContent();
        if (failure.restricted) {
          // The form unmounts with the content (restrictContent), so the error is announced
          // outside it, on a stable element that takes focus.
          setRestrictedSave(
            `${failure.message} ${t0602("restrictedSaveNotice", locale)} ${t0602("recoverRestricted", locale)}`,
          );
        } else {
          raiseEditError(failure.message, failure.recovery ?? "recoverSave");
        }
        setEditFieldErrors(failure.fieldErrors);
        setSaveSubmitCount((n) => n + 1);
        return;
      }
      let body: unknown;
      try {
        body = await response.json();
      } catch {
        // A malformed SERVER response is never a problem with a field the user filled in.
        raiseEditError(t0602("errMalformedSave", locale), "recoverRetry");
        return;
      }
      if (!isCase(body)) {
        raiseEditError(t0602("errMalformedSave", locale), "recoverRetry");
        return;
      }
      setCases((previous) =>
        previous === null ? previous : previous.map((item) => (item.id === body.id ? body : item)),
      );
      setEditing(body);
      setDraft(draftFrom(body));
      setNotice(withBdi("noticeSaved", locale, "key", body.case_key));
      saved = true;
    } catch (caught) {
      // A transport failure (the request never reached the server) is never a field problem.
      raiseEditError(networkFailure(caught, locale).message, "recoverRetry");
    } finally {
      setSaving(false);
      announcer.finish(saved ? t0602("savedResult", locale) : null);
      focusNext(() =>
        saved
          ? find('[data-testid="notice"]')
          : (find('[data-testid="edit-error"]') ?? find('[data-testid="restricted-save-error"]')),
      );
    }
  }

  function renderFieldErrors(
    errors: FieldError[],
    testId: string,
    rows: Record<string, unknown>[],
  ) {
    if (errors.length === 0) return null;
    return (
      <ul data-testid={testId} id={`${idPrefix}-${testId}`}>
        {errors.map((entry, position) => {
          const caseKey =
            entry.index !== null && typeof rows[entry.index]?.case_key === "string"
              ? (rows[entry.index]!.case_key as string)
              : null;
          return (
            <li
              key={position}
              id={`${idPrefix}-${testId}-item-${position}`}
              style={{ overflowWrap: "anywhere" }}
            >
              {rowOrRequest(entry.index, locale)}
              {entry.field === null ? "" : ` / ${fieldDisplay(entry.field, locale)}`}:{" "}
              {codeDisplay(entry.code, locale)}
              {caseKey ? withBdi("rowHint", locale, "key", caseKey) : null}
            </li>
          );
        })}
      </ul>
    );
  }

  /** editFieldErrors grouped by the exact field name, so each input can be described by its own
   * error (X3) in addition to the flat `edit-field-errors` list kept for the certified suite. */
  const editErrorsByField: Record<string, string[]> = {};
  for (const e of editFieldErrors) {
    const key = e.field ?? "__request__";
    (editErrorsByField[key] ??= []).push(e.code);
  }

  const SUMMARY_FIELD_ID: Record<string, string> = {
    category: "field-category",
    severity: "field-severity",
    critical: "field-critical",
    language: "field-language",
    group_key: "field-group-key",
    grader_type: "field-grader-type",
    input_json: "field-input-json",
    expected_json: "field-expected-json",
    grader_config_json: "field-grader-config-json",
    weight: "field-weight",
  };
  /** Field errors that name a field on this form become ErrorSummary links (NN/g H9). */
  const summaryItems = editFieldErrors.flatMap((e) =>
    e.field !== null && SUMMARY_FIELD_ID[e.field]
      ? [
          {
            fieldId: `${idPrefix}-${SUMMARY_FIELD_ID[e.field]}`,
            message: `${fieldDisplay(e.field, locale)}: ${codeDisplay(e.code, locale)}`,
          },
        ]
      : [],
  );

  function fieldError(name: string): string | undefined {
    const codes = editErrorsByField[name];
    return codes && codes.length > 0
      ? codes.map((code) => codeDisplay(code, locale)).join(", ")
      : undefined;
  }

  /** Label + input wrapper replicating `ui/Field`'s own id/helper/error/aria-describedby
   * mechanism for the inputs `Field` cannot render (`<select>`, `<textarea>`) -- see the module
   * docstring's X1 disclosure. */
  function describedBy(...ids: (string | undefined)[]): string | undefined {
    return ids.filter(Boolean).join(" ") || undefined;
  }

  return (
    <section
      ref={rootRef}
      aria-label={t0602("heading", locale)}
      lang={lang}
      dir={dir}
      style={{ overflowWrap: "anywhere" }}
    >
      <h2>{t0602("heading", locale)}</h2>
      {announcer.region}

      <div aria-busy={listLoading}>
        <Button data-testid="load-cases-button" onClick={() => loadPage(null)} busy={listLoading}>
          {t0602("loadButton", locale)}
        </Button>
        {listLoading ? <Pending label={t0602("loadingCases", locale)} locale={lang} /> : null}
        {listError ? (
          <FocusableAlert
            message={`${listError} ${recoveryText(listRecovery, locale)}`.trim()}
            testId="list-error"
          />
        ) : null}
        {restricted ? (
          <p data-testid="restricted-notice">{t0602("restrictedNotice", locale)}</p>
        ) : null}
        {restrictedSave ? (
          <FocusableAlert message={restrictedSave} testId="restricted-save-error" />
        ) : null}
        {cases !== null ? (
          cases.length === 0 ? (
            <div data-testid="case-list" tabIndex={-1}>
              <EmptyState
                title={t0602("emptyTitle", locale)}
                why={t0602("emptyWhy", locale)}
                action={
                  <Button
                    data-testid="empty-state-import-action"
                    onClick={() => importTextRef.current?.focus()}
                  >
                    {t0602("emptyAction", locale)}
                  </Button>
                }
              />
            </div>
          ) : (
            <ul data-testid="case-list" tabIndex={-1}>
              {cases.map((item) => (
                <li
                  key={item.id}
                  data-testid={`case-row-${item.id}`}
                  tabIndex={-1}
                  style={{ overflowWrap: "anywhere" }}
                >
                  <span data-testid={`case-key-${item.id}`}>
                    <bdi>{item.case_key}</bdi>
                  </span>{" "}
                  <span>
                    <bdi>{item.category}</bdi>
                  </span>{" "}
                  <span>{severityDisplay(item.severity, locale)}</span>
                  {item.critical ? <strong> {t0602("criticalTag", locale)}</strong> : null}{" "}
                  <span>{item.language}</span>{" "}
                  <span>
                    {t0602("groupPrefix", locale)} <bdi>{item.group_key}</bdi>
                  </span>{" "}
                  <span>{item.grader_type}</span>{" "}
                  <Button data-testid={`edit-case-${item.id}`} onClick={() => startEdit(item)}>
                    {t0602("editButton", locale)}
                  </Button>
                </li>
              ))}
            </ul>
          )
        ) : null}
        {nextAfter !== null ? (
          <Button
            data-testid="load-more-button"
            onClick={() => loadPage(nextAfter)}
            busy={listLoading}
          >
            {t0602("loadMoreButton", locale)}
          </Button>
        ) : null}
      </div>

      <div aria-busy={importing}>
        <h3>{t0602("importHeading", locale)}</h3>
        <p id={`${idPrefix}-import-help`}>
          {t0602("importHelp", locale, { max: MAX_IMPORT_CASES })}
        </p>
        <label style={{ display: "block", maxInlineSize: "100%" }}>
          {t0602("importFileLabel", locale)}
          <input
            style={{ maxInlineSize: "100%" }}
            type="file"
            accept=".json,.jsonl,application/json"
            data-testid="import-file"
            onChange={(event) => handleFile(event.target.files?.[0])}
          />
        </label>
        <label>
          {t0602("importTextLabel", locale)}
          <textarea
            ref={importTextRef}
            data-testid="import-text"
            aria-label={t0602("importTextLabel", locale)}
            aria-describedby={describedBy(
              `${idPrefix}-import-help`,
              importFieldErrors.length > 0 ? `${idPrefix}-import-field-errors` : undefined,
            )}
            value={importText}
            onChange={(event) => setImportText(event.target.value)}
          />
        </label>
        <Button data-testid="import-button" busy={importing} onClick={handleImport}>
          {t0602("importButton", locale)}
        </Button>
        {importing ? <Pending label={t0602("importingCases", locale)} locale={lang} /> : null}
        {importError ? (
          <FocusableAlert
            message={`${importError} ${recoveryText(importRecovery, locale)}`.trim()}
            testId="import-error"
          />
        ) : null}
        {renderFieldErrors(importFieldErrors, "import-field-errors", importRows)}
        {notice ? (
          <p role="status" data-testid="notice" tabIndex={-1}>
            {notice}
          </p>
        ) : null}
      </div>

      {editing !== null && draft !== null ? (
        <form
          data-testid="case-form"
          aria-busy={saving}
          onSubmit={(event) => {
            event.preventDefault();
            handleSave();
          }}
        >
          <h3 style={{ overflowWrap: "anywhere" }}>
            {t0602("editHeading", locale)}{" "}
            <span data-testid="edit-case-key">
              <bdi>{editing.case_key}</bdi>
            </span>
          </h3>
          <Field
            id={`${idPrefix}-field-category`}
            data-testid="field-category"
            label={t0602("fieldCategory", locale)}
            requirement="required"
            locale={lang}
            value={draft.category}
            onChange={(event) => updateDraft({ category: event.target.value })}
            error={fieldError("category")}
          />
          <label htmlFor={`${idPrefix}-field-severity`}>
            {t0602("fieldSeverity", locale)}
            <select
              id={`${idPrefix}-field-severity`}
              data-testid="field-severity"
              value={draft.severity}
              onChange={(event) => updateDraft({ severity: event.target.value })}
              aria-describedby={describedBy(
                fieldError("severity") ? `${idPrefix}-field-severity-error` : undefined,
              )}
            >
              {SEVERITIES.map((severity) => (
                <option key={severity} value={severity}>
                  {severityDisplay(severity, locale)}
                </option>
              ))}
            </select>
          </label>
          {fieldError("severity") ? (
            <div id={`${idPrefix}-field-severity-error`} role="alert">
              {fieldError("severity")}
            </div>
          ) : null}
          <label htmlFor={`${idPrefix}-field-critical`}>
            {t0602("fieldCritical", locale)}
            <input
              type="checkbox"
              id={`${idPrefix}-field-critical`}
              data-testid="field-critical"
              checked={draft.critical}
              onChange={(event) => updateDraft({ critical: event.target.checked })}
              aria-describedby={describedBy(
                fieldError("critical") ? `${idPrefix}-field-critical-error` : undefined,
              )}
            />
          </label>
          {fieldError("critical") ? (
            <div id={`${idPrefix}-field-critical-error`} role="alert">
              {fieldError("critical")}
            </div>
          ) : null}
          <Field
            id={`${idPrefix}-field-language`}
            data-testid="field-language"
            label={t0602("fieldLanguage", locale)}
            requirement="required"
            locale={lang}
            value={draft.language}
            onChange={(event) => updateDraft({ language: event.target.value })}
            error={fieldError("language")}
          />
          <Field
            id={`${idPrefix}-field-group-key`}
            data-testid="field-group-key"
            label={t0602("fieldGroupKey", locale)}
            requirement="required"
            locale={lang}
            value={draft.group_key}
            onChange={(event) => updateDraft({ group_key: event.target.value })}
            error={fieldError("group_key")}
          />
          <label htmlFor={`${idPrefix}-field-grader-type`}>
            {t0602("fieldGrader", locale)}
            <select
              id={`${idPrefix}-field-grader-type`}
              data-testid="field-grader-type"
              value={draft.grader_type}
              onChange={(event) => updateDraft({ grader_type: event.target.value })}
              aria-describedby={describedBy(
                fieldError("grader_type") ? `${idPrefix}-field-grader-type-error` : undefined,
              )}
            >
              {GRADER_TYPES.map((grader) => (
                <option key={grader} value={grader}>
                  {grader}
                </option>
              ))}
            </select>
          </label>
          {fieldError("grader_type") ? (
            <div id={`${idPrefix}-field-grader-type-error`} role="alert">
              {fieldError("grader_type")}
            </div>
          ) : null}
          <label htmlFor={`${idPrefix}-field-input-json`}>
            {t0602("fieldInputJson", locale)}
            <textarea
              id={`${idPrefix}-field-input-json`}
              data-testid="field-input-json"
              value={draft.input_json}
              onChange={(event) => updateDraft({ input_json: event.target.value })}
              onBlur={(event) => blurJsonField("input_json", event.target.value)}
              aria-describedby={describedBy(
                `${idPrefix}-field-input-json-hint`,
                jsonBlurErrors.input_json ? `${idPrefix}-field-input-json-blur-error` : undefined,
                fieldError("input_json") ? `${idPrefix}-field-input-json-error` : undefined,
              )}
            />
          </label>
          <div id={`${idPrefix}-field-input-json-hint`} data-testid="field-input-json-hint">
            {t0602("jsonHint", locale)}
          </div>
          {jsonBlurErrors.input_json ? (
            <div
              id={`${idPrefix}-field-input-json-blur-error`}
              role="alert"
              data-testid="field-input-json-blur-error"
            >
              {jsonBlurErrors.input_json}
            </div>
          ) : null}
          {fieldError("input_json") ? (
            <div id={`${idPrefix}-field-input-json-error`} role="alert">
              {fieldError("input_json")}
            </div>
          ) : null}
          <label htmlFor={`${idPrefix}-field-expected-json`}>
            {t0602("fieldExpectedJson", locale)}
            <textarea
              id={`${idPrefix}-field-expected-json`}
              data-testid="field-expected-json"
              value={draft.expected_json}
              onChange={(event) => updateDraft({ expected_json: event.target.value })}
              onBlur={(event) => blurJsonField("expected_json", event.target.value)}
              aria-describedby={describedBy(
                `${idPrefix}-field-expected-json-hint`,
                jsonBlurErrors.expected_json
                  ? `${idPrefix}-field-expected-json-blur-error`
                  : undefined,
                fieldError("expected_json") ? `${idPrefix}-field-expected-json-error` : undefined,
              )}
            />
          </label>
          <div id={`${idPrefix}-field-expected-json-hint`} data-testid="field-expected-json-hint">
            {t0602("jsonHint", locale)}
          </div>
          {jsonBlurErrors.expected_json ? (
            <div
              id={`${idPrefix}-field-expected-json-blur-error`}
              role="alert"
              data-testid="field-expected-json-blur-error"
            >
              {jsonBlurErrors.expected_json}
            </div>
          ) : null}
          {fieldError("expected_json") ? (
            <div id={`${idPrefix}-field-expected-json-error`} role="alert">
              {fieldError("expected_json")}
            </div>
          ) : null}
          <label htmlFor={`${idPrefix}-field-grader-config-json`}>
            {t0602("fieldGraderConfigJson", locale)}
            <textarea
              id={`${idPrefix}-field-grader-config-json`}
              data-testid="field-grader-config-json"
              value={draft.grader_config_json}
              onChange={(event) => updateDraft({ grader_config_json: event.target.value })}
              onBlur={(event) => blurJsonField("grader_config_json", event.target.value)}
              aria-describedby={describedBy(
                `${idPrefix}-field-grader-config-json-hint`,
                jsonBlurErrors.grader_config_json
                  ? `${idPrefix}-field-grader-config-json-blur-error`
                  : undefined,
                fieldError("grader_config_json")
                  ? `${idPrefix}-field-grader-config-json-error`
                  : undefined,
              )}
            />
          </label>
          <div
            id={`${idPrefix}-field-grader-config-json-hint`}
            data-testid="field-grader-config-json-hint"
          >
            {t0602("jsonHint", locale)}
          </div>
          {jsonBlurErrors.grader_config_json ? (
            <div
              id={`${idPrefix}-field-grader-config-json-blur-error`}
              role="alert"
              data-testid="field-grader-config-json-blur-error"
            >
              {jsonBlurErrors.grader_config_json}
            </div>
          ) : null}
          {fieldError("grader_config_json") ? (
            <div id={`${idPrefix}-field-grader-config-json-error`} role="alert">
              {fieldError("grader_config_json")}
            </div>
          ) : null}
          <Field
            id={`${idPrefix}-field-weight`}
            data-testid="field-weight"
            label={t0602("fieldWeight", locale)}
            requirement="required"
            locale={lang}
            value={draft.weight}
            onChange={(event) => updateDraft({ weight: event.target.value })}
            error={fieldError("weight")}
          />
          <Button variant="primary" data-testid="save-case-button" busy={saving} type="submit">
            {t0602("saveButton", locale)}
          </Button>
          {saving ? <Pending label={t0602("savingCase", locale)} locale={lang} /> : null}
          {editError ? (
            <FocusableAlert
              message={`${editError} ${recoveryText(editRecovery, locale)}`.trim()}
              testId="edit-error"
            />
          ) : null}
          <ErrorSummary
            errors={summaryItems}
            title={t0602("summaryTitle", locale)}
            locale={lang}
            submitCount={saveSubmitCount}
          />
          {renderFieldErrors(editFieldErrors, "edit-field-errors", [])}
        </form>
      ) : null}
    </section>
  );
}
