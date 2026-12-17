/**
 * Dataset report (FTF-0520-P1; Sections 7-10, 67, 72, 77-80; AF-30).
 *
 * One read-only screen for one dataset version, every figure read from a live route at render time
 * (Law 11: no figure, badge or count is computed or invented here):
 *
 *   Dataset version   GET .../datasets/{id}                         (FTF-0501)
 *   Lineage + grant   GET .../upload-sessions/{dataset.upload_session_id}   (FTF-0501)
 *                     GET .../dataset-sources/{upload.dataset_source_connection_id}   (FTF-0500)
 *   Quality findings  GET .../datasets/{id}/quality-report          (FTF-0515/0516)
 *   Canonical schema  GET .../datasets/{id}/mappings                (FTF-H011, newest version)
 *   Split statistics  GET .../dataset-splits + GET .../dataset-splits/{manifest}   (FTF-0519)
 *   Review + export   GET .../reviews + GET .../reviews/{queue}/exports           (FTF-R006)
 *
 * No route filters splits or review queues by dataset, so the report reads one page of each list
 * and keeps the entries whose server-returned `sources[].dataset_id` / `dataset_id` is this dataset;
 * it says how many it checked and offers to check more, never "none" while more remain unchecked.
 *
 * Negative acceptance: no hardcoded Ready, count or "0 leakage" badge. A missing quality report,
 * an unapproved mapping and a proposed split each read "Validation required" with the reason, and
 * they read so again after a reload until the server says otherwise. A revoked source or a purpose
 * no longer granted reads "Blocked — reason". Every section has its own loading, empty, blocked,
 * error and success state; an error in one section never blanks another.
 *
 * Argilla is the reused review engine (Sections 77-80): this screen shows the Factory's own queue
 * and export records (its adapter and evidence layer) and never links to or embeds Argilla's UI.
 *
 * Identity: every response is checked against the dataset / project / organisation requested (a
 * reply for another id is refused, never shown); an identity change remounts the component so a
 * late reply can never land on the new dataset.
 */

import { useCallback, useEffect, useId, useRef, useState, type ReactElement } from "react";

import {
  AlertMessage,
  Breadcrumbs,
  Button,
  DataTable,
  EmptyState,
  StatusBadge,
  kindForStatus,
  networkError,
  uiError,
  type UiError,
  accessError,
  isDatabaseBusy,
  serverError,
} from "../ui";
import { dirFor, resolveLocale, type Locale } from "../ui/phrases";
import { journeyHref } from "./journey_href";
import { errorText, t0520, type M0520Key } from "./strings_0520";

// ---------------------------------------------------------------------------------------------
// URLs
// ---------------------------------------------------------------------------------------------
export const SPLIT_PAGE = 50;
export const QUEUE_PAGE = 200;
export const MAPPING_PAGE = 200;
const MAX_MAPPING_PAGES = 50;
/**
 * Stated scan caps (Control-plane ruling on FTF-0520, 2026-12-02): the report follows the list
 * pages itself until the list is exhausted, up to this many pages per pass. Reaching the cap is an
 * explicit partial state ("first N scanned, more exist"), never "none" and never a complete badge;
 * a page that fails mid-scan puts the whole section in its error state, never a shorter list.
 */
export const SPLIT_SCAN_PAGES = 4;
export const QUEUE_SCAN_PAGES = 5;
export const EXPORT_SCAN_PAGES = 5;

const trimBase = (b: string) => b.replace(/\/$/, "");
const seg = encodeURIComponent;
export function projectUrl(api: string, org: string, project: string): string {
  return `${trimBase(api)}/api/v1/organizations/${seg(org)}/projects/${seg(project)}`;
}
export const datasetUrl = (p: string, d: string) => `${p}/datasets/${seg(d)}`;
export const uploadUrl = (p: string, u: string) => `${p}/upload-sessions/${seg(u)}`;
export const sourceUrl = (p: string, c: string) => `${p}/dataset-sources/${seg(c)}`;
export const qualityUrl = (p: string, d: string) => `${datasetUrl(p, d)}/quality-report`;
export const mappingsUrl = (p: string, d: string, after: number | null) =>
  `${datasetUrl(p, d)}/mappings?limit=${MAPPING_PAGE}${after === null ? "" : `&after=${after}`}`;
export const splitsUrl = (p: string, after: string | null) =>
  `${p}/dataset-splits?limit=${SPLIT_PAGE}${after ? `&after=${seg(after)}` : ""}`;
export const splitUrl = (p: string, m: string) => `${p}/dataset-splits/${seg(m)}`;
export const queuesUrl = (p: string, after: string | null) =>
  `${p}/reviews?limit=${QUEUE_PAGE}${after ? `&after=${seg(after)}` : ""}`;
export const EXPORT_PAGE = 200;
export const exportsUrl = (p: string, q: string, after: string | null = null) =>
  `${p}/reviews/${seg(q)}/exports?limit=${EXPORT_PAGE}${after ? `&after=${seg(after)}` : ""}`;

// ---------------------------------------------------------------------------------------------
// Strict parsing: required fields with exact types; anything else is malformed, never a guess.
// ---------------------------------------------------------------------------------------------
type Rec = Record<string, unknown>;
const SHA = /^[0-9a-f]{64}$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const isRec = (v: unknown): v is Rec => typeof v === "object" && v !== null && !Array.isArray(v);
const isStr = (v: unknown): v is string => typeof v === "string";
const isNonBlank = (v: unknown): v is string => typeof v === "string" && v.trim() !== "";
const isSha = (v: unknown): v is string => typeof v === "string" && SHA.test(v);
const isUuid = (v: unknown): v is string => typeof v === "string" && UUID.test(v);
const isCount = (v: unknown): v is number =>
  typeof v === "number" && Number.isSafeInteger(v) && v >= 0;
const isPos = (v: unknown): v is number => isCount(v) && v >= 1;
const isTime = (v: unknown): v is string => typeof v === "string" && !Number.isNaN(Date.parse(v));
const isStrList = (v: unknown): v is string[] => Array.isArray(v) && v.every(isStr);
const orNull =
  <T,>(f: (v: unknown) => v is T) =>
  (v: unknown): v is T | null =>
    v === null || f(v);
/** UUIDs from the query string are compared case-insensitively; the server answers lowercase. */
const same = (a: string, b: string) => a.toLowerCase() === b.toLowerCase();

export interface DatasetItem {
  id: string;
  name: string;
  version: number;
  purpose: string;
  upload_session_id: string;
  verified_sha256: string;
  verified_size_bytes: number;
  created_by: string;
  created_at: string;
}

