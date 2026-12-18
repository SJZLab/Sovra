/**
 * Dataset issue resolution UI (FTF-0516, Sections 6.10, 6.12, 6.24, 7A.10, 8.1 steps 16-18, 8.2, 9).
 *
 * Consumes only the frozen FTF-0516-P1 routes in `packages/contracts/openapi/05-interface.yaml`,
 * all under `.../organizations/{org}/projects/{project}/datasets/{dataset}`:
 *
 *   GET  quality-report       the latest report (counts, blocking flags, residual-risk disclosure)
 *   GET  issues               issues of the latest report, ordered by issue_id, `after` paging
 *   GET  issue-resolutions    the most recent decisions, with before/after evidence digests
 *   POST resolve-issue        one decision per issue: exclude | correct | new_version | waive
 *
 * Acceptance ("UI resolves record issue via exclusion/correction/new version with before/after
 * evidence and audit"): a decision is sent with the report id and resolution version the server
 * returned and, per issue, the `evidence_sha256` the server returned as
 * `expected_before_evidence_sha256`, so a stale view is refused by the server (409), never
 * overwritten. The before/after evidence digests, actor and role shown for a decision are the
 * server's own `DatasetIssueResolution` fields; nothing is inferred client-side. A successful
 * decision is shown only after the response parses strictly AND echoes the report, the issue and
 * the action that were sent.
 *
 * Negative acceptance ("Cannot edit locked data in place or mark a detector false positive without
 * recorded authorized rationale"): there is no control that edits a record, a dataset or a locked
 * version in place -- `correct` and `new_version` name a SUCCESSOR dataset id that the server
 * itself validates. Every action, `waive` (the false-positive decision) included, requires a
 * non-blank rationale of 1..2000 characters after trimming before the request is even sent, and
 * `waive` is offered only for a warning (never a blocking issue or a detector failure). Whether the
 * principal may waive is the route's role gate (403 `waive_not_permitted` is surfaced as an error);
 * a control here never authorizes the effect.
 *
 * Law 17: 400/403/404/409/413/5xx and network failure are each an error message, never a success.
 * Identity: every displayed result and every enabled action is tied to the exact
 * api/org/project/dataset requested; on any change the screen is cleared before the next commit and
 * in-flight responses are ignored. The idempotency key is reused only for a retry of an
 * identical request that did not conclude.
 *
 * Scope disclosed, not hidden (same precedent as the other dataset-factory components): no Next.js
 * `app/` page tree yet (FTF-H029), so this is DOM-tested (Vitest + React Testing Library + jsdom,
 * mocked `fetch`) and UNWIRED to a page.
 */

import { Fragment, useEffect, useRef, useState, type ReactNode } from "react";

import {
  Button,
  EmptyState,
  rbacText,
  isServerFailure,
  serverFailureText,
  useFocusNext,
  useRequestAnnouncer,
} from "../ui";
import { dirFor, resolveLocale, type Locale } from "../ui/phrases";
import { error0516, t0516, vocab0516, type M0516Key } from "./strings_0516";

export type IssueAction = "exclude" | "correct" | "new_version" | "waive";
export type IssueSeverity = "blocking" | "warning";
export type IssueState = "open" | "resolved" | "waived";

export interface DatasetIssueResolution {
  id: string;
  quality_report_id: string;
  issue_id: string;
  action: IssueAction;
  engine_decision: "resolved" | "waived";
  excluded_batch_positions: number[];
  successor_dataset_id: string | null;
  before_evidence_sha256: string;
  after_evidence_sha256: string | null;
  reason: string;
  actor_id: string;
  actor_role: "ml_engineer" | "workspace_admin" | "organization_admin";
  resolution_version_after: number;
  created_at: string;
}

export interface DatasetQualityIssue {
  issue_id: string;
  report_id: string;
  detector: string;
  category: string;
  severity: IssueSeverity;
  reason_code: string;
  message_sha256: string;
  batch_positions: number[];
  record_indices: Array<number | null>;
  evidence_digest: string | null;
  is_detector_failure: boolean;
  evidence_sha256: string;
  state: IssueState;
  resolution: DatasetIssueResolution | null;
}

export interface DatasetQualityReport {
  id: string;
  dataset_id: string;
  dataset_version: number;
  dataset_sha256: string;
  report_seq: number;
  report_sha256: string;
  detector_versions: Record<string, string>;
  detectors_reported: string[];
  issue_count: number;
  blocking_count: number;
  warning_count: number;
  resolution_version: number;
  is_clean: boolean;
  blocks_split: boolean;
  blocks_training: boolean;
  residual_risk_disclosure: string;
  created_at: string;
  updated_at: string;
}

export interface DatasetIssueResolutionUIProps {
  apiBaseUrl: string;
  organizationId: string;
  projectId: string;
  datasetId: string;
  /** FTF-0516-F1: "ar" renders the screen in Arabic, right to left; English is the default. */
  locale?: Locale;
}

