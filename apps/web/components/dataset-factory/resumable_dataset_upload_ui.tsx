/**
 * Resumable dataset upload UI (FTF-0501-UI, child slice of FTF-0501;
 * Section 8.1, 67.1 "Multipart resumable upload", 72.2).
 *
 * Consumes only the five frozen FTF-0501 routes
 * (`apps/api/app/datasets/direct_object_storage_upload_routes.py`,
 * `build_direct_upload_router`):
 *
 *   POST .../projects/{project_id}/upload-sessions                  create
 *   GET  .../projects/{project_id}/upload-sessions/{id}              read
 *   GET  .../projects/{project_id}/upload-sessions/{id}/parts        list parts (resume)
 *   POST .../projects/{project_id}/upload-sessions/{id}/part-urls    presigned PUT URLs
 *   POST .../projects/{project_id}/upload-sessions/{id}/finalize     verify + create Dataset
 *
 * Acceptance ("Use direct short-lived private multipart upload with
 * finalize byte/hash/type checks and resumable UI", Section 48/503):
 *
 * - A real file picker: dataset purpose and declared content type are an
 *   explicit choice (the server's own closed vocabularies), never inferred
 *   from the file name.
 * - Per-part progress, driven by the real part plan the server returns
 *   (`part_size_bytes`/`part_count` on the session) -- this file never
 *   re-derives that layout. A part counts as uploaded only after a 2xx PUT
 *   of its bytes (or after the real `GET .../parts` listing says so).
 * - Pause/resume after a page reload or a network drop: the *only* source
 *   of truth for what is already uploaded is the real `GET .../parts`
 *   listing. A reload resumes from a small, non-sensitive draft record
 *   (organization, project, connection, session id + declared fields +
 *   file name) kept in `localStorage`; resuming always re-lists parts
 *   first and only ever requests URLs for the part numbers that listing
 *   does not already show -- never a blanket re-upload of every part.
 *
 * Round 2 (class-closing, UI CHECKLIST):
 *
 * (a) Every reply is parsed strictly: a wrong JSON type, a value outside an
 *     enum or a missing required field makes the reply "malformed" -- a
 *     visible state with no upload, resume, re-check or finalize control.
 * (b) Every reply is bound to what was sent: the create reply to the
 *     declared fields and the project/connection props; a resumed session
 *     to the draft; the parts listing to the session's part plan; each
 *     presigned grant to the part requested (PUT, content length = slice
 *     size, one storage origin); the finalize Dataset to the session and
 *     the name sent. A field that differs is malformed, never an upload
 *     into -- or a "Dataset created." for -- something never asked for.
 * (c) Identity: the draft key and the draft itself carry organization,
 *     project and connection; the inner component is keyed on all four
 *     props, so any prop change discards in-flight state, and a stale
 *     async continuation stops at its next await.
 * (d) No simulated progress or success: "Dataset created." appears only
 *     for a 201 whose Dataset body is fully bound; a thrown fetch, a 2xx
 *     with the wrong status or an unbound body is never success.
 * (e) Typed errors (Law 17): 5xx, 401/403, non-JSON bodies and unknown
 *     codes are retryable and keep the draft; only the server's own known
 *     terminal codes (session closed, rejected, expired) clear it.
 *     `dataset_version_conflict` keeps the session resumable; resuming a
 *     verified session shows a visible terminal state.
 *
 * Negative acceptance / Section 72.2 ("secrets/datasets never go to
 * localStorage"; presigned URLs "held in memory only"):
 *
 * - Presigned part URLs are state local to one upload run and are never
 *   written to `localStorage`, not even transiently.
 * - The file's bytes are never written to `localStorage`; resuming after a
 *   reload requires the user to re-pick the file, and the freshly computed
 *   SHA-256 of that reselected file must equal the draft's own declared
 *   value before any part is re-requested.
 *
 * Scope disclosed, not hidden (same precedent as `model_catalog_ui.tsx`,
 * `model_to_artifact_mapping_ui.tsx`, `capability_compatibility_ui.tsx`):
 * this repository has no Next.js `app/` page tree yet (FTF-H029), so this
 * component is UNWIRED (Law 6/7). Proof is a DOM-level Vitest spec plus a
 * real-API spec that runs this component against the real router on
 * PostgreSQL 16 and SeaweedFS in CI; the browser path from `/` waits on
 * FTF-H029.
 */

import { useEffect, useRef, useState, type ReactNode } from "react";

import { Button, Dialog, isServerFailure, serverFailureText, useRequestAnnouncer } from "../ui";
import { dirFor, type Locale, phrase, resolveLocale } from "../ui/phrases";
import { rbacText } from "../ui/rbac";
import { journeyHref } from "./journey_href";
import { ERRORS_0501, M0501, purposeLabel0501, type M0501Key } from "./strings_0501";

// Redeclared from the server's own closed vocabularies (no shared TS/Python
// contract package for domain enums exists yet -- see this file's docstring).
export const ALLOWED_PURPOSES = [
  "training",
  "validation",
  "held_out_evaluation",
  "candidate_development",
  "baseline_only",
] as const;
export type UploadPurpose = (typeof ALLOWED_PURPOSES)[number];

export const SUPPORTED_CONTENT_TYPES = [
  "application/json",
  "application/jsonl",
  "application/x-ndjson",
  "text/csv",
  "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
] as const;
export type UploadContentType = (typeof SUPPORTED_CONTENT_TYPES)[number];

export const SESSION_STATUSES = ["open", "verified", "rejected", "expired"] as const;
export type UploadSessionStatus = (typeof SESSION_STATUSES)[number];

export interface UploadSession {
  id: string;
  project_id: string;
  dataset_source_connection_id: string;
  purpose: UploadPurpose;
  status: UploadSessionStatus;
  declared_size_bytes: number;
  declared_sha256: string;
  declared_content_type: UploadContentType;
  rejection_reason: string | null;
  created_at: string;
  expires_at: string;
  finalized_at: string | null;
  part_size_bytes: number;
  part_count: number;
}

export interface UploadedPart {
  part_number: number;
  size_bytes: number;
}

export interface PartsListing {
  part_size_bytes: number;
  part_count: number;
  parts: UploadedPart[];
}

export interface PartUrlGrant {
  part_number: number;
  method: "PUT";
  url: string;
  content_length: number;
  expires_at: string;
}

export interface UploadedDataset {
  id: string;
  organization_id: string;
  project_id: string;
  name: string;
  version: number;
  purpose: UploadPurpose;
  upload_session_id: string;
  verified_sha256: string;
  verified_size_bytes: number;
  created_by: string;
  created_at: string;
}

interface Draft {
  organizationId: string;
  projectId: string;
  datasetSourceConnectionId: string;
  uploadSessionId: string;
  purpose: UploadPurpose;
  declaredSizeBytes: number;
  declaredSha256: string;
  declaredContentType: UploadContentType;
  fileName: string;
}

export interface ResumableDatasetUploadUIProps {
  apiBaseUrl: string;
  organizationId: string;
  projectId: string;
  datasetSourceConnectionId: string;
  /** Optional pin of the object-storage origin presigned URLs must target
   * (for example `https://s3.example.com`). When set, a grant for any other
   * origin is malformed. Independently of this prop, every grant of one
   * upload must share a single origin. */
  storageOrigin?: string;
  /** Standard-phrase language; "ar" renders right-to-left. */
  locale?: Locale;
}

function trimBase(apiBaseUrl: string): string {
  return apiBaseUrl.replace(/\/$/, "");
}

export function sessionsUrl(apiBaseUrl: string, organizationId: string, projectId: string): string {
  return `${trimBase(apiBaseUrl)}/api/v1/organizations/${organizationId}/projects/${projectId}/upload-sessions`;
}

