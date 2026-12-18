/**
 * Export approved records (FTF-0520-P3; Sections 8-10, 77.5-77.6, 80.1-80.4), mounted by the
 * dataset review screen once the queue is ready. All through the Factory's FTF-R006-P4 routes:
 *
 *   GET  .../reviews/{queue}/exports?limit&after     every export (scan, stated cap)
 *   POST .../reviews/{queue}/exports                 {target_purpose, dataset_name}, Idempotency-Key
 *
 * The form is rendered only for workspace_admin / organization_admin (the role the screen read
 * from FTF-0520-P2a's my-role, render-only); a forced request still gets the route's 403.
 *
 * Idempotency (Law 17). One key per confirmed attempt. A pending export (503 with the `pending`
 * row) or a lost reply keeps the attempt: "Resume the export" re-sends the SAME key and body, so
 * the server continues the same export or replays its stored outcome; nothing is duplicated. A
 * failed export (409 with the `failed` row) and a refusal end the attempt. A success is shown
 * only when the reply is a completed export of THIS queue with the purpose and name sent.
 * `source_changed_since_export` is the server's, read at list time; a changed export reads
 * "Validation required", never a silent fine.
 */

import { useCallback, useEffect, useId, useRef, useState, type ReactElement } from "react";

import {
  AlertMessage,
  Button,
  DataTable,
  Dialog,
  EmptyState,
  StatusBadge,
  kindForStatus,
  networkError,
  uiError,
  useSingleFlight,
  type UiError,
  DATABASE_BUSY,
  isServerFailure,
  serverError,
  serverFailureText,
} from "../ui";
import { type Locale } from "../ui/phrases";
import { Malformed, Refused, detailOf, must, send, type Refusal } from "./review_http";
import { reviewError, tR, type MRKey } from "./strings_0520_review";

export const EXPORT_PAGE = 200;
export const EXPORT_SCAN_PAGES = 5;
export const DATASET_NAME_MAX = 200;
export const TARGET_PURPOSES = ["training", "validation", "candidate_development"] as const;

const seg = encodeURIComponent;
export const exportsUrl = (reviews: string, q: string, after: string | null = null) =>
  `${reviews}/${seg(q)}/exports?limit=${EXPORT_PAGE}${after ? `&after=${seg(after)}` : ""}`;
export const createExportUrl = (reviews: string, q: string) => `${reviews}/${seg(q)}/exports`;

const PURPOSE_LABEL: Record<(typeof TARGET_PURPOSES)[number], MRKey> = {
  training: "purposeTraining",
  validation: "purposeValidation",
  candidate_development: "purposeCandidateDevelopment",
};

type Rec = Record<string, unknown>;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const SHA = /^[0-9a-f]{64}$/;
const isRec = (v: unknown): v is Rec => typeof v === "object" && v !== null && !Array.isArray(v);
const isStr = (v: unknown): v is string => typeof v === "string";
const isUuid = (v: unknown): v is string => isStr(v) && UUID.test(v);
const isCount = (v: unknown): v is number =>
  typeof v === "number" && Number.isSafeInteger(v) && v >= 0;
const orNull =
  <T,>(f: (v: unknown) => v is T) =>
  (v: unknown): v is T | null =>
    v === null || f(v);
const same = (a: string, b: string) => a.toLowerCase() === b.toLowerCase();

export interface ExportRow {
  id: string;
  status: "pending" | "completed" | "failed";
  target_purpose: string;
  target_dataset_name: string;
  failure_code: string | null;
  last_error: string | null;
  record_count: number | null;
  content_sha256: string | null;
  dataset_id: string | null;
  dataset_version: number | null;
  source_changed_since_export: boolean | null;
}