const REASON_MAX = 2000;
const PAGE_SIZE = 50;
// FTF-0516-F1: native buttons meet the 24 px target size (WCAG 2.5.8; --target-min in tokens.css).
const TARGET = { minBlockSize: "var(--target-min)", minInlineSize: "var(--target-min)" } as const;
const SHA256 = /^[0-9a-f]{64}$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const DATE_TIME = /^\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d+)?([Zz]|[+-]\d{2}:\d{2})$/;
const ACTIONS: IssueAction[] = ["exclude", "correct", "new_version", "waive"];
const ROLES = ["ml_engineer", "workspace_admin", "organization_admin"];

function trimBase(apiBaseUrl: string): string {
  return apiBaseUrl.replace(/\/$/, "");
}

function datasetBase(
  apiBaseUrl: string,
  organizationId: string,
  projectId: string,
  datasetId: string,
): string {
  return (
    `${trimBase(apiBaseUrl)}/api/v1/organizations/${encodeURIComponent(organizationId)}` +
    `/projects/${encodeURIComponent(projectId)}/datasets/${encodeURIComponent(datasetId)}`
  );
}

export function qualityReportUrl(base: string): string {
  return `${base}/quality-report`;
}
export function issuesUrl(base: string, after: string | null): string {
  return `${base}/issues?limit=${PAGE_SIZE}${after ? `&after=${encodeURIComponent(after)}` : ""}`;
}
export function resolutionsUrl(base: string): string {
  return `${base}/issue-resolutions?limit=${PAGE_SIZE}`;
}
export function resolveUrl(base: string): string {
  return `${base}/resolve-issue`;
}

/**
 * An error as the screen shows it, resolved to text only when rendered (so it follows the locale):
 * a server code (known: its message; unknown: the localized "unexpected answer" with the code once,
 * in <bdi>), or one of the screen's own messages.
 */
// `cause` (network errors only): what kind of failure it was, said in words in both languages --
// never the browser's or the JSON parser's own text (FTF-0516-F2 r1: English as well as Arabic).
type ErrorView =
  // FTF-LOOP-2-T-W2: `status` is kept for a server-side failure (5xx), which renders the shared
  // server text rather than the code ("" when the reply carried none).
  | { code: string; status?: number }
  | {
      key: M0516Key;
      vars?: Record<string, string>;
      cause?: "unreachable" | "unreadable" | "unreadable-write" | "other";
    };

async function readErrorDetail(response: Response): Promise<ErrorView> {
  try {
    const body: unknown = await response.json();
    if (isRecord(body) && typeof body.detail === "string") {
      return isServerFailure(response.status)
        ? { code: body.detail, status: response.status }
        : { code: body.detail };
    }
  } catch {
    // fall through to the generic message
  }
  // FTF-LOOP-2-T-W2: a 5xx with no readable code is the shared server text too.
  if (isServerFailure(response.status)) return { code: "", status: response.status };
  return { key: "requestFailed", vars: { status: String(response.status) } };
}

function networkError(caught: unknown, write = false): ErrorView {
  const cause =
    caught instanceof SyntaxError
      ? write
        ? "unreadable-write"
        : "unreadable"
      : caught instanceof TypeError
        ? "unreachable"
        : "other";
  return { key: "networkError", cause };
}

/** `{name}` placeholders filled with nodes (data stays isolated in <bdi> where the caller says). */
function fill(template: string, vars: Record<string, ReactNode>): ReactNode {
  // All plain text (English): one string, exactly the text and DOM shape FTF-0516 was certified with.
  if (Object.values(vars).every((v) => typeof v === "string"))
    return template.replace(/\{(\w+)\}/g, (whole, name: string) =>
      Object.hasOwn(vars, name) ? (vars[name] as string) : whole,
    );
  const out: ReactNode[] = [];
  const re = /\{(\w+)\}/g;
  let last = 0;
  let m: RegExpExecArray | null;
  while ((m = re.exec(template)) !== null) {
    out.push(template.slice(last, m.index));
    out.push(<Fragment key={m.index}>{Object.hasOwn(vars, m[1]!) ? vars[m[1]!] : m[0]}</Fragment>);
    last = re.lastIndex;
  }
  out.push(template.slice(last));
  return <>{out}</>;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === "object" && !Array.isArray(value);
}
function exactKeys(value: Record<string, unknown>, keys: string[]): boolean {
  const own = Object.keys(value);
  return own.length === keys.length && keys.every((key) => key in value);
}
function isStr(value: unknown): value is string {
  return typeof value === "string";
}
function isSha(value: unknown): value is string {
  return typeof value === "string" && SHA256.test(value);
}
function isUuid(value: unknown): value is string {
  return typeof value === "string" && UUID.test(value);
}
function isDateTime(value: unknown): value is string {
  return typeof value === "string" && DATE_TIME.test(value) && !Number.isNaN(Date.parse(value));
}
function isCount(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}
function isIntArray(value: unknown): value is number[] {
  return Array.isArray(value) && value.every(isCount);
}