export function sessionUrl(
  apiBaseUrl: string,
  organizationId: string,
  projectId: string,
  uploadSessionId: string,
): string {
  return `${sessionsUrl(apiBaseUrl, organizationId, projectId)}/${uploadSessionId}`;
}

export function partsUrl(
  apiBaseUrl: string,
  organizationId: string,
  projectId: string,
  uploadSessionId: string,
): string {
  return `${sessionUrl(apiBaseUrl, organizationId, projectId, uploadSessionId)}/parts`;
}

export function partUrlsUrl(
  apiBaseUrl: string,
  organizationId: string,
  projectId: string,
  uploadSessionId: string,
): string {
  return `${sessionUrl(apiBaseUrl, organizationId, projectId, uploadSessionId)}/part-urls`;
}

export function finalizeUrl(
  apiBaseUrl: string,
  organizationId: string,
  projectId: string,
  uploadSessionId: string,
): string {
  return `${sessionUrl(apiBaseUrl, organizationId, projectId, uploadSessionId)}/finalize`;
}

// ---------------------------------------------------------------------------
// Strict parsing and binding (UI CHECKLIST a, b)
// ---------------------------------------------------------------------------

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const SHA256_PATTERN = /^[0-9a-f]{64}$/;

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isUuid(value: unknown): value is string {
  return typeof value === "string" && UUID_PATTERN.test(value);
}

function isPositiveInt(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 1;
}

function isNonEmptyString(value: unknown): value is string {
  return typeof value === "string" && value.length > 0;
}

function isTimestamp(value: unknown): value is string {
  return typeof value === "string" && value.length > 0 && !Number.isNaN(Date.parse(value));
}

function oneOf<T extends string>(values: readonly T[], value: unknown): value is T {
  return typeof value === "string" && (values as readonly string[]).includes(value);
}

function sameId(a: string, b: string): boolean {
  return a.toLowerCase() === b.toLowerCase();
}

/** A session reply, or null when any field has the wrong type, is outside
 * its enum, is missing, or the part plan is not self-consistent. */
export function parseUploadSession(body: unknown): UploadSession | null {
  if (!isRecord(body)) return null;
  if (!isUuid(body.id)) return null;
  if (!isUuid(body.project_id)) return null;
  if (!isUuid(body.dataset_source_connection_id)) return null;
  if (!oneOf(ALLOWED_PURPOSES, body.purpose)) return null;
  if (!oneOf(SESSION_STATUSES, body.status)) return null;
  if (!isPositiveInt(body.declared_size_bytes)) return null;
  if (typeof body.declared_sha256 !== "string" || !SHA256_PATTERN.test(body.declared_sha256)) {
    return null;
  }
  if (!oneOf(SUPPORTED_CONTENT_TYPES, body.declared_content_type)) return null;
  if (body.rejection_reason !== null && typeof body.rejection_reason !== "string") return null;
  if (!isTimestamp(body.created_at)) return null;
  if (!isTimestamp(body.expires_at)) return null;
  if (body.finalized_at !== null && !isTimestamp(body.finalized_at)) return null;
  if (!isPositiveInt(body.part_size_bytes)) return null;
  if (!isPositiveInt(body.part_count)) return null;
  if (body.part_count !== Math.ceil(body.declared_size_bytes / body.part_size_bytes)) return null;
  return {
    id: body.id,
    project_id: body.project_id,
    dataset_source_connection_id: body.dataset_source_connection_id,
    purpose: body.purpose,
    status: body.status,
    declared_size_bytes: body.declared_size_bytes,
    declared_sha256: body.declared_sha256,
    declared_content_type: body.declared_content_type,
    rejection_reason: body.rejection_reason,
    created_at: body.created_at,
    expires_at: body.expires_at,
    finalized_at: body.finalized_at,
    part_size_bytes: body.part_size_bytes,
    part_count: body.part_count,
  };
}

export interface SessionExpectation {
  id?: string;
  projectId: string;
  datasetSourceConnectionId: string;
  purpose: string;
  declaredSizeBytes: number;
  declaredSha256: string;
  declaredContentType: string;
  status?: UploadSessionStatus;
}

/** The ONE binding function for a session reply: every field the request (or
 * the draft) carried must come back unchanged. */
export function sessionMatches(session: UploadSession, expected: SessionExpectation): boolean {
  return (
    (expected.id === undefined || sameId(session.id, expected.id)) &&
    sameId(session.project_id, expected.projectId) &&
    sameId(session.dataset_source_connection_id, expected.datasetSourceConnectionId) &&
    session.purpose === expected.purpose &&
    session.declared_size_bytes === expected.declaredSizeBytes &&
    session.declared_sha256 === expected.declaredSha256 &&
    session.declared_content_type === expected.declaredContentType &&
    (expected.status === undefined || session.status === expected.status)
  );
}

/** The exact byte range (half-open) of one part, from the session's own
 * real `part_size_bytes`/`part_count`/`declared_size_bytes` -- the last
 * part holds the remainder, same as the server's `plan_parts`. This file
 * never invents its own part-size default. */
export function partByteRange(
  partNumber: number,
  partSizeBytes: number,
  partCount: number,
  declaredSizeBytes: number,
): { start: number; end: number } {
  const start = (partNumber - 1) * partSizeBytes;
  const end = partNumber === partCount ? declaredSizeBytes : start + partSizeBytes;
  return { start, end };
}

function expectedPartSize(session: UploadSession, partNumber: number): number {
  const { start, end } = partByteRange(
    partNumber,
    session.part_size_bytes,
    session.part_count,
    session.declared_size_bytes,
  );
  return end - start;
}

/** A parts listing, or null when malformed or not bound to the session's own
 * part plan (plan, part numbers within 1..part_count, unique, each part's
 * size equal to the plan's size for that part). */
export function parsePartsListing(body: unknown, session: UploadSession): UploadedPart[] | null {
  if (!isRecord(body)) return null;
  if (body.part_size_bytes !== session.part_size_bytes) return null;
  if (body.part_count !== session.part_count) return null;
  if (!Array.isArray(body.parts)) return null;
  const seen = new Set<number>();
  const parts: UploadedPart[] = [];
  for (const item of body.parts as unknown[]) {
    if (!isRecord(item)) return null;
    if (!isPositiveInt(item.part_number) || item.part_number > session.part_count) return null;
    if (!isPositiveInt(item.size_bytes)) return null;
    if (seen.has(item.part_number)) return null;
    if (item.size_bytes !== expectedPartSize(session, item.part_number)) return null;
    seen.add(item.part_number);
    parts.push({ part_number: item.part_number, size_bytes: item.size_bytes });
  }
  return parts;
}

/** The grants for exactly the part numbers requested, or null. Every grant
 * must be a PUT to an absolute http(s) URL without embedded credentials,
 * share one origin with the others (and equal `pinnedOrigin` when set), and
 * carry a content length equal to its slice. */
export function parsePartUrlGrants(
  body: unknown,
  requested: number[],
  session: UploadSession,
  pinnedOrigin: string | null,
): { grants: PartUrlGrant[]; origin: string } | null {
  if (!isRecord(body) || !Array.isArray(body.parts)) return null;
  if (body.parts.length !== requested.length || requested.length === 0) return null;
  const wanted = new Set(requested);
  const seen = new Set<number>();
  const grants: PartUrlGrant[] = [];
  let origin: string | null = pinnedOrigin;
  for (const item of body.parts as unknown[]) {
    if (!isRecord(item)) return null;
    if (!isPositiveInt(item.part_number) || !wanted.has(item.part_number)) return null;
    if (seen.has(item.part_number)) return null;
    if (item.method !== "PUT") return null;
    if (typeof item.url !== "string") return null;
    if (item.content_length !== expectedPartSize(session, item.part_number)) return null;
    if (!isTimestamp(item.expires_at)) return null;
    let parsed: URL;
    try {
      parsed = new URL(item.url);
    } catch {
      return null;
    }
    if (parsed.protocol !== "https:" && parsed.protocol !== "http:") return null;
    if (parsed.username !== "" || parsed.password !== "") return null;
    if (origin === null) origin = parsed.origin;
    if (parsed.origin !== origin) return null;
    seen.add(item.part_number);
    grants.push({
      part_number: item.part_number,
      method: "PUT",
      url: item.url,
      content_length: item.content_length,
      expires_at: item.expires_at,
    });
  }
  if (origin === null) return null;
  return { grants, origin };
}