export function parseDataset(v: unknown, datasetId: string, projectId: string): DatasetItem | null {
  if (!isRec(v)) return null;
  const ok =
    isUuid(v.id) &&
    same(v.id, datasetId) &&
    isUuid(v.project_id) &&
    same(v.project_id, projectId) &&
    isNonBlank(v.name) &&
    isPos(v.version) &&
    isNonBlank(v.purpose) &&
    isUuid(v.upload_session_id) &&
    isSha(v.verified_sha256) &&
    isPos(v.verified_size_bytes) &&
    isStr(v.created_by) &&
    isTime(v.created_at);
  return ok ? (v as unknown as DatasetItem) : null;
}

export interface UploadItem {
  id: string;
  dataset_source_connection_id: string;
  purpose: string;
  status: string;
  declared_sha256: string;
  finalized_at: string | null;
}

export function parseUpload(v: unknown, uploadId: string, projectId: string): UploadItem | null {
  if (!isRec(v)) return null;
  const ok =
    isUuid(v.id) &&
    same(v.id, uploadId) &&
    isUuid(v.project_id) &&
    same(v.project_id, projectId) &&
    isUuid(v.dataset_source_connection_id) &&
    isNonBlank(v.purpose) &&
    isNonBlank(v.status) &&
    isSha(v.declared_sha256) &&
    orNull(isTime)(v.finalized_at);
  return ok ? (v as unknown as UploadItem) : null;
}

export interface SourceItem {
  id: string;
  display_name: string;
  source_type: string;
  allowed_purposes: string[];
  connection_status: string;
  revoked_at: string | null;
}

export function parseSource(v: unknown, sourceId: string, projectId: string): SourceItem | null {
  if (!isRec(v)) return null;
  const revoked = v.revoked_at === undefined ? null : v.revoked_at;
  const ok =
    isUuid(v.id) &&
    same(v.id, sourceId) &&
    isUuid(v.project_id) &&
    same(v.project_id, projectId) &&
    isStr(v.display_name) &&
    isNonBlank(v.source_type) &&
    isStrList(v.allowed_purposes) &&
    isNonBlank(v.connection_status) &&
    orNull(isTime)(revoked);
  return ok
    ? ({ ...(v as unknown as SourceItem), revoked_at: revoked as string | null } as SourceItem)
    : null;
}

export type Grant = { granted: true } | { granted: false; reason: "grantRevoked" | "grantMissing" };

/** The grant shown is the server's: active, not revoked, and the dataset's purpose still listed. */
export function grantFor(dataset: DatasetItem, source: SourceItem): Grant {
  if (source.connection_status !== "active" || source.revoked_at !== null)
    return { granted: false, reason: "grantRevoked" };
  if (!source.allowed_purposes.includes(dataset.purpose))
    return { granted: false, reason: "grantMissing" };
  return { granted: true };
}

export interface QualityItem {
  id: string;
  dataset_id: string;
  dataset_sha256: string;
  report_seq: number;
  report_sha256: string;
  detectors_reported: string[];
  issue_count: number;
  blocking_count: number;
  warning_count: number;
  is_clean: boolean;
  blocks_split: boolean;
  blocks_training: boolean;
  residual_risk_disclosure: string;
  created_at: string;
}

export function parseQuality(v: unknown, datasetId: string): QualityItem | null {
  if (!isRec(v)) return null;
  const ok =
    isUuid(v.id) &&
    isUuid(v.dataset_id) &&
    same(v.dataset_id, datasetId) &&
    isSha(v.dataset_sha256) &&
    isPos(v.report_seq) &&
    isSha(v.report_sha256) &&
    isStrList(v.detectors_reported) &&
    isCount(v.issue_count) &&
    isCount(v.blocking_count) &&
    isCount(v.warning_count) &&
    typeof v.is_clean === "boolean" &&
    typeof v.blocks_split === "boolean" &&
    typeof v.blocks_training === "boolean" &&
    isNonBlank(v.residual_risk_disclosure) &&
    isTime(v.created_at);
  return ok ? (v as unknown as QualityItem) : null;
}

export interface MappingItem {
  id: string;
  dataset_id: string;
  mapping_version: number;
  mapping_sha256: string;
  preview_counts: Record<string, number>;
  status: string;
  approved_purpose: string | null;
  approved_by: string | null;
  approved_at: string | null;
}

function parseMapping(v: unknown, datasetId: string): MappingItem | null {
  if (!isRec(v)) return null;
  const counts = v.preview_counts;
  const ok =
    isUuid(v.id) &&
    isUuid(v.dataset_id) &&
    same(v.dataset_id, datasetId) &&
    isPos(v.mapping_version) &&
    isSha(v.mapping_sha256) &&
    isRec(counts) &&
    Object.values(counts).every(isCount) &&
    isNonBlank(v.status) &&
    orNull(isStr)(v.approved_purpose) &&
    orNull(isStr)(v.approved_by) &&
    orNull(isTime)(v.approved_at);
  return ok ? (v as unknown as MappingItem) : null;
}

export function parseMappingPage(
  v: unknown,
  datasetId: string,
): { items: MappingItem[]; next: number | null } | null {
  if (!isRec(v) || !Array.isArray(v.items) || !orNull(isPos)(v.next_after)) return null;
  const items: MappingItem[] = [];
  for (const raw of v.items) {
    const m = parseMapping(raw, datasetId);
    if (m === null) return null;
    items.push(m);
  }
  return { items, next: v.next_after as number | null };
}

export interface RoleRow {
  role: string;
  purpose: string;
  record_count: number;
  group_count: number | null;
  role_sha256: string;
}

export interface SourceRow {
  dataset_id: string;
  dataset_version: number;
  dataset_sha256: string;
  allowed_purposes_snapshot: string[];
  quality_report_sha256: string;
}

export interface ManifestItem {
  id: string;
  name: string;
  version: number;
  strategy: string;
  status: string;
  split_manifest_sha256: string;
  frozen_manifest_sha256: string | null;
  leakage_status: string;
  locked_at: string | null;
  leakage_summary: {
    status: string;
    finding_counts: Record<string, Record<string, number>>;
    methods_run: string[];
    methods_not_run: string[];
  };
  roles: RoleRow[];
  sources: SourceRow[];
}

function parseRole(v: unknown): RoleRow | null {
  if (!isRec(v)) return null;
  const group = v.group_count === undefined ? null : v.group_count;
  const ok =
    isNonBlank(v.role) &&
    isStr(v.purpose) &&
    isCount(v.record_count) &&
    orNull(isCount)(group) &&
    isSha(v.role_sha256);
  return ok
    ? {
        role: v.role as string,
        purpose: v.purpose as string,
        record_count: v.record_count as number,
        group_count: group as number | null,
        role_sha256: v.role_sha256 as string,
      }
    : null;
}