export function parseResolution(body: unknown): DatasetIssueResolution | null {
  if (!isRecord(body)) return null;
  const keys = [
    "id",
    "quality_report_id",
    "issue_id",
    "action",
    "engine_decision",
    "excluded_batch_positions",
    "successor_dataset_id",
    "before_evidence_sha256",
    "after_evidence_sha256",
    "reason",
    "actor_id",
    "actor_role",
    "resolution_version_after",
    "created_at",
  ];
  if (!exactKeys(body, keys)) return null;
  const ok =
    isUuid(body.id) &&
    isUuid(body.quality_report_id) &&
    isSha(body.issue_id) &&
    isStr(body.action) &&
    (ACTIONS as string[]).includes(body.action) &&
    (body.engine_decision === "resolved" || body.engine_decision === "waived") &&
    isIntArray(body.excluded_batch_positions) &&
    (body.successor_dataset_id === null || isUuid(body.successor_dataset_id)) &&
    isSha(body.before_evidence_sha256) &&
    (body.after_evidence_sha256 === null || isSha(body.after_evidence_sha256)) &&
    isStr(body.reason) &&
    body.reason.trim() !== "" &&
    [...body.reason].length <= REASON_MAX &&
    isStr(body.actor_id) &&
    body.actor_id.trim() !== "" &&
    isStr(body.actor_role) &&
    ROLES.includes(body.actor_role) &&
    typeof body.resolution_version_after === "number" &&
    Number.isSafeInteger(body.resolution_version_after) &&
    body.resolution_version_after >= 1 &&
    isDateTime(body.created_at);
  return ok ? (body as unknown as DatasetIssueResolution) : null;
}

export function parseIssue(body: unknown): DatasetQualityIssue | null {
  if (!isRecord(body)) return null;
  const keys = [
    "issue_id",
    "report_id",
    "detector",
    "category",
    "severity",
    "reason_code",
    "message_sha256",
    "batch_positions",
    "record_indices",
    "evidence_digest",
    "is_detector_failure",
    "evidence_sha256",
    "state",
    "resolution",
  ];
  if (!exactKeys(body, keys)) return null;
  const resolution = body.resolution === null ? null : parseResolution(body.resolution);
  const ok =
    isSha(body.issue_id) &&
    isUuid(body.report_id) &&
    isStr(body.detector) &&
    isStr(body.category) &&
    (body.severity === "blocking" || body.severity === "warning") &&
    isStr(body.reason_code) &&
    /^[a-z][a-z0-9_]*$/.test(body.reason_code) &&
    isSha(body.message_sha256) &&
    isIntArray(body.batch_positions) &&
    Array.isArray(body.record_indices) &&
    body.record_indices.every((v) => v === null || isCount(v)) &&
    (body.evidence_digest === null || isSha(body.evidence_digest)) &&
    typeof body.is_detector_failure === "boolean" &&
    isSha(body.evidence_sha256) &&
    (body.state === "open" || body.state === "resolved" || body.state === "waived") &&
    (body.resolution === null ? true : resolution !== null) &&
    // A decided issue carries its decision; an open one does not.
    (body.state === "open" ? body.resolution === null : body.resolution !== null) &&
    // The nested decision is this issue's own, on this issue's report, and agrees with its state.
    (resolution === null ||
      (resolution.issue_id === body.issue_id &&
        resolution.quality_report_id === body.report_id &&
        resolution.engine_decision === body.state));
  return ok ? ({ ...body, resolution } as unknown as DatasetQualityIssue) : null;
}

export function parseReport(body: unknown): DatasetQualityReport | null {
  if (!isRecord(body)) return null;
  const keys = [
    "id",
    "dataset_id",
    "dataset_version",
    "dataset_sha256",
    "report_seq",
    "report_sha256",
    "detector_versions",
    "detectors_reported",
    "issue_count",
    "blocking_count",
    "warning_count",
    "resolution_version",
    "is_clean",
    "blocks_split",
    "blocks_training",
    "residual_risk_disclosure",
    "created_at",
    "updated_at",
  ];
  if (!exactKeys(body, keys)) return null;
  const versions = body.detector_versions;
  const ok =
    isUuid(body.id) &&
    isUuid(body.dataset_id) &&
    isCount(body.dataset_version) &&
    body.dataset_version >= 1 &&
    isSha(body.dataset_sha256) &&
    isCount(body.report_seq) &&
    body.report_seq >= 1 &&
    isSha(body.report_sha256) &&
    isRecord(versions) &&
    Object.values(versions).every(isStr) &&
    Array.isArray(body.detectors_reported) &&
    body.detectors_reported.every(isStr) &&
    isCount(body.issue_count) &&
    isCount(body.blocking_count) &&
    isCount(body.warning_count) &&
    isCount(body.resolution_version) &&
    typeof body.is_clean === "boolean" &&
    typeof body.blocks_split === "boolean" &&
    typeof body.blocks_training === "boolean" &&
    isStr(body.residual_risk_disclosure) &&
    body.residual_risk_disclosure !== "" &&
    isDateTime(body.created_at) &&
    isDateTime(body.updated_at);
  return ok ? (body as unknown as DatasetQualityReport) : null;
}

function parseIssuePage(
  body: unknown,
): { items: DatasetQualityIssue[]; next: string | null } | null {
  if (!isRecord(body) || !exactKeys(body, ["items", "next_after"]) || !Array.isArray(body.items)) {
    return null;
  }
  if (body.next_after !== null && !isSha(body.next_after)) return null;
  const items: DatasetQualityIssue[] = [];
  for (const raw of body.items) {
    const issue = parseIssue(raw);
    if (issue === null) return null;
    items.push(issue);
  }
  return { items, next: body.next_after as string | null };
}