export interface DatasetExpectation {
  organizationId: string;
  session: UploadSession;
  datasetName: string;
}

/** The finalize Dataset, or null when any field has the wrong type or is
 * missing, or when it is not bound to this organization, project, session
 * and the name sent. */
export function parseUploadedDataset(
  body: unknown,
  expected: DatasetExpectation,
): UploadedDataset | null {
  if (!isRecord(body)) return null;
  if (!isUuid(body.id)) return null;
  if (!isUuid(body.organization_id)) return null;
  if (!isUuid(body.project_id)) return null;
  if (!isNonEmptyString(body.name)) return null;
  if (!isPositiveInt(body.version)) return null;
  if (!oneOf(ALLOWED_PURPOSES, body.purpose)) return null;
  if (!isUuid(body.upload_session_id)) return null;
  if (typeof body.verified_sha256 !== "string" || !SHA256_PATTERN.test(body.verified_sha256)) {
    return null;
  }
  if (!isPositiveInt(body.verified_size_bytes)) return null;
  if (!isNonEmptyString(body.created_by)) return null;
  if (!isTimestamp(body.created_at)) return null;
  const { session } = expected;
  if (!sameId(body.organization_id, expected.organizationId)) return null;
  if (!sameId(body.project_id, session.project_id)) return null;
  if (body.name !== expected.datasetName) return null;
  if (body.purpose !== session.purpose) return null;
  if (!sameId(body.upload_session_id, session.id)) return null;
  if (body.verified_sha256 !== session.declared_sha256) return null;
  if (body.verified_size_bytes !== session.declared_size_bytes) return null;
  return {
    id: body.id,
    organization_id: body.organization_id,
    project_id: body.project_id,
    name: body.name,
    version: body.version,
    purpose: body.purpose,
    upload_session_id: body.upload_session_id,
    verified_sha256: body.verified_sha256,
    verified_size_bytes: body.verified_size_bytes,
    created_by: body.created_by,
    created_at: body.created_at,
  };
}

/** Every part number 1..partCount that `uploaded` (from the real `GET
 * .../parts` listing) does not already contain -- the only calculation
 * this file performs to decide what to request next. */
export function missingPartNumbers(partCount: number, uploaded: UploadedPart[]): number[] {
  const have = new Set(uploaded.map((part) => part.part_number));
  const missing: number[] = [];
  for (let n = 1; n <= partCount; n += 1) {
    if (!have.has(n)) missing.push(n);
  }
  return missing;
}

// ---------------------------------------------------------------------------
// Draft (localStorage): organization, project, connection and declared fields
// only. Secrets, part URLs and file bytes never pass through here (72.2).
// ---------------------------------------------------------------------------

export function draftStorageKey(
  organizationId: string,
  projectId: string,
  datasetSourceConnectionId: string,
): string {
  return `sovra.ftf0501.upload-draft.${organizationId}.${projectId}.${datasetSourceConnectionId}`;
}

function loadDraft(
  key: string,
  organizationId: string,
  projectId: string,
  datasetSourceConnectionId: string,
): Draft | null {
  try {
    const raw = window.localStorage.getItem(key);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    if (!isRecord(parsed)) return null;
    if (
      typeof parsed.organizationId !== "string" ||
      typeof parsed.projectId !== "string" ||
      typeof parsed.datasetSourceConnectionId !== "string" ||
      !sameId(parsed.organizationId, organizationId) ||
      !sameId(parsed.projectId, projectId) ||
      !sameId(parsed.datasetSourceConnectionId, datasetSourceConnectionId) ||
      !isUuid(parsed.uploadSessionId) ||
      !oneOf(ALLOWED_PURPOSES, parsed.purpose) ||
      !isPositiveInt(parsed.declaredSizeBytes) ||
      typeof parsed.declaredSha256 !== "string" ||
      !SHA256_PATTERN.test(parsed.declaredSha256) ||
      !oneOf(SUPPORTED_CONTENT_TYPES, parsed.declaredContentType) ||
      typeof parsed.fileName !== "string"
    ) {
      return null;
    }
    return {
      organizationId: parsed.organizationId,
      projectId: parsed.projectId,
      datasetSourceConnectionId: parsed.datasetSourceConnectionId,
      uploadSessionId: parsed.uploadSessionId,
      purpose: parsed.purpose,
      declaredSizeBytes: parsed.declaredSizeBytes,
      declaredSha256: parsed.declaredSha256,
      declaredContentType: parsed.declaredContentType,
      fileName: parsed.fileName,
    };
  } catch {
    return null;
  }
}

function saveDraft(key: string, draft: Draft): void {
  try {
    window.localStorage.setItem(key, JSON.stringify(draft));
  } catch {
    // Best effort only: a storage quota/denial here must not block the
    // real upload, which is driven by the server's own session state.
  }
}

function clearDraft(key: string): void {
  try {
    window.localStorage.removeItem(key);
  } catch {
    // Same as above: never block on this.
  }
}

function readBlobAsArrayBuffer(blob: Blob): Promise<ArrayBuffer> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result as ArrayBuffer);
    reader.onerror = () => reject(reader.error ?? new Error("file read failed"));
    reader.readAsArrayBuffer(blob);
  });
}

export async function sha256Hex(blob: Blob): Promise<string> {
  const buffer = await readBlobAsArrayBuffer(blob);
  const digest = await crypto.subtle.digest("SHA-256", buffer);
  return Array.from(new Uint8Array(digest))
    .map((byte) => byte.toString(16).padStart(2, "0"))
    .join("");
}

const MAX_PART_URLS_PER_REQUEST = 100;

function chunk<T>(items: T[], size: number): T[][] {
  const out: T[][] = [];
  for (let i = 0; i < items.length; i += size) out.push(items.slice(i, i + size));
  return out;
}

// ---------------------------------------------------------------------------
// Typed HTTP failures (UI CHECKLIST e, Law 17)
// ---------------------------------------------------------------------------

// The certified English text of each typed code (strings_0501.ts holds both languages).
const ERROR_MESSAGES: Record<string, string> = Object.fromEntries(
  Object.entries(ERRORS_0501).map(([code, m]) => [code, m.en]),
);

// Codes after which the server has closed (or never had) the session: the
// draft no longer points at anything resumable.
const CLOSED_CODES = new Set([
  "upload_session_not_open",
  "not_found",
  "size_mismatch",
  "sha256_mismatch",
  "content_type_mismatch",
  "part_size_mismatch",
  "unexpected_part",
  "unsupported_content_type",
  "unsafe_archive",
  "source_revoked",
  "verification_mismatch",
]);

type FailureKind =
  | "closed"
  | "expired"
  | "incomplete"
  | "conflict"
  | "storage_unavailable"
  | "refused"
  | "retryable";

interface Failure {
  kind: FailureKind;
  message: string;
  /** FTF-0501-F1: the same message in both languages (`message` is its English, as certified). */
  text: Txt;
}

/** FTF-0501-F1: a message in both languages. English is a plain string, exactly as certified;
 * Arabic may hold nodes (server data isolated in <bdi>). */
export type Txt = { en: ReactNode; ar: ReactNode };

const arNumber = (n: number): string => new Intl.NumberFormat("ar").format(n);