function parseSourceRow(v: unknown): SourceRow | null {
  if (!isRec(v)) return null;
  const ok =
    isUuid(v.dataset_id) &&
    isPos(v.dataset_version) &&
    isSha(v.dataset_sha256) &&
    isStrList(v.allowed_purposes_snapshot) &&
    isSha(v.quality_report_sha256);
  return ok ? (v as unknown as SourceRow) : null;
}

export function parseManifest(v: unknown, manifestId: string): ManifestItem | null {
  if (!isRec(v) || !isRec(v.leakage_summary)) return null;
  const ls = v.leakage_summary;
  const counts = ls.finding_counts;
  if (
    !isRec(counts) ||
    !Object.values(counts).every((c) => isRec(c) && Object.values(c).every(isCount))
  )
    return null;
  if (!Array.isArray(v.roles) || !Array.isArray(v.sources)) return null;
  const roles = v.roles.map(parseRole);
  const sources = v.sources.map(parseSourceRow);
  const ok =
    isUuid(v.id) &&
    same(v.id, manifestId) &&
    isStr(v.name) &&
    isPos(v.version) &&
    isStr(v.strategy) &&
    isNonBlank(v.status) &&
    isSha(v.split_manifest_sha256) &&
    orNull(isSha)(v.frozen_manifest_sha256) &&
    isNonBlank(v.leakage_status) &&
    orNull(isTime)(v.locked_at) &&
    isNonBlank(ls.status) &&
    isStrList(ls.methods_run) &&
    isStrList(ls.methods_not_run) &&
    roles.every((r) => r !== null) &&
    sources.every((s) => s !== null);
  if (!ok) return null;
  return {
    ...(v as unknown as ManifestItem),
    roles: roles as RoleRow[],
    sources: sources as SourceRow[],
  };
}

export function parseIdPage(v: unknown): { ids: string[]; next: string | null } | null {
  if (!isRec(v) || !Array.isArray(v.items) || !orNull(isUuid)(v.next_after)) return null;
  const ids: string[] = [];
  for (const item of v.items) {
    if (!isRec(item) || !isUuid(item.id)) return null;
    ids.push(item.id);
  }
  return { ids, next: v.next_after as string | null };
}

export interface QueueItem {
  id: string;
  dataset_id: string;
  status: string;
  record_count: number;
  queue_snapshot_sha256: string | null;
  quality_report_sha256: string | null;
}

export function parseQueuePage(
  v: unknown,
  projectId: string,
): { items: QueueItem[]; next: string | null } | null {
  if (!isRec(v) || !Array.isArray(v.items) || !orNull(isUuid)(v.next_after)) return null;
  const items: QueueItem[] = [];
  for (const q of v.items) {
    const snapshot =
      isRec(q) && q.queue_snapshot_sha256 !== undefined ? q.queue_snapshot_sha256 : null;
    const quality =
      isRec(q) && q.quality_report_sha256 !== undefined ? q.quality_report_sha256 : null;
    if (
      !isRec(q) ||
      !isUuid(q.id) ||
      !isUuid(q.project_id) ||
      !same(q.project_id, projectId) ||
      !isUuid(q.dataset_id) ||
      !isNonBlank(q.status) ||
      !isCount(q.record_count) ||
      !orNull(isSha)(snapshot) ||
      !orNull(isStr)(quality)
    )
      return null;
    items.push({
      id: q.id,
      dataset_id: q.dataset_id,
      status: q.status,
      record_count: q.record_count,
      queue_snapshot_sha256: snapshot as string | null,
      quality_report_sha256: quality as string | null,
    });
  }
  return { items, next: v.next_after as string | null };
}

export interface ExportItem {
  id: string;
  queue_id: string;
  status: string;
  target_purpose: string;
  target_dataset_name: string;
  record_count: number | null;
  content_sha256: string | null;
  dataset_id: string | null;
  dataset_version: number | null;
  failure_code: string | null;
  source_changed_since_export: boolean | null;
}

export function parseExportPage(
  v: unknown,
  queueId: string,
): { items: ExportItem[]; next: string | null } | null {
  if (!isRec(v) || !Array.isArray(v.items) || !orNull(isUuid)(v.next_after)) return null;
  const out: ExportItem[] = [];
  for (const e of v.items) {
    const ok =
      isRec(e) &&
      isUuid(e.id) &&
      isUuid(e.queue_id) &&
      same(e.queue_id, queueId) &&
      isNonBlank(e.status) &&
      isStr(e.target_purpose) &&
      isStr(e.target_dataset_name) &&
      orNull(isCount)(e.record_count ?? null) &&
      orNull(isSha)(e.content_sha256 ?? null) &&
      orNull(isUuid)(e.dataset_id ?? null) &&
      orNull(isPos)(e.dataset_version ?? null) &&
      orNull(isStr)(e.failure_code ?? null) &&
      (e.source_changed_since_export === null ||
        typeof e.source_changed_since_export === "boolean");
    if (!ok || !isRec(e)) return null;
    out.push({
      id: e.id as string,
      queue_id: e.queue_id as string,
      status: e.status as string,
      target_purpose: e.target_purpose as string,
      target_dataset_name: e.target_dataset_name as string,
      record_count: (e.record_count ?? null) as number | null,
      content_sha256: (e.content_sha256 ?? null) as string | null,
      dataset_id: (e.dataset_id ?? null) as string | null,
      dataset_version: (e.dataset_version ?? null) as number | null,
      failure_code: (e.failure_code ?? null) as string | null,
      source_changed_since_export: e.source_changed_since_export as boolean | null,
    });
  }
  return { items: out, next: v.next_after as string | null };
}

// ---------------------------------------------------------------------------------------------
// Fetching
// ---------------------------------------------------------------------------------------------
interface Reply {
  status: number;
  ok: boolean;
  body: unknown;
}

async function getJson(url: string): Promise<Reply> {
  const response = await fetch(url, { method: "GET", credentials: "include" });
  if (response.ok) return { status: response.status, ok: true, body: await response.json() };
  let body: unknown = undefined;
  try {
    body = await response.json();
  } catch {
    body = undefined;
  }
  return { status: response.status, ok: false, body };
}

const detailOf = (body: unknown): string | null =>
  isRec(body) && isStr(body.detail) ? body.detail : null;

/** `<lead> <reason> (<code>)`, the code kept visible; an unknown code is shown, never hidden. */
/** A UiError that may carry an unknown server code, shown on its own line in <bdi>. */
type ReportError = UiError & { reference?: string };