function parseResolutionPage(body: unknown): DatasetIssueResolution[] | null {
  if (!isRecord(body) || !exactKeys(body, ["items"]) || !Array.isArray(body.items)) return null;
  const items: DatasetIssueResolution[] = [];
  for (const raw of body.items) {
    const item = parseResolution(raw);
    if (item === null) return null;
    items.push(item);
  }
  return items;
}

function parseResolveResponse(body: unknown): {
  quality_report_id: string;
  resolution_version: number;
  replayed: boolean;
  items: DatasetIssueResolution[];
} | null {
  if (
    !isRecord(body) ||
    !exactKeys(body, ["quality_report_id", "resolution_version", "replayed", "items"])
  ) {
    return null;
  }
  const items = Array.isArray(body.items) ? body.items.map(parseResolution) : null;
  if (
    !isUuid(body.quality_report_id) ||
    typeof body.resolution_version !== "number" ||
    !Number.isSafeInteger(body.resolution_version) ||
    body.resolution_version < 1 ||
    typeof body.replayed !== "boolean" ||
    items === null ||
    items.length === 0 ||
    items.some((item) => item === null)
  ) {
    return null;
  }
  return {
    quality_report_id: body.quality_report_id,
    resolution_version: body.resolution_version,
    replayed: body.replayed,
    items: items as DatasetIssueResolution[],
  };
}

/** The rationale as it will be sent: trimmed, 1..2000 characters (code points), never blank. */
export function validReason(reason: string): string | null {
  const trimmed = reason.trim();
  if (trimmed === "") return null;
  return [...trimmed].length <= REASON_MAX ? trimmed : null;
}

/** Why the issue offers no decision at all, or null when it is open and decidable. */
export function undecidableReason(
  issue: DatasetQualityIssue,
  locale: Locale | string = "en",
): string | null {
  if (issue.state !== "open")
    return t0516("alreadyDecided", locale).replace(
      "{state}",
      vocab0516(issue.state, locale) ?? issue.state,
    );
  if (issue.is_detector_failure) return t0516("detectorFailure", locale);
  return null;
}

/** Waive is the false-positive decision: a warning only, never blocking, never a detector failure. */
export function allowedActions(issue: DatasetQualityIssue): IssueAction[] {
  if (undecidableReason(issue) !== null) return [];
  return issue.severity === "warning" ? ACTIONS : ACTIONS.filter((action) => action !== "waive");
}

/** What a decision request asked for; the 2xx response must echo every field of it. */
export interface SentDecision {
  reportId: string;
  expectedVersion: number;
  issueId: string;
  action: IssueAction;
  beforeEvidence: string;
  reason: string;
  positions: number[];
  successor: string | null;
}

/**
 * The single response-binding check: EVERY field sent is compared with the decision returned, and
 * every server-derived field is checked against the action. A hand-picked subset does not close
 * this class (a swapped reason, positions, successor or version would be shown as recorded).
 */
export function decisionMatchesRequest(
  decision: DatasetIssueResolution,
  sent: SentDecision,
): boolean {
  const waive = sent.action === "waive";
  return (
    decision.quality_report_id === sent.reportId &&
    decision.issue_id === sent.issueId &&
    decision.action === sent.action &&
    decision.before_evidence_sha256 === sent.beforeEvidence &&
    decision.reason === sent.reason &&
    decision.engine_decision === (waive ? "waived" : "resolved") &&
    (waive ? decision.after_evidence_sha256 === null : decision.after_evidence_sha256 !== null) &&
    decision.successor_dataset_id === sent.successor &&
    decision.excluded_batch_positions.length === sent.positions.length &&
    decision.excluded_batch_positions.every((p, i) => p === sent.positions[i]) &&
    decision.resolution_version_after === sent.expectedVersion + 1
  );
}

interface Draft {
  action: IssueAction;
  reason: string;
  positions: number[];
  successor: string;
}

const EMPTY_DRAFT: Draft = { action: "exclude", reason: "", positions: [], successor: "" };

interface Loaded {
  report: DatasetQualityReport;
  issues: DatasetQualityIssue[];
  next: string | null;
  resolutions: DatasetIssueResolution[];
}

/** Positions as they are sent: strictly increasing whatever the click order (toggling never duplicates). */
function sentPositions(draft: Draft): number[] {
  return [...draft.positions].sort((a, b) => a - b);
}

function newKey(): string {
  return `ftf-0516-${globalThis.crypto.randomUUID()}`;
}