export function parseExport(v: unknown, queueId: string): ExportRow | null {
  if (!isRec(v)) return null;
  const get = (k: string) => (v[k] === undefined ? null : v[k]);
  const ok =
    isUuid(v.id) &&
    isStr(v.queue_id) &&
    same(v.queue_id, queueId) &&
    (v.status === "pending" || v.status === "completed" || v.status === "failed") &&
    isStr(v.target_purpose) &&
    isStr(v.target_dataset_name) &&
    orNull(isStr)(get("failure_code")) &&
    orNull(isStr)(get("last_error")) &&
    orNull(isCount)(get("record_count")) &&
    orNull((x): x is string => isStr(x) && SHA.test(x))(get("content_sha256")) &&
    orNull(isUuid)(get("dataset_id")) &&
    orNull(isCount)(get("dataset_version")) &&
    (v.source_changed_since_export === null ||
      typeof v.source_changed_since_export === "boolean") &&
    // A completed export names its dataset and content; a pending or failed one does not.
    (v.status !== "completed" ||
      (isUuid(v.dataset_id) && isStr(v.content_sha256) && isCount(v.record_count)));
  if (!ok) return null;
  return {
    id: v.id as string,
    status: v.status as ExportRow["status"],
    target_purpose: v.target_purpose as string,
    target_dataset_name: v.target_dataset_name as string,
    failure_code: get("failure_code") as string | null,
    last_error: get("last_error") as string | null,
    record_count: get("record_count") as number | null,
    content_sha256: get("content_sha256") as string | null,
    dataset_id: get("dataset_id") as string | null,
    dataset_version: get("dataset_version") as number | null,
    source_changed_since_export: v.source_changed_since_export as boolean | null,
  };
}

export function parseExportPage(
  v: unknown,
  queueId: string,
): { items: ExportRow[]; next: string | null } | null {
  if (!isRec(v) || !Array.isArray(v.items) || !orNull(isUuid)(v.next_after)) return null;
  const items: ExportRow[] = [];
  for (const raw of v.items) {
    const row = parseExport(raw, queueId);
    if (row === null) return null;
    items.push(row);
  }
  return { items, next: v.next_after as string | null };
}

/** The dataset name as sent: trimmed, 1..200 code points, or null. */
export function sentName(raw: string): string | null {
  const t = raw.trim();
  const n = [...t].length;
  return n >= 1 && n <= DATASET_NAME_MAX ? t : null;
}

/** A fresh Idempotency-Key from the platform CSPRNG (the route accepts `[A-Za-z0-9._:-]{8,128}`). */
export function newExportKey(): string {
  const bytes = crypto.getRandomValues(new Uint8Array(16));
  return `ftf0520-${Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("")}`;
}

interface Attempt {
  key: string;
  body: { target_purpose: string; dataset_name: string };
}
type Outcome =
  | { kind: "none" }
  | { kind: "pending" }
  | { kind: "done"; row: ExportRow; replayed: boolean }
  | { kind: "resumable"; lost: boolean; message: string; code: string | null }
  | { kind: "failed"; row: ExportRow | null; code: string | null; status: number }
  | { kind: "refused"; refusal: Refusal }
  | { kind: "unbound" };

type Loaded =
  | { state: "loading" }
  | { state: "ok"; items: ExportRow[]; next: string | null }
  | { state: "refused"; refusal: Refusal }
  | { state: "error"; error: UiError };

export interface ExportSectionProps {
  reviews: string;
  queueId: string;
  canExport: boolean;
  reportHref: (datasetId: string) => string;
  locale: Locale;
  num: (n: number) => string;
}