function replyError(lead: string, reply: Reply, locale: Locale): ReportError {
  const code = detailOf(reply.body);
  // FTF-UX07 (N1): an access refusal is the shared text (reason, then its next step).
  const access = accessError(code, locale);
  // The shared text names the refusal; the raw code is not repeated to the user.
  if (access) return { ...access, message: `${lead} ${access.message}` };
  const reason = code ? errorText(code, locale) : null;
  // FTF-LOOP-2-T-W: a busy database is the shared busy text, its next step included -- never the
  // code as a reference. Every other answer keeps this screen's wording.
  if (!reason && isDatabaseBusy(reply.status, code)) {
    const server = serverError(reply.status, code, locale);
    return { ...server, message: `${lead} ${server.message}` };
  }
  if (code && !reason) {
    // A code this screen does not know: say so in the user's language, keep the code as a
    // reference, and never advise "check your connection" -- the server did answer.
    const kind = kindForStatus(reply.status);
    return {
      ...uiError(
        `${lead} ${t0520("unexpectedAnswer", locale)}`,
        kind === "retry" ? "verify-state" : kind,
      ),
      reference: code,
    };
  }
  const tail = code ? ` ${reason} (${code})` : ` (HTTP ${reply.status})`;
  return uiError(`${lead}${tail}`, kindForStatus(reply.status));
}

class ReplyFailure extends Error {
  constructor(readonly reply: Reply) {
    super(`HTTP ${reply.status}`);
  }
}
class Malformed extends Error {}

async function must(url: string): Promise<unknown> {
  const reply = await getJson(url);
  if (!reply.ok) throw new ReplyFailure(reply);
  return reply.body;
}

type Loaded<T> =
  | { state: "loading" }
  | { state: "waiting" }
  | { state: "ok"; value: T }
  | { state: "error"; error: UiError };

function failure(caught: unknown, lead: M0520Key, locale: Locale): Loaded<never> {
  if (caught instanceof ReplyFailure)
    return { state: "error", error: replyError(t0520(lead, locale), caught.reply, locale) };
  if (caught instanceof Malformed)
    return { state: "error", error: uiError(caught.message || t0520("malformed", locale)) };
  return { state: "error", error: networkError(caught, locale) };
}

// ---------------------------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------------------------
const NARROW_TABLES = `
@media (max-width: 640px) {
  [data-testid="dataset-report"] table,
  [data-testid="dataset-report"] tbody,
  [data-testid="dataset-report"] tr,
  [data-testid="dataset-report"] td { display: block; inline-size: 100%; box-sizing: border-box; }
  [data-testid="dataset-report"] thead tr { position: absolute; inline-size: 1px; block-size: 1px; overflow: hidden; clip-path: inset(50%); }
  [data-testid="dataset-report"] caption { display: block; text-align: start; }
  [data-testid="dataset-report"] tr { border-block-end: 1px solid var(--color-border, #CBD5E1); padding-block: var(--space-2); }
  [data-testid="dataset-report"] td::before { content: attr(data-label); display: block; font-weight: 600; color: var(--color-muted); }
}
`;

export interface DatasetReportProps {
  apiBaseUrl: string;
  organizationId: string;
  projectId: string;
  datasetId: string;
  locale?: Locale;
}

export function DatasetReport(props: DatasetReportProps): ReactElement {
  return (
    <ReportInner
      key={`${props.apiBaseUrl}|${props.organizationId}|${props.projectId}|${props.datasetId}`}
      {...props}
    />
  );
}

interface Lineage {
  upload: UploadItem;
  source: SourceItem;
}
interface Splits {
  checked: number;
  matches: ManifestItem[];
  next: string | null;
}
interface Review {
  checked: number;
  queue: QueueItem | null;
  next: string | null;
  exports: ExportItem[];
  /** Non-null when the export scan reached its cap with more exports remaining. */
  exportsNext: string | null;
}