/** `{name}` placeholders: English gets the plain values; Arabic numbers in Arabic formatting and
 * strings (server data) in <bdi>. */
function txt(key: M0501Key, vars: Record<string, string | number> = {}): Txt {
  const en = M0501[key].en.replace(/\{(\w+)\}/g, (whole, name: string) =>
    Object.hasOwn(vars, name) ? String(vars[name]) : whole,
  );
  const parts: ReactNode[] = [];
  M0501[key].ar.split(/(\{\w+\})/).forEach((piece, i) => {
    const m = /^\{(\w+)\}$/.exec(piece);
    if (m && Object.hasOwn(vars, m[1]!)) {
      const v = vars[m[1]!]!;
      parts.push(typeof v === "number" ? arNumber(v) : <bdi key={i}>{v}</bdi>);
    } else if (piece) parts.push(piece);
  });
  return { en, ar: <>{parts}</> };
}

function codeText(detail: string): Txt | null {
  const m = Object.hasOwn(ERRORS_0501, detail) ? ERRORS_0501[detail] : undefined;
  return m ? { en: m.en, ar: m.ar } : null;
}

/** An unrecognised server code under Arabic: the localized "unexpected answer", the code once, as
 * data. (English keeps the certified wording, which never named the code.) */
function unexpected(code: string): ReactNode {
  // FTF-0501-F3: the code sits inside the sentence, before its full stop.
  return (
    <>
      {M0501.unexpectedAnswer.ar.replace(/\.$/, "")} (<bdi>{code}</bdi>).
    </>
  );
}

/** `{name}` placeholders filled with data isolated in <bdi>, in both languages. */
function txtData(key: M0501Key, vars: Record<string, string>): Txt {
  const fill = (template: string): ReactNode => (
    <>
      {template.split(/(\{\w+\})/).map((piece, i) => {
        const m = /^\{(\w+)\}$/.exec(piece);
        return m && Object.hasOwn(vars, m[1]!) ? <bdi key={i}>{vars[m[1]!]}</bdi> : piece;
      })}
    </>
  );
  return { en: fill(M0501[key].en), ar: fill(M0501[key].ar) };
}

// FTF-0501-F4 (N1) / FTF-UX07: an access refusal (signed out, another tenant, no permission, a
// failed security check) names its recovery from the shared map in components/ui, never "retry".
function accessRecovery(detail: string | null): Txt | null {
  const en = rbacText(detail, "en");
  const ar = rbacText(detail, "ar");
  return en === null || ar === null ? null : { en, ar };
}

function describeText(status: number, detail: string | null): Txt {
  const known = detail === null ? null : (codeText(detail) ?? accessRecovery(detail));
  if (known) return known;
  // FTF-LOOP-2-T-W2: a 5xx whose code this screen does not map (or that carries none) is the shared
  // server text (busy, unavailable or generic), never the raw code. Only the wording: the
  // failure's kind (retry, resume) is decided by classifyFailure as before.
  if (isServerFailure(status)) {
    return {
      en: serverFailureText(status, detail, "en"),
      ar: serverFailureText(status, detail, "ar"),
    };
  }
  const base = txt("requestFailed", { status });
  return detail === null
    ? base
    : {
        en: base.en,
        // FTF-0501-F3: two sentences, not run together.
        ar: (
          <>
            {base.ar}. {unexpected(detail)}
          </>
        ),
      };
}

async function readDetail(response: Response): Promise<string | null> {
  try {
    const body: unknown = await response.json();
    if (isRecord(body) && typeof body.detail === "string") return body.detail;
  } catch {
    // fall through: a non-JSON body carries no typed code
  }
  return null;
}

function describeFailure(status: number, detail: string | null): string {
  if (detail !== null && ERROR_MESSAGES[detail] !== undefined) return ERROR_MESSAGES[detail];
  const access = accessRecovery(detail);
  return access ? (access.en as string) : `request failed (${status}); this can be retried`;
}

/** Only the server's own known (status, code) pairs are terminal or typed.
 * Everything else -- 5xx, 401/403/429, a non-JSON body, an unknown code, a
 * known code on an unexpected status -- is retryable and keeps all state. */
export function classifyFailure(status: number, detail: string | null): Failure {
  const message = describeFailure(status, detail);
  const text = describeText(status, detail);
  if (detail === null) return { kind: "retryable", message, text };
  if (status === 410 && detail === "upload_expired") return { kind: "expired", message, text };
  if (status === 503 && (detail === "storage_unavailable" || detail === "storage_not_configured")) {
    return { kind: "storage_unavailable", message, text };
  }
  if (status === 409 && detail === "upload_incomplete")
    return { kind: "incomplete", message, text };
  if (status === 409 && detail === "dataset_version_conflict")
    return { kind: "conflict", message, text };
  if (status === 409 && detail === "upload_session_not_open")
    return { kind: "closed", message, text };
  if (status === 404 && detail === "not_found") return { kind: "closed", message, text };
  if (status === 422 && CLOSED_CODES.has(detail)) return { kind: "closed", message, text };
  if (
    (status === 400 && (detail === "invalid_body" || detail === "invalid_part_numbers")) ||
    (status === 403 && (detail === "purpose_forbidden" || detail === "purpose_not_granted")) ||
    (status === 409 && detail === "not_an_upload_source")
  ) {
    return { kind: "refused", message, text };
  }
  return { kind: "retryable", message, text };
}

function networkErrorMessage(caught: unknown, write: boolean): Txt {
  const reason = caught instanceof Error && caught.message ? caught.message : "unknown error";
  // English: the certified text. Arabic: what kind of failure it was, in Arabic -- never the
  // browser's or the JSON parser's English; an unreadable reply to a WRITE never says nothing
  // changed (the request may have been recorded).
  const ar: ReactNode =
    caught instanceof SyntaxError
      ? M0501[write ? "unreadableWrite" : "unreadableRead"].ar
      : M0501.networkError.ar.replace(
          "{reason}",
          caught instanceof TypeError ? M0501.unreachable.ar : M0501.unknownError.ar,
        );
  // FTF-0501-F3: English names the cause too (it showed the browser's raw text); any other
  // thrown error keeps its own message in English.
  const en =
    caught instanceof SyntaxError
      ? M0501[write ? "unreadableWrite" : "unreadableRead"].en
      : caught instanceof TypeError
        ? `network error: ${M0501.unreachable.en}`
        : `network error: ${reason}`;
  return { en, ar };
}

const MALFORMED_MESSAGE: Txt = { en: M0501.malformed.en, ar: M0501.malformed.ar };

type Phase =
  | "idle"
  | "resumable"
  | "creating"
  | "uploading"
  | "interrupted"
  | "ready_to_finalize"
  | "finalizing"
  | "accepted"
  | "already_verified"
  | "incomplete"
  | "conflict"
  | "finalize_retry"
  | "expired"
  | "rejected"
  | "storage_unavailable"
  | "malformed";

/** FTF-0501-F3: after an action, focus goes to the new step's outcome (never <body>). */
function stepFocusTarget(phase: Phase, hasError: boolean): string {
  switch (phase) {
    case "idle":
      return hasError ? "upload-error-text" : "upload-purpose-select";
    case "resumable":
      return hasError ? "upload-resume-error" : "upload-resume-text";
    case "creating":
    case "uploading":
      return "upload-progress-text";
    case "interrupted":
      return "upload-interrupted-text";
    case "ready_to_finalize":
      return "upload-all-parts-uploaded";
    case "finalizing":
      return "upload-finalizing-text";
    case "accepted":
      return "upload-accepted-text";
    case "already_verified":
      return "upload-already-verified-text";
    case "incomplete":
      return "upload-incomplete-text";
    case "conflict":
      return "upload-conflict-text";
    case "finalize_retry":
      return "upload-finalize-retry-text";
    case "expired":
      return "upload-expired-text";
    case "rejected":
      return "upload-rejected-text";
    case "storage_unavailable":
      return "upload-storage-unavailable-text";
    case "malformed":
      return "upload-malformed-text";
  }
}