export function ExportSection({
  reviews,
  queueId,
  canExport,
  reportHref,
  locale,
  num,
}: ExportSectionProps): ReactElement {
  const uid = useId();
  const tr = (k: MRKey) => tR(k, locale);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);
  const seq = useRef(0);
  const [list, setList] = useState<Loaded>({ state: "loading" });
  const [purpose, setPurpose] = useState<string>(TARGET_PURPOSES[0]);
  const [name, setName] = useState("");
  const [touched, setTouched] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [outcome, setOutcome] = useState<Outcome>({ kind: "none" });
  const attempt = useRef<Attempt | null>(null);
  const flight = useSingleFlight();
  const outcomeRef = useRef<HTMLDivElement | null>(null);
  // Where focus goes when the dialog closes: the opener on Cancel / Escape, the outcome region
  // after a confirm (never <body>; NN/g H3, WCAG 2.4.3).
  const [restoreTo, setRestoreTo] = useState<HTMLElement | null>(null);

  const headingRef = useRef<HTMLHeadingElement | null>(null);
  const load = useCallback(
    async (from: { items: ExportRow[]; next: string | null } | null, focus = false) => {
      const n = ++seq.current;
      const latest = () => alive.current && n === seq.current;
      setList({ state: "loading" });
      try {
        let items = [...(from?.items ?? [])];
        let next = from?.next ?? null;
        for (let page = 0; page < EXPORT_SCAN_PAGES; page++) {
          const parsed = parseExportPage(await must(exportsUrl(reviews, queueId, next)), queueId);
          if (parsed === null) throw new Malformed();
          items = [...items, ...parsed.items];
          next = parsed.next;
          if (next === null) break;
        }
        if (latest()) setList({ state: "ok", items, next });
        if (latest() && focus) headingRef.current?.focus();
      } catch (caught) {
        if (!latest()) return;
        if (focus) headingRef.current?.focus();
        if (caught instanceof Refused) setList({ state: "refused", refusal: caught.refusal });
        else if (caught instanceof Malformed)
          setList({ state: "error", error: uiError(tr("malformed")) });
        else setList({ state: "error", error: networkError(caught, locale) });
      }
    },
    [],
  );

  useEffect(() => {
    void load(null);
  }, [load]);

  useEffect(() => {
    // Every outcome, the in-flight one included, takes focus: Resume and Confirm unmount the
    // control that had it, and focus must never fall to <body> (WCAG 2.4.3).
    if (outcome.kind !== "none") outcomeRef.current?.focus();
  }, [outcome]);

  const run = async () => {
    const a = attempt.current;
    if (!a || !flight.begin()) return;
    setOutcome({ kind: "pending" });
    try {
      let reply: Awaited<ReturnType<typeof send>>;
      try {
        reply = await send(createExportUrl(reviews, queueId), {
          method: "POST",
          headers: { "Content-Type": "application/json", "Idempotency-Key": a.key },
          body: JSON.stringify(a.body),
        });
      } catch {
        if (!alive.current) return;
        // Outcome unknown: keep the attempt (same key) so Resume continues or replays it.
        setOutcome({ kind: "resumable", lost: true, message: tr("exportLost"), code: null });
        void load(null);
        return;
      }
      if (!alive.current) return;
      const body = isRec(reply.body) ? reply.body : {};
      const code = detailOf(reply.body);
      if (reply.ok) {
        const row = parseExport(reply.body, queueId);
        const bound =
          row !== null &&
          row.status === "completed" &&
          row.target_purpose === a.body.target_purpose &&
          row.target_dataset_name === a.body.dataset_name;
        if (bound) {
          attempt.current = null;
          setOutcome({ kind: "done", row: row!, replayed: body.replayed === true });
        } else {
          setOutcome({ kind: "unbound" });
        }
      } else if (
        (reply.status === 503 || reply.status === 409) &&
        isRec(body.export) &&
        parseExport(body.export, queueId) === null
      ) {
        // An export row that is not this queue's (or malformed): never a verdict; keep the key.
        setOutcome({ kind: "unbound" });
      } else if (reply.status === 503 && isRec(body.export)) {
        // Claimed, then an outage: the export stays pending and resumes with the same key.
        // The service's own reason ("... Nothing was changed.") would contradict a pending
        // export; the code is kept as a reference only.
        setOutcome({ kind: "resumable", lost: false, message: tr("exportPending"), code });
      } else if (reply.status === 409 && isRec(body.export)) {
        attempt.current = null;
        setOutcome({
          kind: "failed",
          row: parseExport(body.export, queueId),
          code,
          status: reply.status,
        });
      } else if (reply.status === 503 && code === DATABASE_BUSY) {
        // FTF-LOOP-2-T-W: a busy database (the transaction was rolled back): keep the attempt and
        // its Idempotency-Key, so Resume replays this same export instead of starting another.
        setOutcome({
          kind: "resumable",
          lost: false,
          message: serverFailureText(reply.status, code, locale),
          code: null,
        });
      } else if (reply.status >= 500 && code === null) {
        // A 5xx with no code of the route's own (a proxy timeout, a gateway error) says nothing
        // about the export: treat it as a lost reply -- keep the attempt and its key.
        setOutcome({ kind: "resumable", lost: true, message: tr("exportLost"), code: null });
      } else {
        attempt.current = null;
        setOutcome({
          kind: "refused",
          refusal: { code, status: reply.status, blocking: false },
        });
      }
      void load(null);
    } finally {
      flight.end();
    }
  };

  const name1 = sentName(name);
  const nameProblem =
    name1 !== null ? null : name.trim() === "" ? tr("nameRequired") : tr("nameTooLong");
  const busy = outcome.kind === "pending";

  const statusCell = (e: ExportRow) =>
    e.status === "completed" ? (
      <span data-status="completed">
        <span aria-hidden="true">✓ </span>
        {tr("statusCompleted")}
      </span>
    ) : e.status === "failed" ? (
      <span>
        <StatusBadge state="failed" locale={locale} />
        {e.failure_code && reviewError(e.failure_code, locale) ? (
          <> {reviewError(e.failure_code, locale)!.reason}</>
        ) : null}
        {e.failure_code ? (
          <>
            {" "}
            (<bdi>{e.failure_code}</bdi>)
          </>
        ) : null}
      </span>
    ) : (
      // A pending export is incomplete: it reads Queued, never Completed (packet negative).
      <StatusBadge state="queued" locale={locale} />
    );

  // A purpose is shown by its localized label; an unknown code stays visible as data.
  const purposeLabel = (p: string) =>
    p in PURPOSE_LABEL ? tr(PURPOSE_LABEL[p as keyof typeof PURPOSE_LABEL]) : <bdi>{p}</bdi>;

  const reasonOf = (
    code: string | null,
    status: number,
  ): { reason: string; next: string | null; known: boolean; server?: boolean } => {
    const text = code ? reviewError(code, locale) : null;
    if (text) return { reason: text.reason, next: text.next, known: true };
    // FTF-LOOP-2-T-W2: any server-side failure is the shared text with its next step.
    if (isServerFailure(status)) {
      const server = serverError(status, code, locale);
      return {
        reason: server.message,
        next: server.recoveryText ?? null,
        known: true,
        server: true,
      };
    }
    // A code this screen does not know: localized; the code is shown once, on the reference
    // line, in its own <bdi> (P4-F4/F5).
    if (code) return { reason: tr("unexpectedAnswer"), next: null, known: false };
    return { reason: `HTTP ${status}`, next: null, known: false };
  };
  const refLine = (testId: string, code: string) => (
    <p data-testid={testId}>
      {tr("unexpectedNext")} <bdi>{code}</bdi>
    </p>
  );

  // A lost or unbound reply leaves an attempt whose outcome is unknown: a NEW attempt (new key)
  // is refused until it is resumed or explicitly discarded (never two exports by accident).
  const unresolved = (outcome.kind === "resumable" && outcome.lost) || outcome.kind === "unbound";
  const discardButton = (
    <Button
      data-testid="export-discard"
      onClick={() => {
        attempt.current = null;
        setOutcome({ kind: "none" });
        headingRef.current?.focus();
      }}
    >
      {tr("discardAttempt")}
    </Button>
  );
  const openConfirm = (opener: HTMLElement | null) => {
    if (busy || unresolved || nameProblem !== null) return;
    setRestoreTo(opener);
    setConfirming(true);
  };

  const outcomeView = () => {
    if (outcome.kind === "pending")
      return (
        <p role="status" aria-busy="true" data-testid="export-pending">
          {tr("exporting")}
        </p>
      );
    if (outcome.kind === "done")
      return (
        <div data-testid="export-done">
          <p role="status">
            {outcome.replayed ? tr("exportReplayed") : tr("exportDone")}{" "}
            {num(outcome.row.record_count!)} {tr("exportRecords")}{" "}
            <bdi>{outcome.row.target_dataset_name}</bdi>
          </p>
          {outcome.row.dataset_id ? (
            <a href={reportHref(outcome.row.dataset_id)} data-testid="export-done-link">
              {tr("openReport")}
            </a>
          ) : null}
        </div>
      );
    if (outcome.kind === "resumable")
      return (
        <div data-testid="export-resumable" data-lost={outcome.lost ? "true" : "false"}>
          {outcome.lost ? (
            // Outcome unknown: say it may have run, with the verify-state recovery line.
            <AlertMessage error={uiError(outcome.message, "verify-state")} locale={locale} />
          ) : (
            <p role="alert">
              {outcome.message}
              {outcome.code ? (
                <>
                  {" "}
                  (<bdi>{outcome.code}</bdi>)
                </>
              ) : null}
            </p>
          )}
          <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)" }}>
            <Button
              variant="primary"
              data-testid="export-resume"
              disabled={busy}
              onClick={() => void run()}
            >
              {tr("resume")}
            </Button>
            {outcome.lost ? discardButton : null}
          </div>
        </div>
      );
    if (outcome.kind === "failed") {
      const r = reasonOf(outcome.code, outcome.status);
      return (
        <div data-testid="export-failed">
          <p role="alert">
            <StatusBadge state="failed" locale={locale} /> {tr("failedExport")} {r.reason}
            {r.known && !r.server && outcome.code ? (
              <>
                {" "}
                (<bdi>{outcome.code}</bdi>)
              </>
            ) : null}
          </p>
          {r.next ? (
            <p data-testid="export-failed-next">{r.next}</p>
          ) : outcome.code ? (
            refLine("export-failed-next", outcome.code)
          ) : null}
        </div>
      );
    }
    if (outcome.kind === "refused") {
      const r = reasonOf(outcome.refusal.code, outcome.refusal.status);
      if (r.server)
        // FTF-LOOP-2-T-W2: a server-side failure -- the shared text and its own next step, no code
        // and no second next-step line (as the list view below).
        return (
          <div data-testid="export-refused">
            <AlertMessage
              error={{
                ...uiError(`${tr("refusedExport")} ${r.reason}`, "retry"),
                recoveryText: r.next ?? undefined,
              }}
              locale={locale}
            />
          </div>
        );
      return (
        <div data-testid="export-refused">
          <AlertMessage
            error={uiError(
              [
                tr("refusedExport"),
                r.reason,
                r.known && outcome.refusal.code ? `(${outcome.refusal.code})` : null,
              ]
                .filter(Boolean)
                .join(" "),
              // The server answered: an unknown code never gets "check your connection".
              !r.known && kindForStatus(outcome.refusal.status) === "retry"
                ? "verify-state"
                : kindForStatus(outcome.refusal.status),
            )}
            locale={locale}
          />
          {r.next ? (
            <p data-testid="export-refused-next">{r.next}</p>
          ) : outcome.refusal.code ? (
            refLine("export-refused-next", outcome.refusal.code)
          ) : null}
        </div>
      );
    }
    if (outcome.kind === "unbound")
      return (
        <div data-testid="export-unbound">
          <AlertMessage error={uiError(tr("exportUnknown"), "verify-state")} locale={locale} />
          <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)" }}>
            <Button
              variant="primary"
              data-testid="export-resume"
              disabled={busy}
              onClick={() => void run()}
            >
              {tr("resume")}
            </Button>
            {discardButton}
          </div>
        </div>
      );
    return null;
  };

  const listView = () => {
    if (list.state === "loading")
      return (
        <p role="status" aria-busy="true" data-testid="exports-loading">
          {tr("loadingExports")}
        </p>
      );
    if (list.state === "refused" || list.state === "error") {
      const r = list.state === "refused" ? reasonOf(list.refusal.code, list.refusal.status) : null;
      const unknown = list.state === "refused" && r !== null && !r.known ? list.refusal.code : null;
      const error =
        list.state === "error"
          ? list.error
          : r?.server
            ? // FTF-LOOP-2-T-W: a server-side failure -- the shared text and its own next step, no code.
              {
                ...uiError(`${tr("failedExports")} ${r.reason}`, "retry"),
                recoveryText: r.next ?? undefined,
              }
            : uiError(
                [tr("failedExports"), r!.reason]
                  .join(" ")
                  .concat(r!.known && list.refusal.code ? ` (${list.refusal.code})` : ""),
                unknown && kindForStatus(list.refusal.status) === "retry"
                  ? "verify-state"
                  : kindForStatus(list.refusal.status),
              );
      return (
        <div data-testid="exports-error">
          <AlertMessage error={error} locale={locale} />
          {unknown ? refLine("exports-error-ref", unknown) : null}
          <Button data-testid="exports-reload" onClick={() => void load(null, true)}>
            {tr("reload")}
          </Button>
        </div>
      );
    }
    return (
      <>
        <DataTable
          caption={tr("exportsCaption")}
          rows={list.items}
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
              render: (e) => <span data-testid={`export-status-${e.id}`}>{statusCell(e)}</span>,
            },
            {
              key: "target",
              header: tr("colTarget"),
              render: (e) => (
                <span data-testid={`export-target-${e.id}`}>{purposeLabel(e.target_purpose)}</span>
              ),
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
              render: (e) => (e.content_sha256 ? <bdi>{e.content_sha256}</bdi> : tr("notRecorded")),
            },
            {
              key: "changed",
              header: tr("colChanged"),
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
                  <a href={reportHref(e.dataset_id)} data-testid={`export-result-${e.id}`}>
                    {tr("openReport")}
                    {e.dataset_version !== null
                      ? ` (${tr("version")} ${num(e.dataset_version)})`
                      : ""}
                  </a>
                ) : (
                  tr("notRecorded")
                ),
            },
          ]}
        />
        {list.next !== null ? (
          <div data-testid="exports-partial">
            <p>
              <StatusBadge state="validation_required" locale={locale} /> — {tr("partialBefore")}{" "}
              {num(list.items.length)} {tr("exportsPartialAfter")}
            </p>
            <Button data-testid="exports-more" onClick={() => void load(list, true)}>
              {tr("moreExports")}
            </Button>
          </div>
        ) : null}
      </>
    );
  };

  return (
    <section aria-labelledby={`${uid}-h`} data-testid="section-export">
      <h2 id={`${uid}-h`} ref={headingRef} tabIndex={-1}>
        {tr("exportHeading")}
      </h2>
      <p>{tr("exportWhy")}</p>
      {canExport ? (
        <form
          data-testid="export-form"
          onSubmit={(e) => {
            e.preventDefault();
            setTouched(true);
            // Enter in the name field opens the same confirm dialog as the button.
            openConfirm(e.currentTarget.querySelector<HTMLElement>('[data-testid="export-open"]'));
          }}
          style={{ display: "grid", gap: "var(--space-2)", maxInlineSize: "40rem" }}
        >
          <label htmlFor={`${uid}-purpose`}>{tr("targetPurpose")}</label>
          <select
            id={`${uid}-purpose`}
            data-testid="export-purpose"
            value={purpose}
            aria-describedby={`${uid}-purpose-help`}
            onChange={(e) => setPurpose(e.target.value)}
            style={{ minBlockSize: "var(--target-min)" }}
          >
            {TARGET_PURPOSES.map((p) => (
              <option key={p} value={p}>
                {tr(PURPOSE_LABEL[p])}
              </option>
            ))}
          </select>
          <p id={`${uid}-purpose-help`} style={{ margin: 0 }}>
            {tr("targetPurposeHelp")}
          </p>
          <label htmlFor={`${uid}-name`}>{tr("datasetName")}</label>
          <input
            id={`${uid}-name`}
            data-testid="export-name"
            value={name}
            aria-invalid={touched && nameProblem !== null}
            aria-describedby={`${uid}-name-help${touched && nameProblem ? ` ${uid}-name-err` : ""}`}
            onChange={(e) => setName(e.target.value)}
            onBlur={() => setTouched(true)}
            style={{ minBlockSize: "var(--target-min)" }}
          />
          <p id={`${uid}-name-help`} style={{ margin: 0 }}>
            {tr("datasetNameHelp")}
          </p>
          <div aria-live="polite">
            {touched && nameProblem ? (
              <p id={`${uid}-name-err`} data-testid="export-name-error">
                {nameProblem}
              </p>
            ) : null}
          </div>
          <div>
            <Button
              variant="primary"
              data-testid="export-open"
              disabled={busy}
              disabledReason={
                busy ? undefined : unresolved ? tr("resolveFirst") : (nameProblem ?? undefined)
              }
              onClick={(e) => openConfirm(e.currentTarget)}
            >
              {tr("exportAction")}
            </Button>
          </div>
        </form>
      ) : null}
      <div ref={outcomeRef} tabIndex={-1} data-testid="export-outcome">
        {outcomeView()}
      </div>
      {listView()}
      <Dialog
        open={confirming}
        onOpenChange={(open) => {
          if (!open) setConfirming(false);
        }}
        locale={locale}
        title={tr("confirmTitle")}
        restoreFocusTo={restoreTo}
        data-testid="export-dialog"
        description={
          <>
            {tr("confirmBodyBefore")}{" "}
            <strong>
              <bdi data-testid="dialog-name">{name1 ?? ""}</bdi>
            </strong>{" "}
            {tr("confirmBodyMiddle")}{" "}
            <strong>
              <span data-testid="dialog-purpose">{purposeLabel(purpose)}</span>
            </strong>
            . {tr("confirmBodyAfter")}
          </>
        }
      >
        <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)" }}>
          {/* The least destructive control first, so it takes the initial focus: a double
              Enter can never start an irreversible export (H5). */}
          <Button data-testid="export-cancel" onClick={() => setConfirming(false)}>
            {tr("keep")}
          </Button>
          <Button
            variant="primary"
            data-testid="export-confirm"
            onClick={() => {
              if (name1 === null) return;
              // A confirmed export is a NEW attempt with a new key.
              attempt.current = {
                key: newExportKey(),
                body: { target_purpose: purpose, dataset_name: name1 },
              };
              setRestoreTo(outcomeRef.current);
              setConfirming(false);
              void run();
            }}
          >
            {tr("confirmExport")}
          </Button>
        </div>
      </Dialog>
    </section>
  );
}