function ReportInner({
  apiBaseUrl,
  organizationId,
  projectId,
  datasetId,
  locale = "en",
}: DatasetReportProps) {
  const lang = resolveLocale(locale);
  const dir = dirFor(locale);
  const uid = useId();
  const base = projectUrl(apiBaseUrl, organizationId, projectId);
  const tr = (k: M0520Key) => t0520(k, locale);
  const num = (n: number) => new Intl.NumberFormat(lang).format(n);
  // FTF-H029-P0-F1 (7): "v3" under English, exactly as certified; a word, not a Latin "v", under ar.
  const ver = (n: number): string => (lang === "ar" ? `${tr("version")} ${num(n)}` : `v${num(n)}`);
  const when = (iso: string) => (
    <bdi>
      {`${new Intl.DateTimeFormat(lang, { dateStyle: "medium", timeStyle: "short", timeZone: "UTC" }).format(new Date(iso))} UTC`}
    </bdi>
  );

  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  const [dataset, setDataset] = useState<Loaded<DatasetItem>>({ state: "loading" });
  const [lineage, setLineage] = useState<Loaded<Lineage>>({ state: "waiting" });
  const [quality, setQuality] = useState<Loaded<QualityItem | null>>({ state: "loading" });
  const [mapping, setMapping] = useState<Loaded<MappingItem | null>>({ state: "loading" });
  // Splits and review are scanned only once the dataset itself has been read: a "not split" or
  // "not queued" verdict about a dataset that could not be read (404, held-out for this role,
  // another organization's id) would turn an unknown state into a false negative (Law 17).
  const [splits, setSplits] = useState<Loaded<Splits>>({ state: "waiting" });
  const [review, setReview] = useState<Loaded<Review>>({ state: "waiting" });
  const afterDataset = useRef<() => void>(() => undefined);

  // Only the newest request of a section may write that section.
  const seq = useRef<Record<string, number>>({});
  const guard = (name: string) => {
    const n = (seq.current[name] = (seq.current[name] ?? 0) + 1);
    return () => alive.current && seq.current[name] === n;
  };

  const loadLineage = useCallback(async (d: DatasetItem) => {
    const latest = guard("lineage");
    setLineage({ state: "loading" });
    try {
      const upload = parseUpload(
        await must(uploadUrl(base, d.upload_session_id)),
        d.upload_session_id,
        projectId,
      );
      if (upload === null) throw new Malformed(t0520("lineageMismatch", locale));
      const source = parseSource(
        await must(sourceUrl(base, upload.dataset_source_connection_id)),
        upload.dataset_source_connection_id,
        projectId,
      );
      if (source === null) throw new Malformed(t0520("lineageMismatch", locale));
      if (latest()) setLineage({ state: "ok", value: { upload, source } });
    } catch (caught) {
      if (latest()) setLineage(failure(caught, "failedLineage", locale));
    }
  }, []);

  const loadDataset = useCallback(async () => {
    const latest = guard("dataset");
    setDataset({ state: "loading" });
    setLineage({ state: "waiting" });
    // Invalidate any in-flight scan of the previous read before showing "waiting".
    guard("splits");
    guard("review");
    setSplits({ state: "waiting" });
    setReview({ state: "waiting" });
    try {
      const reply = await getJson(datasetUrl(base, datasetId));
      if (!latest()) return;
      if (!reply.ok) return setDataset(failure(new ReplyFailure(reply), "failedDataset", locale));
      const parsed = parseDataset(reply.body, datasetId, projectId);
      if (parsed === null)
        return setDataset({ state: "error", error: uiError(t0520("malformed", locale)) });
      setDataset({ state: "ok", value: parsed });
      void loadLineage(parsed);
      afterDataset.current();
    } catch (caught) {
      if (latest()) setDataset(failure(caught, "failedDataset", locale));
    }
  }, [loadLineage]);

  const loadQuality = useCallback(async () => {
    const latest = guard("quality");
    setQuality({ state: "loading" });
    try {
      const reply = await getJson(qualityUrl(base, datasetId));
      if (!latest()) return;
      if (!reply.ok) {
        // The one honest "nothing yet": the route's own code for no report recorded.
        if (reply.status === 404 && detailOf(reply.body) === "quality_report_not_found")
          return setQuality({ state: "ok", value: null });
        return setQuality(failure(new ReplyFailure(reply), "failedQuality", locale));
      }
      const parsed = parseQuality(reply.body, datasetId);
      setQuality(
        parsed
          ? { state: "ok", value: parsed }
          : { state: "error", error: uiError(t0520("malformed", locale)) },
      );
    } catch (caught) {
      if (latest()) setQuality(failure(caught, "failedQuality", locale));
    }
  }, []);

  const loadMapping = useCallback(async () => {
    const latest = guard("mapping");
    setMapping({ state: "loading" });
    try {
      let after: number | null = null;
      let newest: MappingItem | null = null;
      for (let page = 0; page < MAX_MAPPING_PAGES; page++) {
        const parsed = parseMappingPage(await must(mappingsUrl(base, datasetId, after)), datasetId);
        if (parsed === null) throw new Malformed(t0520("malformed", locale));
        newest = parsed.items[parsed.items.length - 1] ?? newest;
        if (parsed.next === null) {
          if (latest()) setMapping({ state: "ok", value: newest });
          return;
        }
        after = parsed.next;
      }
      // The cap was reached without the end of the list: the newest version is unknown, so the
      // section fails closed (never the newest-so-far).
      throw new Malformed(
        t0520("mappingCapped", locale).replace(
          "{cap}",
          new Intl.NumberFormat(locale).format(MAX_MAPPING_PAGES * MAPPING_PAGE),
        ),
      );
    } catch (caught) {
      if (latest()) setMapping(failure(caught, "failedMapping", locale));
    }
  }, []);

  const loadSplits = useCallback(async (from: Splits | null) => {
    const latest = guard("splits");
    setSplits({ state: "loading" });
    try {
      let checked = from?.checked ?? 0;
      let matches = [...(from?.matches ?? [])];
      let next = from?.next ?? null;
      // Follow the pages until the list is exhausted or this pass reaches its cap.
      for (let page = 0; page < SPLIT_SCAN_PAGES; page++) {
        const parsed = parseIdPage(await must(splitsUrl(base, next)));
        if (parsed === null) throw new Malformed(t0520("malformed", locale));
        const details = await Promise.all(
          parsed.ids.map(async (id) => {
            const m = parseManifest(await must(splitUrl(base, id)), id);
            if (m === null) throw new Malformed(t0520("malformed", locale));
            return m;
          }),
        );
        checked += parsed.ids.length;
        matches = [
          ...matches,
          ...details.filter((m) => m.sources.some((s) => same(s.dataset_id, datasetId))),
        ];
        next = parsed.next;
        if (next === null) break;
      }
      if (latest()) setSplits({ state: "ok", value: { checked, matches, next } });
    } catch (caught) {
      if (latest()) setSplits(failure(caught, "failedSplits", locale));
    }
  }, []);

  const loadReview = useCallback(async (from: Review | null) => {
    const latest = guard("review");
    setReview({ state: "loading" });
    try {
      let checked = from?.checked ?? 0;
      let next = from?.next ?? null;
      let queue: QueueItem | null = null;
      for (let page = 0; page < QUEUE_SCAN_PAGES && queue === null; page++) {
        const parsed = parseQueuePage(await must(queuesUrl(base, next)), projectId);
        if (parsed === null) throw new Malformed(t0520("malformed", locale));
        checked += parsed.items.length;
        queue = parsed.items.find((q) => same(q.dataset_id, datasetId)) ?? null;
        next = parsed.next;
        if (next === null) break;
      }
      let exports: ExportItem[] = [];
      let exportsNext: string | null = null;
      if (queue) {
        for (let page = 0; page < EXPORT_SCAN_PAGES; page++) {
          const parsed = parseExportPage(
            await must(exportsUrl(base, queue.id, exportsNext)),
            queue.id,
          );
          if (parsed === null) throw new Malformed(t0520("malformed", locale));
          exports = [...exports, ...parsed.items];
          exportsNext = parsed.next;
          if (exportsNext === null) break;
        }
      }
      if (latest())
        setReview({
          state: "ok",
          value: { checked, queue, next: queue ? null : next, exports, exportsNext },
        });
    } catch (caught) {
      if (latest()) setReview(failure(caught, "failedReview", locale));
    }
  }, []);

  const loadAll = useCallback(() => {
    void loadDataset();
    void loadQuality();
    void loadMapping();
  }, [loadDataset, loadQuality, loadMapping]);
  afterDataset.current = () => {
    void loadSplits(null);
    void loadReview(null);
  };

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  // ---- render helpers ------------------------------------------------------------------------
  const dlStyle = {
    display: "grid",
    gridTemplateColumns: "minmax(0, max-content) minmax(0, 1fr)",
    gap: "var(--space-2) var(--space-4)",
    margin: 0,
  };
  const ddStyle = { margin: 0, minInlineSize: 0, overflowWrap: "anywhere" as const };
  const hash = (h: string, testId?: string) => (
    <bdi
      data-testid={testId}
      style={{ fontFamily: "var(--font-mono, monospace)", overflowWrap: "anywhere" }}
    >
      {h}
    </bdi>
  );
  const fact = (label: M0520Key, value: ReactElement | string, testId: string) => (
    <>
      <dt>{tr(label)}</dt>
      <dd style={ddStyle} data-testid={testId}>
        {value}
      </dd>
    </>
  );
  const loading = (key: M0520Key, testId: string) => (
    <p role="status" aria-busy="true" data-testid={testId}>
      {tr(key)}
    </p>
  );
  /** A capped scan: says what was scanned and that more exist; never "none", never complete. */
  const partial = (message: string, testId: string) => (
    <p data-testid={testId} data-status="partial">
      <StatusBadge state="validation_required" locale={locale} /> — {message}
    </p>
  );
  const errorBlock = (error: UiError, testId: string, reload: () => void) => (
    <div>
      <AlertMessage error={error} locale={locale} testId={testId} />
      {(error as ReportError).reference ? (
        <p data-testid={`${testId}-ref`}>
          {tr("referenceLine")} <bdi>{(error as ReportError).reference}</bdi>
        </p>
      ) : null}
      <Button data-testid={`${testId}-reload`} onClick={reload}>
        {tr("reload")}
      </Button>
    </div>
  );
  const yesNo = (b: boolean) => tr(b ? "yes" : "no");
  const params = { organizationId, projectId, datasetId };

  /** After Check more or a section Reload the button unmounts; focus the section heading instead of
   *  letting it fall to <body> (NN/g H3, WCAG 2.4.3). */
  const focusSection = (key: string) => document.getElementById(`${uid}-${key}`)?.focus();
  const section = (key: string, heading: M0520Key, body: ReactElement) => (
    <section aria-labelledby={`${uid}-${key}`} data-testid={`section-${key}`}>
      <h2 id={`${uid}-${key}`} tabIndex={-1}>
        {tr(heading)}
      </h2>
      {body}
    </section>
  );

  // ---- sections ------------------------------------------------------------------------------
  const datasetBody = (() => {
    if (dataset.state === "loading" || dataset.state === "waiting")
      return loading("loadingDataset", "dataset-loading");
    if (dataset.state === "error")
      return errorBlock(dataset.error, "dataset-error", () => {
        focusSection("dataset");
        void loadDataset();
      });
    const d = dataset.value;
    return (
      <dl style={dlStyle} data-testid="dataset-facts">
        {fact("name", <bdi>{d.name}</bdi>, "dataset-name")}
        {fact("version", num(d.version), "dataset-version")}
        {fact("purpose", <bdi>{d.purpose}</bdi>, "dataset-purpose")}
        {fact("sha", hash(d.verified_sha256), "dataset-sha")}
        {fact("size", num(d.verified_size_bytes), "dataset-size")}
        {fact("createdBy", <bdi>{d.created_by}</bdi>, "dataset-created-by")}
        {fact("createdAt", when(d.created_at), "dataset-created-at")}
      </dl>
    );
  })();

  const lineageBody = (() => {
    if (lineage.state === "waiting")
      return dataset.state === "error" ? (
        <p data-testid="lineage-waiting">{tr("waitingDataset")}</p>
      ) : (
        loading("loadingLineage", "lineage-loading")
      );
    if (lineage.state === "loading") return loading("loadingLineage", "lineage-loading");
    if (lineage.state === "error")
      return errorBlock(lineage.error, "lineage-error", () => {
        focusSection("lineage");
        if (dataset.state === "ok") void loadLineage(dataset.value);
      });
    const { upload, source } = lineage.value;
    const grant = dataset.state === "ok" ? grantFor(dataset.value, source) : null;
    return (
      <>
        <dl style={dlStyle} data-testid="lineage-facts">
          {fact("source", <bdi>{source.display_name}</bdi>, "lineage-source")}
          {fact("sourceType", <bdi>{source.source_type}</bdi>, "lineage-source-type")}
          {fact("sourceStatus", <bdi>{source.connection_status}</bdi>, "lineage-source-status")}
          {fact(
            "grantedPurposes",
            source.allowed_purposes.length ? (
              <bdi>{source.allowed_purposes.join(", ")}</bdi>
            ) : (
              tr("none")
            ),
            "lineage-purposes",
          )}
          {fact("uploadSession", hash(upload.id), "lineage-upload")}
          {fact("uploadStatus", <bdi>{upload.status}</bdi>, "lineage-upload-status")}
          {fact("declaredSha", hash(upload.declared_sha256), "lineage-declared-sha")}
          {fact(
            "finalizedAt",
            upload.finalized_at ? when(upload.finalized_at) : tr("notRecorded"),
            "lineage-finalized",
          )}
        </dl>
        <h3>{tr("grantHeading")}</h3>
        <p data-testid="grant-state">
          {grant === null ? null : grant.granted ? (
            <span data-status="granted">
              <span aria-hidden="true">✓ </span>
              {tr("granted")} (<bdi>{dataset.state === "ok" ? dataset.value.purpose : ""}</bdi>)
            </span>
          ) : (
            <StatusBadge state="blocked" detail={tr(grant.reason)} locale={locale} />
          )}
        </p>
        {grant !== null && !grant.granted ? (
          <p data-testid="grant-next">
            {tr(grant.reason === "grantRevoked" ? "nextRevoked" : "nextMissing")}
          </p>
        ) : null}
      </>
    );
  })();

  const qualityBody = (() => {
    if (quality.state === "loading" || quality.state === "waiting")
      return loading("loadingQuality", "quality-loading");
    if (quality.state === "error")
      return errorBlock(quality.error, "quality-error", () => {
        focusSection("quality");
        void loadQuality();
      });
    const q = quality.value;
    if (q === null)
      return (
        <div data-testid="quality-none">
          <p>
            <StatusBadge state="validation_required" locale={locale} /> — {tr("qualityPending")}
          </p>
          <EmptyState
            title={tr("noQualityTitle")}
            why={tr("noQualityWhy")}
            action={tr("noQualityAction")}
          />
        </div>
      );
    return (
      <>
        <p data-testid="quality-state">
          {q.blocks_training || q.blocks_split ? (
            <StatusBadge
              state="blocked"
              detail={`${num(q.blocking_count)} ${tr("blockingReason")}`}
              locale={locale}
            />
          ) : (
            <span data-status="clear">{tr("qualityClear")}</span>
          )}
        </p>
        {q.blocks_training || q.blocks_split ? (
          <p data-testid="quality-next">{tr("nextBlocking")}</p>
        ) : null}
        <dl style={dlStyle} data-testid="quality-facts">
          {fact("report", `#${num(q.report_seq)}`, "quality-seq")}
          {fact("reportSha", hash(q.report_sha256), "quality-sha")}
          {fact("issues", num(q.issue_count), "quality-issues")}
          {fact("blocking", num(q.blocking_count), "quality-blocking")}
          {fact("warning", num(q.warning_count), "quality-warning")}
          {fact("blocksSplit", yesNo(q.blocks_split), "quality-blocks-split")}
          {fact("blocksTraining", yesNo(q.blocks_training), "quality-blocks-training")}
          {fact(
            "detectors",
            q.detectors_reported.length ? <bdi>{q.detectors_reported.join(", ")}</bdi> : tr("none"),
            "quality-detectors",
          )}
          {fact(
            "residualRisk",
            <bdi lang="en">{q.residual_risk_disclosure}</bdi>,
            "quality-residual",
          )}
        </dl>
        <p>
          <a href={journeyHref("dataset-issues", params, locale)} data-testid="link-issues">
            {tr("resolveIssues")}
          </a>
        </p>
      </>
    );
  })();

  const mappingBody = (() => {
    if (mapping.state === "loading" || mapping.state === "waiting")
      return loading("loadingMapping", "mapping-loading");
    if (mapping.state === "error")
      return errorBlock(mapping.error, "mapping-error", () => {
        focusSection("mapping");
        void loadMapping();
      });
    const m = mapping.value;
    const link = (
      <a href={journeyHref("dataset-mapping", params, locale)} data-testid="link-mapping">
        {tr("openMapping")}
      </a>
    );
    if (m === null)
      return (
        <div data-testid="mapping-none">
          <p>
            <StatusBadge state="validation_required" locale={locale} /> — {tr("mappingPending")}
          </p>
          <EmptyState title={tr("noMappingTitle")} why={tr("noMappingWhy")} action={link} />
        </div>
      );
    const counts = Object.entries(m.preview_counts);
    return (
      <>
        <p data-testid="mapping-state">
          {m.status === "approved" ? (
            <StatusBadge state="approved" locale={locale} />
          ) : m.status === "rejected" ? (
            <StatusBadge state="rejected" locale={locale} />
          ) : (
            <>
              <StatusBadge state="validation_required" locale={locale} /> — {tr("mappingPending")}
            </>
          )}
        </p>
        <dl style={dlStyle} data-testid="mapping-facts">
          {fact("mappingVersion", num(m.mapping_version), "mapping-version")}
          {fact("mappingSha", hash(m.mapping_sha256), "mapping-sha")}
          {fact(
            "previewCounts",
            counts.length ? (
              <bdi>{counts.map(([k, n]) => `${k}: ${num(n)}`).join(", ")}</bdi>
            ) : (
              tr("none")
            ),
            "mapping-counts",
          )}
          {fact(
            "approvedBy",
            m.approved_by ? <bdi>{m.approved_by}</bdi> : tr("notRecorded"),
            "mapping-approved-by",
          )}
        </dl>
        <p>{link}</p>
      </>
    );
  })();

  const manifestBlock = (m: ManifestItem) => {
    const findings = Object.entries(m.leakage_summary.finding_counts).flatMap(([method, byKind]) =>
      Object.entries(byKind).map(([kind, n]) => `${method}/${kind}: ${num(n)}`),
    );
    return (
      <article
        key={m.id}
        data-testid={`manifest-${m.id}`}
        aria-label={`${tr("manifest")} ${m.name} ${lang === "ar" ? ver(m.version) : `v${m.version}`}`}
      >
        <h3>
          {tr("manifest")} <bdi>{m.name}</bdi> {ver(m.version)}{" "}
          <span data-testid={`manifest-state-${m.id}`}>
            {m.status === "locked" ? (
              <StatusBadge state="approved" locale={locale} />
            ) : m.status === "rejected" ? (
              <StatusBadge state="rejected" locale={locale} />
            ) : (
              <>
                <StatusBadge state="validation_required" locale={locale} /> — {tr("splitProposed")}
                <span data-testid={`manifest-next-${m.id}`}> {tr("nextProposed")}</span>
              </>
            )}
          </span>
        </h3>
        <dl style={dlStyle}>
          {fact("manifestSha", hash(m.split_manifest_sha256), `manifest-sha-${m.id}`)}
          {fact(
            "frozenSha",
            m.frozen_manifest_sha256 ? hash(m.frozen_manifest_sha256) : tr("notRecorded"),
            `manifest-frozen-${m.id}`,
          )}
          {fact(
            "lockedAt",
            m.locked_at ? when(m.locked_at) : tr("notRecorded"),
            `manifest-locked-${m.id}`,
          )}
          {fact("leakageStatus", <bdi>{m.leakage_summary.status}</bdi>, `manifest-leakage-${m.id}`)}
          {fact(
            "leakageFindings",
            findings.length ? <bdi>{findings.join(", ")}</bdi> : tr("none"),
            `manifest-findings-${m.id}`,
          )}
          {fact(
            "methodsNotRun",
            m.leakage_summary.methods_not_run.length ? (
              <bdi>{m.leakage_summary.methods_not_run.join(", ")}</bdi>
            ) : (
              tr("none")
            ),
            `manifest-not-run-${m.id}`,
          )}
        </dl>
        <DataTable
          caption={tr("rolesCaption")}
          rows={m.roles}
          rowKey={(r) => r.role}
          empty={<p>{tr("none")}</p>}
          columns={[
            { key: "role", header: tr("colRole"), render: (r) => <bdi>{r.role}</bdi> },
            { key: "purpose", header: tr("colPurpose"), render: (r) => <bdi>{r.purpose}</bdi> },
            {
              key: "records",
              header: tr("colRecords"),
              render: (r) => (
                <span data-testid={`records-${m.id}-${r.role}`}>{num(r.record_count)}</span>
              ),
              sortValue: (r) => r.record_count,
            },
            {
              key: "groups",
              header: tr("colGroups"),
              render: (r) => (
                <span data-testid={`groups-${m.id}-${r.role}`}>
                  {r.group_count === null ? tr("hiddenForRole") : num(r.group_count)}
                </span>
              ),
            },
            { key: "sha", header: tr("colRoleSha"), render: (r) => hash(r.role_sha256) },
          ]}
        />
      </article>
    );
  };

  const splitsBody = (() => {
    if (splits.state === "waiting" && dataset.state === "error")
      return <p data-testid="splits-waiting">{tr("waitingDataset")}</p>;
    if (splits.state === "loading" || splits.state === "waiting")
      return loading("loadingSplits", "splits-loading");
    if (splits.state === "error")
      return errorBlock(splits.error, "splits-error", () => {
        focusSection("splits");
        void loadSplits(null);
      });
    const s = splits.value;
    return (
      <>
        <p data-testid="splits-checked">
          {tr("checkedBefore")} {num(s.checked)}
        </p>
        {s.matches.length === 0 ? (
          s.next === null ? (
            <div data-testid="splits-none">
              <EmptyState
                title={tr("noSplitsTitle")}
                why={tr("noSplitsWhy")}
                action={tr("noSplitsAction")}
              />
            </div>
          ) : null
        ) : (
          s.matches.map(manifestBlock)
        )}
        {s.next !== null ? (
          <>
            {partial(
              `${tr("partialBefore")} ${num(s.checked)} ${tr("splitsPartialAfter")}`,
              "splits-partial",
            )}
            <Button
              data-testid="splits-more"
              onClick={() => {
                focusSection("splits");
                void loadSplits(s);
              }}
            >
              {tr("checkMore")}
            </Button>
          </>
        ) : null}
      </>
    );
  })();

  const exportStatus = (e: ExportItem) => {
    if (e.status === "completed")
      return (
        <span data-status="completed">
          <span aria-hidden="true">✓ </span>
          {tr("exportCompleted")}
        </span>
      );
    if (e.status === "failed")
      return (
        <span>
          <StatusBadge state="failed" locale={locale} />
          {e.failure_code ? (
            <>
              {" "}
              (<bdi>{e.failure_code}</bdi>)
            </>
          ) : null}
        </span>
      );
    if (e.status === "pending") return <StatusBadge state="queued" locale={locale} />;
    return <bdi>{e.status}</bdi>;
  };

  const reviewBody = (() => {
    if (review.state === "waiting" && dataset.state === "error")
      return <p data-testid="review-waiting">{tr("waitingDataset")}</p>;
    if (review.state === "loading" || review.state === "waiting")
      return loading("loadingReview", "review-loading");
    if (review.state === "error")
      return errorBlock(review.error, "review-error", () => {
        focusSection("review");
        void loadReview(null);
      });
    const r = review.value;
    const reviewLink = (
      <p>
        <a href={journeyHref("dataset-review", params, locale)} data-testid="link-review">
          {tr("openReview")}
        </a>
      </p>
    );
    if (r.queue === null)
      return (
        <>
          {reviewLink}
          <p data-testid="queues-checked">
            {tr("checkedQueuesBefore")} {num(r.checked)}
          </p>
          {r.next === null ? (
            <div data-testid="review-none">
              <EmptyState
                title={tr("noQueueTitle")}
                why={tr("noQueueWhy")}
                action={tr("noQueueAction")}
              />
            </div>
          ) : (
            <>
              {partial(
                `${tr("partialBefore")} ${num(r.checked)} ${tr("queuesPartialAfter")}`,
                "queues-partial",
              )}
              <Button
                data-testid="queues-more"
                onClick={() => {
                  focusSection("review");
                  void loadReview(r);
                }}
              >
                {tr("checkMoreQueues")}
              </Button>
            </>
          )}
        </>
      );
    const q = r.queue;
    return (
      <>
        {reviewLink}
        <dl style={dlStyle} data-testid="queue-facts">
          {fact(
            "queueStatus",
            q.status === "ready" ? (
              <span data-status="ready">{tr("queueReady")}</span>
            ) : (
              <span>
                <StatusBadge state="queued" locale={locale} /> — {tr("queueBuilding")}
              </span>
            ),
            "queue-status",
          )}
          {fact("queueRecords", num(q.record_count), "queue-records")}
          {fact(
            "queueSnapshot",
            q.queue_snapshot_sha256 ? hash(q.queue_snapshot_sha256) : tr("notRecorded"),
            "queue-snapshot",
          )}
          {fact(
            "queueQualitySha",
            q.quality_report_sha256 ? hash(q.quality_report_sha256) : tr("notRecorded"),
            "queue-quality-sha",
          )}
        </dl>
        <DataTable
          caption={tr("exportsCaption")}
          rows={r.exports}
          rowKey={(e) => e.id}
          empty={
            <div data-testid="exports-none">
              <EmptyState
                title={tr("noExportsTitle")}
                why={tr("noExportsWhy")}
                action={tr("noExportsAction")}
              />
            </div>
          }
          columns={[
            {
              key: "status",
              header: tr("colStatus"),
              render: (e) => <span data-testid={`export-status-${e.id}`}>{exportStatus(e)}</span>,
            },
            {
              key: "target",
              header: tr("colTarget"),
              render: (e) => <bdi>{e.target_purpose}</bdi>,
            },
            {
              key: "name",
              header: tr("colName"),
              render: (e) => <bdi>{e.target_dataset_name}</bdi>,
            },
            {
              key: "count",
              header: tr("colCount"),
              render: (e) => (e.record_count === null ? tr("notRecorded") : num(e.record_count)),
            },
            {
              key: "sha",
              header: tr("colContentSha"),
              render: (e) => (e.content_sha256 ? hash(e.content_sha256) : tr("notRecorded")),
            },
            {
              key: "changed",
              header: tr("colSourceChanged"),
              render: (e) => (
                <span data-testid={`export-changed-${e.id}`}>
                  {e.source_changed_since_export === null ? (
                    tr("notApplicable")
                  ) : e.source_changed_since_export ? (
                    <StatusBadge state="validation_required" locale={locale} />
                  ) : (
                    tr("no")
                  )}
                </span>
              ),
            },
            {
              key: "result",
              header: tr("colResult"),
              render: (e) =>
                e.dataset_id ? (
                  <a
                    data-testid={`export-result-${e.id}`}
                    href={journeyHref(
                      "dataset-report",
                      { organizationId, projectId, datasetId: e.dataset_id },
                      locale,
                    )}
                  >
                    {tr("openReport")}
                    {e.dataset_version !== null
                      ? ` (${tr("version").toLowerCase()} ${num(e.dataset_version)})`
                      : ""}
                  </a>
                ) : (
                  tr("notRecorded")
                ),
            },
          ]}
        />
        {r.exportsNext !== null
          ? partial(
              `${tr("partialBefore")} ${num(r.exports.length)} ${tr("exportsPartialAfter")}`,
              "exports-partial",
            )
          : null}
        {r.exports.some((e) => e.source_changed_since_export === true) ? (
          <p data-testid="exports-next">{tr("nextSourceChanged")}</p>
        ) : null}
      </>
    );
  })();

  return (
    <div
      lang={lang}
      dir={dir}
      data-testid="dataset-report"
      style={{ overflowWrap: "anywhere", minInlineSize: 0, maxInlineSize: "100%" }}
    >
      {/* Narrow screens: each table row becomes a labelled card (section 72.1 "responsive
          summary/details on mobile"); DataTable already labels every cell with data-label. */}
      <style>{NARROW_TABLES}</style>
      <Breadcrumbs
        locale={locale}
        items={[{ label: tr("home"), href: "/" }, { label: tr("title") }]}
      />
      <h1>{tr("title")}</h1>
      {dataset.state === "ok" ? (
        <p style={{ fontSize: "var(--font-title, 1.25rem)", fontWeight: 600 }}>
          <bdi data-testid="report-dataset-label">
            {dataset.value.name} {ver(dataset.value.version)}
          </bdi>
        </p>
      ) : null}
      <p>{tr("intro")}</p>
      <Button data-testid="reload-all" onClick={loadAll}>
        {tr("reload")}
      </Button>
      {section("dataset", "datasetHeading", datasetBody)}
      {section("lineage", "lineageHeading", lineageBody)}
      {section("quality", "qualityHeading", qualityBody)}
      {section("mapping", "mappingHeading", mappingBody)}
      {section("splits", "splitsHeading", splitsBody)}
      {section("review", "reviewHeading", reviewBody)}
    </div>
  );
}