const FINALIZE_PHASES: readonly Phase[] = [
  "ready_to_finalize",
  "incomplete",
  "conflict",
  "finalize_retry",
  "storage_unavailable",
];

export function ResumableDatasetUploadUI(props: ResumableDatasetUploadUIProps) {
  // Identity (UI CHECKLIST c): any change of API base, organization, project
  // or connection remounts the inner component, discarding every draft,
  // session, file and in-flight result of the previous identity.
  return (
    <UploadInner
      key={`${props.apiBaseUrl}|${props.organizationId}|${props.projectId}|${props.datasetSourceConnectionId}|${props.storageOrigin ?? ""}`}
      {...props}
    />
  );
}

function UploadInner({
  apiBaseUrl,
  organizationId,
  projectId,
  datasetSourceConnectionId,
  storageOrigin,
  locale = "en",
}: ResumableDatasetUploadUIProps) {
  const storageKey = draftStorageKey(organizationId, projectId, datasetSourceConnectionId);

  const [phase, setPhase] = useState<Phase>("idle");
  const [resumableDraft, setResumableDraft] = useState<Draft | null>(null);
  const [confirmingAbandon, setConfirmingAbandon] = useState(false);
  // FTF-UX02 round-2 pre-review round 1 (CONFIRM-FOCUS-ON-CONFIRM): confirming abandon used to
  // close the dialog AND discard the whole "resumable" section (the dialog's own trigger button
  // included) in the same update, so the Dialog's close-focus had nowhere live to land and focus
  // fell through to `<body>`. `pendingAbandon` defers the actual reset to a dedicated effect that
  // runs only after the dialog has cleanly closed on its own (while the trigger is still mounted),
  // and `needsFocusOnIdle` then moves focus to the fresh form's first control once IT has mounted.
  const [pendingAbandon, setPendingAbandon] = useState(false);
  const [needsFocusOnIdle, setNeedsFocusOnIdle] = useState(false);
  const [purpose, setPurpose] = useState<UploadPurpose>(ALLOWED_PURPOSES[0]);
  const [contentType, setContentType] = useState<UploadContentType>(SUPPORTED_CONTENT_TYPES[0]);
  const [file, setFile] = useState<File | null>(null);
  const [session, setSession] = useState<UploadSession | null>(null);
  const [uploadedParts, setUploadedParts] = useState<number[]>([]);
  const [errorMessage, setErrorMessage] = useState<Txt | null>(null);
  // FTF-0501-F1: English renders exactly the certified strings; Arabic the translations.
  const lang = resolveLocale(locale);
  const say = (t: Txt): ReactNode => (lang === "ar" ? t.ar : t.en);
  const t = (key: M0501Key, vars?: Record<string, string | number>): ReactNode =>
    say(txt(key, vars));
  const [dataset, setDataset] = useState<UploadedDataset | null>(null);
  const [datasetName, setDatasetName] = useState("");

  const aliveRef = useRef(true);
  const busyRef = useRef(false);
  const originRef = useRef<string | null>(storageOrigin ?? null);
  const abandonTriggerRef = useRef<HTMLElement | null>(null);

  useEffect(() => {
    aliveRef.current = true;
    const draft = loadDraft(storageKey, organizationId, projectId, datasetSourceConnectionId);
    if (draft) {
      setResumableDraft(draft);
      setPhase("resumable");
    }
    return () => {
      aliveRef.current = false;
    };
    // Runs once per identity (the parent keys this component on it).
  }, [storageKey, organizationId, projectId, datasetSourceConnectionId]);

  // Step 1: once the dialog has actually closed (confirmingAbandon became false) after the
  // destructive button requested it, finish the reset. This runs in its own effect so the dialog's
  // own close -- and Radix's close-focus handling, with the trigger button still mounted -- happens
  // first, cleanly, instead of racing the section swap.
  useEffect(() => {
    if (!pendingAbandon || confirmingAbandon) return;
    setPendingAbandon(false);
    resetToIdle();
    setNeedsFocusOnIdle(true);
  }, [pendingAbandon, confirmingAbandon]);

  // Step 2: once the fresh "idle" form has actually mounted, move focus to its first control
  // (NN/g H3/WCAG 2.4.3: a destructive confirm must not strand focus on <body>).
  useEffect(() => {
    if (!needsFocusOnIdle || phase !== "idle") return;
    setNeedsFocusOnIdle(false);
    document.querySelector<HTMLElement>('[data-testid="upload-purpose-select"]')?.focus();
  }, [needsFocusOnIdle, phase]);

  // FTF-0501-F3 (WCAG 2.4.3): every action unmounts the control it was started from, so focus
  // follows the step. A user action arms it; then each new phase -- and each new error in the same
  // phase -- moves focus to that step's outcome (stepFocusTarget). Nothing moves before the user
  // has acted (the first render keeps the page's own focus).
  const rootRef = useRef<HTMLDivElement>(null);
  const focusArmed = useRef(false);
  const lastFocused = useRef<{ phase: Phase; error: Txt | null } | null>(null);
  useEffect(() => {
    if (!focusArmed.current) return;
    const previous = lastFocused.current;
    const newError = errorMessage !== null && errorMessage !== previous?.error;
    if (previous && previous.phase === phase && !newError) return;
    lastFocused.current = { phase, error: errorMessage };
    const target =
      rootRef.current?.querySelector<HTMLElement>(
        `[data-testid="${stepFocusTarget(phase, errorMessage !== null)}"]`,
      ) ??
      (phase === "ready_to_finalize"
        ? rootRef.current?.querySelector<HTMLElement>('[data-testid="upload-dataset-name-input"]')
        : null);
    // Never take focus from somewhere else on the page: only from <body> (a control that just
    // unmounted) or from inside this component.
    const active = document.activeElement;
    const ours = !active || active === document.body || !!rootRef.current?.contains(active);
    if (target && ours && active !== target) target.focus();
  }, [phase, errorMessage]);

  // FTF-0501-F3 (WCAG 4.1.3): the progress is announced politely and throttled -- at the start,
  // each time another quarter of the parts is done, and at the end -- never once per part.
  const [announcedDone, setAnnouncedDone] = useState<number | null>(null);
  // FTF-UX07: the progress is said through the shared announcer -- one region, always mounted, at
  // body level (never inside the aria-busy section or a subtree a modal hides).
  const announcer = useRequestAnnouncer("upload-progress-announce");

  async function exclusive(run: () => Promise<void>) {
    if (busyRef.current) return;
    focusArmed.current = true;
    busyRef.current = true;
    try {
      await run();
    } finally {
      busyRef.current = false;
    }
  }

  function resetToIdle() {
    clearDraft(storageKey);
    setResumableDraft(null);
    setSession(null);
    setUploadedParts([]);
    setFile(null);
    setDatasetName("");
    setErrorMessage(null);
    originRef.current = storageOrigin ?? null;
    setPhase("idle");
  }

  function showMalformed() {
    setErrorMessage(MALFORMED_MESSAGE);
    setPhase("malformed");
  }

  /** A failed read or upload step on an existing session. Retryable failures
   * keep the draft and offer Resume; terminal ones clear it. */
  function applyUploadFailure(failure: Failure) {
    setErrorMessage(failure.text);
    if (failure.kind === "expired") {
      clearDraft(storageKey);
      setPhase("expired");
    } else if (failure.kind === "closed") {
      clearDraft(storageKey);
      setPhase("rejected");
    } else {
      setPhase("interrupted");
    }
  }

  async function uploadMissingParts(activeSession: UploadSession, activeFile: File) {
    setPhase("uploading");
    setErrorMessage(null);
    try {
      const partsResponse = await fetch(
        partsUrl(apiBaseUrl, organizationId, projectId, activeSession.id),
        { method: "GET", credentials: "include" },
      );
      if (!aliveRef.current) return;
      if (!partsResponse.ok) {
        const detail = await readDetail(partsResponse);
        if (!aliveRef.current) return;
        applyUploadFailure(classifyFailure(partsResponse.status, detail));
        return;
      }
      const listing =
        partsResponse.status === 200
          ? parsePartsListing(await partsResponse.json().catch(() => null), activeSession)
          : null;
      if (!aliveRef.current) return;
      if (listing === null) {
        showMalformed();
        return;
      }
      const uploaded = new Set(listing.map((part) => part.part_number));
      const missing = missingPartNumbers(activeSession.part_count, listing);
      setUploadedParts([...uploaded]);

      for (const batch of chunk(missing, MAX_PART_URLS_PER_REQUEST)) {
        const grantResponse = await fetch(
          partUrlsUrl(apiBaseUrl, organizationId, projectId, activeSession.id),
          {
            method: "POST",
            credentials: "include",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ part_numbers: batch }),
          },
        );
        if (!aliveRef.current) return;
        if (!grantResponse.ok) {
          const detail = await readDetail(grantResponse);
          if (!aliveRef.current) return;
          applyUploadFailure(classifyFailure(grantResponse.status, detail));
          return;
        }
        const parsed =
          grantResponse.status === 200
            ? parsePartUrlGrants(
                await grantResponse.json().catch(() => null),
                batch,
                activeSession,
                originRef.current,
              )
            : null;
        if (!aliveRef.current) return;
        if (parsed === null) {
          showMalformed();
          return;
        }
        originRef.current = parsed.origin;
        for (const grant of parsed.grants) {
          const { start, end } = partByteRange(
            grant.part_number,
            activeSession.part_size_bytes,
            activeSession.part_count,
            activeSession.declared_size_bytes,
          );
          const slice = activeFile.slice(start, end);
          // Presigned storage URL: no app credentials ever go here, and
          // the URL itself is used only in memory, never persisted.
          const putResponse = await fetch(grant.url, { method: "PUT", body: slice });
          if (!aliveRef.current) return;
          if (!putResponse.ok) {
            setErrorMessage(
              txt("partFailed", { part: grant.part_number, status: putResponse.status }),
            );
            setPhase("interrupted");
            return;
          }
          // Counted only after a 2xx PUT of this part's bytes.
          uploaded.add(grant.part_number);
          setUploadedParts([...uploaded]);
        }
      }
      if (uploaded.size !== activeSession.part_count) {
        setErrorMessage(txt("notEveryPart"));
        setPhase("interrupted");
        return;
      }
      setPhase("ready_to_finalize");
    } catch (caught) {
      // A thrown fetch is a dropped connection, not a rejection: the
      // session and its draft both stay in place so Resume can continue.
      if (!aliveRef.current) return;
      setErrorMessage(networkErrorMessage(caught, true));
      setPhase("interrupted");
    }
  }

  async function startUpload() {
    if (!file) {
      setErrorMessage(txt("chooseFile"));
      return;
    }
    setPhase("creating");
    setErrorMessage(null);
    try {
      const declaredSha256 = await sha256Hex(file);
      if (!aliveRef.current) return;
      const sent = {
        dataset_source_connection_id: datasetSourceConnectionId,
        purpose,
        declared_size_bytes: file.size,
        declared_sha256: declaredSha256,
        declared_content_type: contentType,
      };
      const response = await fetch(sessionsUrl(apiBaseUrl, organizationId, projectId), {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(sent),
      });
      if (!aliveRef.current) return;
      if (!response.ok) {
        const detail = await readDetail(response);
        if (!aliveRef.current) return;
        setErrorMessage(classifyFailure(response.status, detail).text);
        setPhase("idle");
        return;
      }
      const created =
        response.status === 201
          ? parseUploadSession(await response.json().catch(() => null))
          : null;
      if (!aliveRef.current) return;
      if (
        created === null ||
        !sessionMatches(created, {
          projectId,
          datasetSourceConnectionId,
          purpose: sent.purpose,
          declaredSizeBytes: sent.declared_size_bytes,
          declaredSha256: sent.declared_sha256,
          declaredContentType: sent.declared_content_type,
          status: "open",
        })
      ) {
        showMalformed();
        return;
      }
      setSession(created);
      saveDraft(storageKey, {
        organizationId,
        projectId,
        datasetSourceConnectionId,
        uploadSessionId: created.id,
        purpose: created.purpose,
        declaredSizeBytes: created.declared_size_bytes,
        declaredSha256: created.declared_sha256,
        declaredContentType: created.declared_content_type,
        fileName: file.name,
      });
      await uploadMissingParts(created, file);
    } catch (caught) {
      if (!aliveRef.current) return;
      setErrorMessage(networkErrorMessage(caught, true));
      setPhase("idle");
    }
  }

  /** Read the session and route by its server-side status. `pickedFile` is
   * only needed to continue an open session. */
  async function loadSessionFromDraft(
    draft: Draft,
    pickedFile: File | null,
    fallbackPhase: Phase,
  ): Promise<void> {
    const response = await fetch(
      sessionUrl(apiBaseUrl, organizationId, projectId, draft.uploadSessionId),
      { method: "GET", credentials: "include" },
    );
    if (!aliveRef.current) return;
    if (!response.ok) {
      const detail = await readDetail(response);
      if (!aliveRef.current) return;
      const failure = classifyFailure(response.status, detail);
      setErrorMessage(failure.text);
      if (failure.kind === "closed") {
        clearDraft(storageKey);
        setPhase("rejected");
      } else if (failure.kind === "expired") {
        clearDraft(storageKey);
        setPhase("expired");
      } else {
        // Retryable: the draft stays and the user can try again.
        setPhase(fallbackPhase);
      }
      return;
    }
    const current =
      response.status === 200 ? parseUploadSession(await response.json().catch(() => null)) : null;
    if (!aliveRef.current) return;
    if (
      current === null ||
      !sessionMatches(current, {
        id: draft.uploadSessionId,
        projectId: draft.projectId,
        datasetSourceConnectionId: draft.datasetSourceConnectionId,
        purpose: draft.purpose,
        declaredSizeBytes: draft.declaredSizeBytes,
        declaredSha256: draft.declaredSha256,
        declaredContentType: draft.declaredContentType,
      })
    ) {
      showMalformed();
      return;
    }
    if (current.status === "verified") {
      clearDraft(storageKey);
      setErrorMessage(null);
      setPhase("already_verified");
      return;
    }
    if (current.status === "expired") {
      clearDraft(storageKey);
      setErrorMessage(codeText("upload_expired"));
      setPhase("expired");
      return;
    }
    if (current.status === "rejected") {
      clearDraft(storageKey);
      const reason = current.rejection_reason;
      setErrorMessage(
        reason === null
          ? txt("rejectedNoReason")
          : (codeText(reason) ?? txtData("rejectedUnknown", { code: reason })),
      );
      setPhase("rejected");
      return;
    }
    setSession(current);
    if (pickedFile) {
      setFile(pickedFile);
      setResumableDraft(null);
      await uploadMissingParts(current, pickedFile);
    } else {
      setPhase(fallbackPhase);
    }
  }

  async function resumeFromDraft(pickedFile: File) {
    if (!resumableDraft) return;
    setErrorMessage(null);
    setPhase("creating");
    try {
      const recomputed = await sha256Hex(pickedFile);
      if (!aliveRef.current) return;
      if (
        recomputed !== resumableDraft.declaredSha256 ||
        pickedFile.size !== resumableDraft.declaredSizeBytes
      ) {
        setErrorMessage(txt("fileMismatch"));
        setPhase("resumable");
        return;
      }
      await loadSessionFromDraft(resumableDraft, pickedFile, "resumable");
    } catch (caught) {
      if (!aliveRef.current) return;
      setErrorMessage(networkErrorMessage(caught, false));
      setPhase("resumable");
    }
  }

  async function checkStatus() {
    if (!session) return;
    setErrorMessage(null);
    try {
      await loadSessionFromDraft(
        {
          organizationId,
          projectId,
          datasetSourceConnectionId,
          uploadSessionId: session.id,
          purpose: session.purpose,
          declaredSizeBytes: session.declared_size_bytes,
          declaredSha256: session.declared_sha256,
          declaredContentType: session.declared_content_type,
          fileName: file?.name ?? "",
        },
        file,
        phase,
      );
    } catch (caught) {
      if (!aliveRef.current) return;
      setErrorMessage(networkErrorMessage(caught, false));
      setPhase(phase);
    }
  }

  function leaveMalformed() {
    const draft = loadDraft(storageKey, organizationId, projectId, datasetSourceConnectionId);
    setErrorMessage(null);
    setSession(null);
    setUploadedParts([]);
    setFile(null);
    originRef.current = storageOrigin ?? null;
    if (draft) {
      setResumableDraft(draft);
      setPhase("resumable");
    } else {
      setPhase("idle");
    }
  }

  async function finalize() {
    if (!session || !sameId(session.project_id, projectId)) return;
    const name = datasetName.trim();
    if (!name) return;
    setPhase("finalizing");
    setErrorMessage(null);
    try {
      const response = await fetch(finalizeUrl(apiBaseUrl, organizationId, projectId, session.id), {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ dataset_name: name }),
      });
      if (!aliveRef.current) return;
      if (response.ok) {
        // "Dataset created." only for a 201 whose Dataset is bound to this
        // organization, project, session and the name sent.
        const bound =
          response.status === 201
            ? parseUploadedDataset(await response.json().catch(() => null), {
                organizationId,
                session,
                datasetName: name,
              })
            : null;
        if (!aliveRef.current) return;
        if (bound === null) {
          // The finalize may or may not have taken effect; keep the draft and
          // let the user re-read the session (read-only) to find out.
          showMalformed();
          return;
        }
        setDataset(bound);
        setPhase("accepted");
        clearDraft(storageKey);
        return;
      }
      const detail = await readDetail(response);
      if (!aliveRef.current) return;
      const failure = classifyFailure(response.status, detail);
      setErrorMessage(failure.text);
      switch (failure.kind) {
        case "incomplete":
          setPhase("incomplete"); // session stays open and resumable; draft is kept.
          return;
        case "conflict":
          setPhase("conflict"); // session stays open; choose another name; draft is kept.
          return;
        case "storage_unavailable":
          setPhase("storage_unavailable"); // session stays open server-side; draft is kept.
          return;
        case "expired":
          clearDraft(storageKey);
          setPhase("expired");
          return;
        case "closed":
          clearDraft(storageKey);
          setPhase("rejected");
          return;
        default:
          // refused (bad name) or retryable (5xx, 401/403, non-JSON, unknown
          // code): nothing is known to have closed -- keep everything.
          setPhase("finalize_retry");
      }
    } catch (caught) {
      if (!aliveRef.current) return;
      setErrorMessage(networkErrorMessage(caught, true));
      setPhase("finalize_retry");
    }
  }

  const partCount = session?.part_count ?? 0;
  const uploadedCount = uploadedParts.length;
  const allPartsUploaded = partCount > 0 && uploadedCount >= partCount;
  const isFinalizing = phase === "finalizing";
  const running = phase === "creating" || phase === "uploading";
  useEffect(() => {
    if (!running) {
      setAnnouncedDone(null);
      return;
    }
    if (!partCount) return;
    const quarter = (n: number) => Math.floor((n * 4) / partCount);
    setAnnouncedDone((prev) =>
      prev === null || quarter(uploadedCount) > quarter(prev) || uploadedCount === partCount
        ? uploadedCount
        : prev,
    );
  }, [running, uploadedCount, partCount]);
  useEffect(() => {
    if (!running || announcedDone === null || !partCount) {
      announcer.start();
      return;
    }
    // Plain text for the live region, numbers in the page's language.
    const n = (v: number) => (lang === "ar" ? arNumber(v) : String(v));
    announcer.finish(
      M0501.progress[lang].replace("{done}", n(announcedDone)).replace("{total}", n(partCount)),
    );
    // `announcer` only uses refs and a state setter.
  }, [running, announcedDone, partCount, lang]);

  function startNewUpload() {
    focusArmed.current = true;
    resetToIdle();
  }
  const newUploadButton = (
    <Button data-testid="upload-new-button" onClick={startNewUpload}>
      {t("newUpload")}
    </Button>
  );

  return (
    <div
      ref={rootRef}
      data-testid="resumable-dataset-upload-ui"
      aria-label={M0501.region[lang]}
      lang={lang}
      dir={dirFor(locale)}
      // FTF-0501-F1: long unbroken names and codes wrap instead of widening the page (WCAG 1.4.10).
      style={{ overflowWrap: "anywhere", minInlineSize: 0, maxInlineSize: "100%" }}
    >
      {phase === "resumable" && resumableDraft && (
        <section data-testid="upload-resume-banner">
          <p data-testid="upload-resume-text" tabIndex={-1}>
            {phrase("resumeBannerBeforeName", locale)} &quot;
            <bdi>{resumableDraft.fileName}</bdi>&quot; {phrase("resumeBannerAfterName", locale)}
          </p>
          {errorMessage && (
            <p role="alert" data-testid="upload-resume-error" tabIndex={-1}>
              {errorMessage && say(errorMessage)}
            </p>
          )}
          <label>
            {t("originalFile")}{" "}
            <input
              type="file"
              data-testid="upload-resume-file-input"
              onChange={(event) => {
                const picked = event.target.files?.[0];
                if (picked) void exclusive(() => resumeFromDraft(picked));
              }}
            />
          </label>
          <Dialog
            open={confirmingAbandon}
            onOpenChange={setConfirmingAbandon}
            title={phrase("abandonConfirmTitle", locale)}
            description={phrase("abandonConfirmBody", locale)}
            locale={locale}
            data-testid="upload-abandon-confirm"
            restoreFocusTo={abandonTriggerRef.current}
          >
            <div style={{ display: "flex", gap: "var(--space-2)", justifyContent: "flex-end" }}>
              <Button
                variant="secondary"
                data-testid="upload-abandon-cancel-button"
                onClick={() => setConfirmingAbandon(false)}
              >
                {phrase("keepDraft", locale)}
              </Button>
              <Button
                variant="danger"
                data-testid="upload-abandon-confirm-button"
                onClick={() => {
                  setPendingAbandon(true);
                  setConfirmingAbandon(false);
                }}
              >
                {phrase("abandonDraft", locale)}
              </Button>
            </div>
          </Dialog>
          {/* Stays mounted while the dialog is open (the overlay already blocks interacting with
              it -- never `disabled` either: disabling a FOCUSED control blurs it synchronously,
              a browser behaviour, before any capture of it could run). `abandonTriggerRef`
              captures this exact DOM node at click time and hands it to `Dialog` as
              `restoreFocusTo` -- Radix's own default close-focus target only works when the
              opener is its own `Dialog.Trigger`; confirmed empirically (real Chromium,
              ftf_ux02_browser.spec.ts) that without this, focus lands on `<body>` on close. */}
          <Button
            variant="secondary"
            data-testid="upload-abandon-draft-button"
            onClick={(event) => {
              abandonTriggerRef.current = event.currentTarget;
              setConfirmingAbandon(true);
            }}
          >
            {phrase("abandonDraftAction", locale)}
          </Button>
        </section>
      )}

      {phase === "idle" && (
        <section data-testid="upload-form">
          {errorMessage && (
            <p role="alert" data-testid="upload-error-text" tabIndex={-1}>
              {errorMessage && say(errorMessage)}
            </p>
          )}
          <label>
            {t("purpose")}
            <select
              data-testid="upload-purpose-select"
              // FTF-0501-F1: a long option (a spreadsheet MIME type) must not widen the page.
              style={{ maxInlineSize: "100%" }}
              value={purpose}
              onChange={(event) => setPurpose(event.target.value as UploadPurpose)}
            >
              {ALLOWED_PURPOSES.map((value) => (
                <option key={value} value={value}>
                  {purposeLabel0501(value, lang)}
                </option>
              ))}
            </select>
          </label>
          <label>
            {t("contentType")}
            <select
              data-testid="upload-content-type-select"
              // FTF-0501-F1: a long option (a spreadsheet MIME type) must not widen the page.
              style={{ maxInlineSize: "100%" }}
              value={contentType}
              onChange={(event) => setContentType(event.target.value as UploadContentType)}
            >
              {SUPPORTED_CONTENT_TYPES.map((value) => (
                <option key={value} value={value}>
                  {value}
                </option>
              ))}
            </select>
          </label>
          {/* FTF-0501-F1: the file input had no accessible name (axe `label`, critical). */}
          <label>
            {t("file")}{" "}
            <input
              type="file"
              data-testid="upload-file-input"
              onChange={(event) => setFile(event.target.files?.[0] ?? null)}
            />
          </label>
          <Button
            data-testid="upload-start-button"
            disabled={!file}
            onClick={() => void exclusive(startUpload)}
          >
            {t("start")}
          </Button>
        </section>
      )}

      {(phase === "creating" || phase === "uploading") && (
        <section data-testid="upload-progress" aria-busy="true">
          <p data-testid="upload-progress-text" tabIndex={-1}>
            {partCount
              ? t("progress", { done: uploadedCount, total: partCount })
              : lang === "ar"
                ? M0501.progress.ar
                    .replace("{done}", arNumber(uploadedCount))
                    .replace("{total}", "?")
                : `Uploaded ${uploadedCount} of ? parts.`}
          </p>
          <div
            role="progressbar"
            aria-label={phrase("uploadProgress", locale)}
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={partCount ? Math.floor((uploadedCount / partCount) * 100) : 0}
          />
        </section>
      )}
      {/* FTF-0501-F3: the progress announcer sits outside the aria-busy section, so assistive
          technology does not hold its updates back. */}
      {announcer.region}

      {phase === "interrupted" && session && (
        <section data-testid="upload-interrupted">
          <p data-testid="upload-interrupted-text" tabIndex={-1}>
            {t("interrupted", { done: uploadedCount, total: partCount })}
          </p>
          {errorMessage && (
            <p role="alert" data-testid="upload-interrupted-reason">
              {errorMessage && say(errorMessage)}
            </p>
          )}
          <button
            type="button"
            data-testid="upload-resume-button"
            onClick={() => file && void exclusive(() => uploadMissingParts(session, file))}
          >
            {t("resume")}
          </button>
        </section>
      )}

      {FINALIZE_PHASES.includes(phase) ? (
        <section data-testid="upload-finalize">
          {allPartsUploaded && phase !== "incomplete" && (
            // FTF-0501-F4: announced once, when the parts finish; after a finalize failure it is
            // plain text beside the retry alert, not said again.
            <p
              role={phase === "ready_to_finalize" ? "status" : undefined}
              data-testid="upload-all-parts-uploaded"
              tabIndex={-1}
            >
              {t("allUploaded")}
            </p>
          )}
          {(!allPartsUploaded || phase === "incomplete") && session && (
            <button
              type="button"
              data-testid="upload-recheck-parts-button"
              onClick={() => file && void exclusive(() => uploadMissingParts(session, file))}
            >
              {t("recheck")}
            </button>
          )}
          <label>
            {t("datasetName")}
            <input
              type="text"
              data-testid="upload-dataset-name-input"
              value={datasetName}
              onChange={(event) => setDatasetName(event.target.value)}
            />
          </label>
          <Button
            data-testid="upload-finalize-button"
            busy={isFinalizing}
            disabled={!datasetName.trim()}
            onClick={() => void exclusive(finalize)}
          >
            {t("finalize")}
          </Button>
        </section>
      ) : null}

      {phase === "finalizing" && (
        <p role="status" data-testid="upload-finalizing-text" tabIndex={-1}>
          {t("finalizing")}
        </p>
      )}

      {phase === "accepted" && dataset && (
        <section data-testid="upload-accepted">
          {/* FTF-0501-F4: only the outcome is the status; the link and button after it are not
              read as part of the announcement. */}
          <div role="status" data-testid="upload-accepted-status">
            <p data-testid="upload-accepted-text" tabIndex={-1}>
              {t("created")}
            </p>
            <p data-testid="upload-accepted-dataset-id">
              <bdi>{dataset.id}</bdi>
            </p>
          </div>
          <p>
            <a
              data-testid="upload-open-report"
              href={journeyHref(
                "dataset-report",
                { organizationId, projectId, datasetId: dataset.id },
                locale,
              )}
            >
              {t("openReport")}
            </a>
          </p>
          {newUploadButton}
        </section>
      )}

      {phase === "already_verified" && (
        <>
          <p role="status" data-testid="upload-already-verified-text" tabIndex={-1}>
            {t("alreadyVerified")}
          </p>
          {newUploadButton}
        </>
      )}

      {phase === "malformed" && (
        <section data-testid="upload-malformed">
          <p role="alert" data-testid="upload-malformed-text" tabIndex={-1}>
            {errorMessage && say(errorMessage)}
          </p>
          {session && (
            <button
              type="button"
              data-testid="upload-check-status-button"
              onClick={() => void exclusive(checkStatus)}
            >
              {t("checkStatus")}
            </button>
          )}
          <Button
            data-testid="upload-malformed-back-button"
            onClick={() => {
              focusArmed.current = true;
              leaveMalformed();
            }}
          >
            {t("back")}
          </Button>
        </section>
      )}

      {phase === "incomplete" && (
        <p role="alert" data-testid="upload-incomplete-text" tabIndex={-1}>
          {errorMessage && say(errorMessage)}
        </p>
      )}
      {phase === "conflict" && (
        <p role="alert" data-testid="upload-conflict-text" tabIndex={-1}>
          {errorMessage && say(errorMessage)}
        </p>
      )}
      {phase === "finalize_retry" && (
        <>
          <p role="alert" data-testid="upload-finalize-retry-text" tabIndex={-1}>
            {errorMessage && say(errorMessage)}
          </p>
          <button
            type="button"
            data-testid="upload-check-status-button"
            onClick={() => void exclusive(checkStatus)}
          >
            {t("checkStatus")}
          </button>
        </>
      )}
      {phase === "expired" && (
        <>
          <p role="alert" data-testid="upload-expired-text" tabIndex={-1}>
            {errorMessage ? say(errorMessage) : t("expiredFallback")}
          </p>
          {newUploadButton}
        </>
      )}
      {phase === "rejected" && (
        <>
          <p role="alert" data-testid="upload-rejected-text" tabIndex={-1}>
            {errorMessage && say(errorMessage)}
          </p>
          {newUploadButton}
        </>
      )}
      {phase === "storage_unavailable" && (
        <p role="alert" data-testid="upload-storage-unavailable-text" tabIndex={-1}>
          {errorMessage && say(errorMessage)}
        </p>
      )}
    </div>
  );
}