export function DatasetIssueResolutionUI({
  apiBaseUrl,
  organizationId,
  projectId,
  datasetId,
  locale = "en",
}: DatasetIssueResolutionUIProps) {
  const lang = resolveLocale(locale);
  const tr = (key: M0516Key) => t0516(key, lang);
  // Under English every value is shown exactly as before (byte-identical); under Arabic a known
  // vocabulary value gets its label and anything else stays data, isolated in <bdi>.
  const word = (value: string): ReactNode => {
    if (lang === "en") return value;
    const label = vocab0516(value, lang);
    return label === null ? <bdi>{value}</bdi> : label;
  };
  const data = (value: string): ReactNode => (lang === "en" ? value : <bdi>{value}</bdi>);
  const num = (n: number): string =>
    lang === "en" ? String(n) : new Intl.NumberFormat(lang).format(n);
  const shown = (value: unknown): ReactNode =>
    value === null || value === undefined || value === "" ? tr("notRecorded") : data(String(value));
  const renderError = (e: ErrorView): ReactNode => {
    if ("code" in e) {
      const known = e.code ? error0516(e.code, lang) : null;
      if (known !== null) return known;
      // FTF-UX07 (N1): an access refusal names its recovery from the shared map, never "retry".
      const access = e.code ? rbacText(e.code, lang) : null;
      if (access !== null) return access;
      // FTF-LOOP-2-T-W2: a 5xx whose code this screen does not map (or that carries none) is the
      // shared server text and its next step; the screen's own codes are mapped first.
      if (e.status !== undefined) return serverFailureText(e.status, e.code || null, lang);
      // FTF-0516-F2: a code this screen does not know gets a lead sentence, in both languages,
      // with the code once as data (English used to show the bare code).
      return (
        <>
          {tr("unexpectedAnswer").replace(/\.$/, "")} (<bdi>{e.code}</bdi>).
        </>
      );
    }
    // FTF-0516-F2: an unreadable reply is said in words in both languages (never the parser's
    // text); an unreadable decision reply may or may not be recorded.
    if (e.key === "networkError" && e.cause === "unreadable-write")
      return tr("unreadableWriteReply");
    if (e.key === "networkError" && e.cause === "unreadable") return tr("unreadableReply");
    // A network failure says what kind it was (unreachable or unknown) in the page's language.
    if (e.key === "networkError") {
      return fill(tr("networkError"), {
        reason: tr(e.cause === "unreachable" ? "unreachable" : "unknownError"),
      });
    }
    const vars: Record<string, ReactNode> = {};
    for (const [k, v] of Object.entries(e.vars ?? {})) vars[k] = data(v);
    return fill(tr(e.key), vars);
  };
  const identity = JSON.stringify([apiBaseUrl, organizationId, projectId, datasetId]);
  const base = datasetBase(apiBaseUrl, organizationId, projectId, datasetId);
  const [loaded, setLoaded] = useState<Loaded | null>(null);
  const [error, setError] = useState<ErrorView | null>(null);
  const [loading, setLoading] = useState(false);
  // FTF-0516-F2: focus follows each action; one polite announcer says start (after 1 s) and outcome.
  const rootRef = useRef<HTMLElement>(null);
  const focusNext = useFocusNext();
  const announcer = useRequestAnnouncer("issues-status");
  const [selected, setSelected] = useState<string | null>(null);
  const [draft, setDraft] = useState<Draft>(EMPTY_DRAFT);
  const [submitting, setSubmitting] = useState(false);
  const [recorded, setRecorded] = useState<DatasetIssueResolution | null>(null);
  const latestRequest = useRef(0);
  const attempt = useRef<{ body: string; key: string } | null>(null);

  // A different api/org/project/dataset invalidates everything before the next commit (no frame
  // with a stale decision control) and every in-flight response (its request number is stale).
  const [seenIdentity, setSeenIdentity] = useState(identity);
  if (seenIdentity !== identity) {
    setSeenIdentity(identity);
    setLoaded(null);
    setError(null);
    setLoading(false);
    setSelected(null);
    setDraft(EMPTY_DRAFT);
    setSubmitting(false);
    setRecorded(null);
  }
  useEffect(() => {
    latestRequest.current += 1;
    attempt.current = null;
    // A pending "Loading" phrase belongs to the old dataset: cancel it (FTF-0516-F2 r1).
    announcer.finish(null);
  }, [identity]);

  async function fetchJson(
    url: string,
  ): Promise<{ ok: true; body: unknown } | { ok: false; message: ErrorView }> {
    const response = await fetch(url, { method: "GET", credentials: "include" });
    if (!response.ok) return { ok: false, message: await readErrorDetail(response) };
    return { ok: true, body: await response.json() };
  }

  async function load(focusReport = true): Promise<boolean> {
    const request = ++latestRequest.current;
    const stale = () => request !== latestRequest.current;
    setLoading(true);
    setError(null);
    if (focusReport) announcer.start(tr("loading"));
    let outcome: "report" | "error" | null = null;
    let shownCount = 0;
    try {
      const [reportReply, issuesReply, resolutionsReply] = await Promise.all([
        fetchJson(qualityReportUrl(base)),
        fetchJson(issuesUrl(base, null)),
        fetchJson(resolutionsUrl(base)),
      ]);
      if (stale()) return false;
      for (const reply of [reportReply, issuesReply, resolutionsReply]) {
        if (!reply.ok) {
          setLoaded(null);
          setError(reply.message);
          return false;
        }
      }
      if (!reportReply.ok || !issuesReply.ok || !resolutionsReply.ok) return false;
      const report = parseReport(reportReply.body);
      const page = parseIssuePage(issuesReply.body);
      const resolutions = parseResolutionPage(resolutionsReply.body);
      if (report === null || page === null || resolutions === null) {
        setLoaded(null);
        setError({ key: "malformed" });
        return false;
      }
      if (
        report.dataset_id !== datasetId ||
        page.items.some((issue) => issue.report_id !== report.id)
      ) {
        setLoaded(null);
        setError({ key: "qualityMismatch" });
        return false;
      }
      setLoaded({ report, issues: page.items, next: page.next, resolutions });
      shownCount = page.items.length;
      outcome = "report";
      return true;
    } catch (caught) {
      if (!stale()) {
        setLoaded(null);
        setError(networkError(caught));
      }
      return false;
    } finally {
      if (!stale()) {
        setLoading(false);
        // FTF-0516-F2: focus to the loaded report's heading, or to the failure.
        if (outcome === null) outcome = "error";
        if (focusReport || outcome === "error") {
          announcer.finish(
            outcome === "report" ? tr("reportLoaded").replace("{n}", num(shownCount)) : null,
          );
          focusNext(
            () =>
              rootRef.current?.querySelector<HTMLElement>(
                outcome === "report"
                  ? '[data-testid="report-heading"]'
                  : '[data-testid="issues-error"]',
              ) ?? null,
          );
        }
      }
    }
  }

  async function loadMore() {
    if (!loaded || loaded.next === null) return;
    const request = ++latestRequest.current;
    const stale = () => request !== latestRequest.current;
    setLoading(true);
    setError(null);
    announcer.start(tr("loading"));
    let firstNew: string | null = null;
    let added = 0;
    try {
      const reply = await fetchJson(issuesUrl(base, loaded.next));
      if (stale()) return;
      if (!reply.ok) {
        setError(reply.message);
        return;
      }
      const page = parseIssuePage(reply.body);
      if (page === null) {
        setError({ key: "malformed" });
        return;
      }
      if (page.items.some((issue) => issue.report_id !== loaded.report.id)) {
        setError({ key: "qualityMismatch" });
        return;
      }
      setLoaded({ ...loaded, issues: [...loaded.issues, ...page.items], next: page.next });
      firstNew = page.items[0]?.issue_id ?? null;
      added = page.items.length;
    } catch (caught) {
      if (!stale()) setError(networkError(caught));
    } finally {
      if (!stale()) {
        setLoading(false);
        // FTF-0516-F2: focus to the first appended issue (or the failure), and say how many.
        announcer.finish(firstNew ? tr("moreLoaded").replace("{n}", num(added)) : null);
        focusNext(
          () =>
            rootRef.current?.querySelector<HTMLElement>(
              firstNew ? `[data-testid="issue-${firstNew}"]` : '[data-testid="issues-error"]',
            ) ?? null,
        );
      }
    }
  }

  const issue =
    loaded && selected ? (loaded.issues.find((i) => i.issue_id === selected) ?? null) : null;
  const reason = validReason(draft.reason);
  const successorOk = isUuid(draft.successor.trim());
  // The server stores and echoes UUIDs lowercase; send the canonical form so an uppercase-typed
  // successor is not reported as a mismatched response.
  const successorSent = draft.successor.trim().toLowerCase();
  const needsSuccessor = draft.action === "correct" || draft.action === "new_version";
  const problems: string[] = [];
  if (issue) {
    if (!allowedActions(issue).includes(draft.action)) problems.push(tr("actionNotAvailable"));
    if (reason === null) {
      problems.push(
        draft.reason.trim() === ""
          ? tr("rationaleRequired")
          : tr("rationaleTooLong").replace("{max}", num(REASON_MAX)),
      );
    }
    if (draft.action === "exclude" && draft.positions.length === 0) {
      problems.push(tr("selectPosition"));
    }
    if (needsSuccessor && !successorOk) problems.push(tr("successorRequired"));
  }
  // A submit during a reload would supersede it (stuck "Loading..."); decide on settled data only.
  // FTF-0516-F2: `submitting` no longer disables the button (it is `busy`: focusable, inert).
  const canDecide = !!issue && !!loaded && problems.length === 0 && !loading;
  const canSubmit = canDecide && !submitting;

  function buildBody(report: DatasetQualityReport, target: DatasetQualityIssue): string {
    const item: Record<string, unknown> = {
      issue_id: target.issue_id,
      action: draft.action,
      reason: reason as string,
      expected_before_evidence_sha256: target.evidence_sha256,
    };
    if (draft.action === "exclude") {
      item.excluded_batch_positions = sentPositions(draft);
    }
    if (needsSuccessor) item.successor_dataset_id = successorSent;
    return JSON.stringify({
      quality_report_id: report.id,
      expected_resolution_version: report.resolution_version,
      resolutions: [item],
    });
  }

  async function handleSubmit() {
    if (!canSubmit || !loaded || !issue) return;
    const report = loaded.report;
    const sent = issue;
    const sentAction = draft.action;
    const bodyText = buildBody(report, sent);
    const expected: SentDecision = {
      reportId: report.id,
      expectedVersion: report.resolution_version,
      issueId: sent.issue_id,
      action: sentAction,
      beforeEvidence: sent.evidence_sha256,
      reason: reason as string,
      positions: sentAction === "exclude" ? sentPositions(draft) : [],
      successor: needsSuccessor ? successorSent : null,
    };
    // The same key only for a retry of an identical request that did not conclude.
    if (attempt.current === null || attempt.current.body !== bodyText) {
      attempt.current = { body: bodyText, key: newKey() };
    }
    const key = attempt.current.key;
    const request = ++latestRequest.current;
    const stale = () => request !== latestRequest.current;
    setSubmitting(true);
    setError(null);
    setRecorded(null);
    announcer.start(tr("submitting"));
    let settled: "recorded" | "error" = "error";
    try {
      const response = await fetch(resolveUrl(base), {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ...JSON.parse(bodyText), idempotency_key: key }),
      });
      if (!response.ok) {
        const message = await readErrorDetail(response);
        if (!stale()) {
          if ("code" in message && message.code === "idempotency_key_reused")
            attempt.current = null;
          setError(message);
        }
        return;
      }
      const parsed = parseResolveResponse(await response.json());
      if (stale()) return;
      const decision = parsed?.items[0] ?? null;
      if (
        parsed === null ||
        parsed.quality_report_id !== report.id ||
        // A replay returns the report's CURRENT version, which later decisions on other issues may
        // have raised; only a fresh decision lands exactly on expected + 1. The decision's own
        // resolution_version_after is bound to expected + 1 either way.
        (parsed.replayed
          ? parsed.resolution_version < expected.expectedVersion + 1
          : parsed.resolution_version !== expected.expectedVersion + 1) ||
        parsed.items.length !== 1 ||
        decision === null ||
        !decisionMatchesRequest(decision, expected)
      ) {
        setError({ key: "resolutionMismatch" });
        return;
      }
      attempt.current = null;
      setRecorded(decision);
      setSelected(null);
      settled = "recorded";
      // Reload so the state, evidence and resolution version shown are the server's, not ours.
      setSubmitting(false);
      announcer.finish(null);
      // FTF-0516-F2: focus to the recorded outcome (a role=status region). If the reload that follows
      // fails, its error is announced (role=alert) and focus stays on the recorded outcome.
      focusNext(
        () =>
          rootRef.current?.querySelector<HTMLElement>('[data-testid="recorded-decision"]') ?? null,
      );
      await load(false);
      return;
    } catch (caught) {
      if (!stale()) setError(networkError(caught, true));
    } finally {
      if (!stale()) {
        setSubmitting(false);
        if (settled === "error") {
          announcer.finish(null);
          focusNext(
            () =>
              rootRef.current?.querySelector<HTMLElement>('[data-testid="issues-error"]') ?? null,
          );
        }
      }
    }
  }

  function togglePosition(position: number) {
    setDraft((d) => ({
      ...d,
      positions: d.positions.includes(position)
        ? d.positions.filter((p) => p !== position)
        : [...d.positions, position],
    }));
  }

  return (
    // Long hashes and ids wrap instead of widening the page (WCAG 1.4.10 reflow at 320 px).
    <section
      ref={rootRef}
      aria-label={tr("region")}
      lang={lang}
      dir={dirFor(lang)}
      style={{ overflowWrap: "anywhere", minInlineSize: 0, maxInlineSize: "100%" }}
    >
      <h2>{tr("heading")}</h2>
      {announcer.region}
      <Button busy={loading} disabled={submitting} onClick={() => void load()}>
        {loading ? tr("loading") : tr("loadReport")}
      </Button>
      {error ? (
        <p role="alert" data-testid="issues-error" tabIndex={-1}>
          {renderError(error)}
        </p>
      ) : null}
      {recorded ? (
        <div role="status" data-testid="recorded-decision" tabIndex={-1}>
          <p>
            {fill(tr("recorded"), {
              action: word(recorded.action),
              decision: word(recorded.engine_decision),
              actor: data(recorded.actor_id),
              role: word(recorded.actor_role),
            })}
          </p>
          <p>
            {fill(tr("evidence"), {
              before: data(recorded.before_evidence_sha256),
              after: shown(recorded.after_evidence_sha256),
            })}
          </p>
        </div>
      ) : null}
      {loaded ? (
        <div>
          <h3 data-testid="report-heading" tabIndex={-1}>
            {tr("reportHeading")}
          </h3>
          <dl data-testid="report">
            <dt>{tr("datasetVersion")}</dt>
            <dd>{num(loaded.report.dataset_version)}</dd>
            <dt>{tr("report")}</dt>
            <dd>
              {fill("#{seq} {sha}", {
                seq: num(loaded.report.report_seq),
                sha: data(loaded.report.report_sha256),
              })}
            </dd>
            <dt>{tr("issues")}</dt>
            <dd>
              {fill(tr("issueCounts"), {
                total: num(loaded.report.issue_count),
                blocking: num(loaded.report.blocking_count),
                warning: num(loaded.report.warning_count),
              })}
            </dd>
            <dt>{tr("blocksSplit")}</dt>
            <dd>{loaded.report.blocks_split ? tr("yes") : tr("no")}</dd>
            <dt>{tr("blocksTraining")}</dt>
            <dd>{loaded.report.blocks_training ? tr("yes") : tr("no")}</dd>
            <dt>{tr("resolutionVersion")}</dt>
            <dd>{num(loaded.report.resolution_version)}</dd>
          </dl>
          {/* The server's own disclosure text: data, shown as sent, in its own language (English;
              WCAG 3.1.2), under a label in the page's language (FTF-0516-F2). */}
          <p data-testid="residual-risk">
            {tr("residualRiskLabel")}{" "}
            <bdi lang="en" data-testid="residual-risk-text">
              {loaded.report.residual_risk_disclosure}
            </bdi>
          </p>
          {loaded.issues.length === 0 ? (
            <EmptyState
              title={tr("noIssuesTitle")}
              why={tr("noIssuesWhy")}
              action={
                <Button busy={loading} disabled={submitting} onClick={() => void load()}>
                  {tr("loadReport")}
                </Button>
              }
            />
          ) : null}
          <ul aria-label={tr("issues")}>
            {loaded.issues.map((entry) => (
              <li key={entry.issue_id} data-testid={`issue-${entry.issue_id}`} tabIndex={-1}>
                <span>
                  {fill(tr("issueLine"), {
                    severity: word(entry.severity),
                    detector: data(entry.detector),
                    category: data(entry.category),
                    reason: data(entry.reason_code),
                    state: word(entry.state),
                  })}
                </span>
                <span>
                  {fill(tr("positions"), {
                    list:
                      entry.batch_positions.map(num).join(lang === "ar" ? "، " : ", ") ||
                      tr("none"),
                  })}
                </span>
                {entry.resolution ? (
                  <span data-testid={`evidence-${entry.issue_id}`}>
                    {fill(tr("issueEvidence"), {
                      before: data(entry.resolution.before_evidence_sha256),
                      after: shown(entry.resolution.after_evidence_sha256),
                      actor: data(entry.resolution.actor_id),
                      role: word(entry.resolution.actor_role),
                      reason: data(entry.resolution.reason),
                    })}
                  </span>
                ) : null}
                <button
                  style={TARGET}
                  type="button"
                  onClick={() => {
                    setSelected(entry.issue_id);
                    setDraft({ ...EMPTY_DRAFT, action: allowedActions(entry)[0] ?? "exclude" });
                    setRecorded(null);
                    setError(null);
                  }}
                >
                  {fill(tr("review"), { id: data(entry.issue_id.slice(0, 8)) })}
                </button>
              </li>
            ))}
          </ul>
          {loaded.next !== null ? (
            <Button busy={loading} disabled={submitting} onClick={() => void loadMore()}>
              {tr("loadMore")}
            </Button>
          ) : null}
          {issue ? (
            <form
              aria-label={tr("resolveForm")}
              onSubmit={(event) => {
                event.preventDefault();
                void handleSubmit();
              }}
            >
              <p data-testid="selected-issue">
                {fill(tr("selectedIssue"), {
                  id: data(issue.issue_id),
                  severity: word(issue.severity),
                  evidence: data(issue.evidence_sha256),
                })}
              </p>
              {undecidableReason(issue, lang) ? (
                <p role="note">{undecidableReason(issue, lang)}</p>
              ) : (
                <div>
                  <label>
                    {tr("action")}
                    <select
                      value={draft.action}
                      onChange={(event) =>
                        setDraft({ ...draft, action: event.target.value as IssueAction })
                      }
                    >
                      {allowedActions(issue).map((action) => (
                        <option key={action} value={action}>
                          {vocab0516(action, lang) ?? action}
                        </option>
                      ))}
                    </select>
                  </label>
                  {draft.action === "exclude" ? (
                    <fieldset>
                      <legend>{tr("positionsToExclude")}</legend>
                      {issue.batch_positions.map((position) => (
                        <label key={position}>
                          <input
                            type="checkbox"
                            checked={draft.positions.includes(position)}
                            onChange={() => togglePosition(position)}
                          />
                          {tr("position").replace("{n}", num(position))}
                        </label>
                      ))}
                    </fieldset>
                  ) : null}
                  {needsSuccessor ? (
                    <label>
                      {tr("successorId")}
                      <input
                        type="text"
                        value={draft.successor}
                        onChange={(event) => setDraft({ ...draft, successor: event.target.value })}
                      />
                    </label>
                  ) : null}
                  <label>
                    {tr("rationale")}
                    <textarea
                      value={draft.reason}
                      onChange={(event) => setDraft({ ...draft, reason: event.target.value })}
                    />
                  </label>
                  {problems.length > 0 ? (
                    <ul aria-label={tr("whyNot")}>
                      {problems.map((problem) => (
                        <li key={problem}>{problem}</li>
                      ))}
                    </ul>
                  ) : null}
                  <Button variant="primary" type="submit" busy={submitting} disabled={!canDecide}>
                    {submitting ? tr("submitting") : tr("recordDecision")}
                  </Button>
                </div>
              )}
            </form>
          ) : null}
          <h3>{tr("recentDecisions")}</h3>
          <ul aria-label={tr("recentDecisions")}>
            {loaded.resolutions.map((item) => (
              <li key={item.id}>
                {fill(tr("recentItem"), {
                  action: word(item.action),
                  decision: word(item.engine_decision),
                  issue: data(item.issue_id),
                  before: data(item.before_evidence_sha256),
                  after: shown(item.after_evidence_sha256),
                  actor: data(item.actor_id),
                  role: word(item.actor_role),
                  at: data(item.created_at),
                  reason: data(item.reason),
                })}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </section>
  );
}
