/**
 * Dataset review (FTF-0520-P2; Sections 8-10, 67, 72, 77-80; AF-30).
 *
 * The unified Factory screen for reviewing one dataset version's records through the Factory's
 * own FTF-R006 adapter. Argilla is the reused review engine: this screen never links to, frames
 * or embeds Argilla's UI (Sections 77-80); every call goes to the Factory API:
 *
 *   GET  .../reviews?limit&after              find this dataset's queue (scan, stated cap)
 *   POST .../reviews {dataset_id}             queue it, or finish a build left `building`
 *   GET  .../reviews/{q}/items?limit&after_position   the records, text read from Argilla now
 *   POST .../reviews/{q}/responses            the session principal's accept / reject
 *
 * Masked text: an item the role may not see arrives as `{"masked": true, "chars": n}`; only the
 * fact and the length are rendered, so the text is in neither the DOM nor a copy of it, and no
 * decision control is offered for it (the API would refuse `reviewer_not_authorized`).
 *
 * Concurrency: a response carries `expected_version` = the row version the server last showed
 * (0 for a first decision). A stale view is 409 `review_version_conflict`: the conflict is shown
 * and the records are reloaded, never overwritten. A success is shown only when the reply names
 * the record, decision and rationale sent and lands on expected + 1; anything else, and a lost
 * reply, reloads the records and asks the user to check before trying again (Law 17).
 *
 * Every refusal is shown with its reason AND what to do next (REVIEW_ERRORS); setup refusals
 * (Argilla not configured, no approved mapping, quality not clear, reviewer revoked, ...) read
 * "Blocked — reason", never an empty success.
 */

import { useCallback, useEffect, useId, useRef, useState, type ReactElement } from "react";

import {
  AlertMessage,
  Breadcrumbs,
  Button,
  Dialog,
  EmptyState,
  StatusBadge,
  isRbacCode,
  kindForStatus,
  networkError,
  uiError,
  useSingleFlight,
  type UiError,
  isDatabaseBusy,
  serverError,
} from "../ui";
import { dirFor, resolveLocale, type Locale } from "../ui/phrases";
import { Malformed, Refused, detailOf, must, refusalOf, send, type Refusal } from "./review_http";
import { ExportSection } from "./dataset_review_export_ui";
import { journeyHref } from "./journey_href";
import { reviewError, tR, type MRKey } from "./strings_0520_review";

// ---------------------------------------------------------------------------------------------
// URLs and caps
// ---------------------------------------------------------------------------------------------
export const QUEUE_PAGE = 200;
export const QUEUE_SCAN_PAGES = 5;
export const ITEM_PAGE = 50;
export const ITEM_SCAN_PAGES = 4;
export const RATIONALE_MAX = 2000;

const trimBase = (b: string) => b.replace(/\/$/, "");
const seg = encodeURIComponent;
export const reviewsUrl = (api: string, org: string, project: string) =>
  `${trimBase(api)}/api/v1/organizations/${seg(org)}/projects/${seg(project)}/reviews`;
export const queuesUrl = (r: string, after: string | null) =>
  `${r}?limit=${QUEUE_PAGE}${after ? `&after=${seg(after)}` : ""}`;
export const itemsUrl = (r: string, q: string, after: number | null) =>
  `${r}/${seg(q)}/items?limit=${ITEM_PAGE}${after === null ? "" : `&after_position=${after}`}`;
export const responsesUrl = (r: string, q: string) => `${r}/${seg(q)}/responses`;
export const reconcileUrl = (r: string, q: string) => `${r}/${seg(q)}/reconcile`;
export const syncUrl = (r: string) => `${r}/reviewers/sync`;
/** FTF-0520-P2a: the caller's own role, used ONLY to decide what to render. */
export const myRoleUrl = (api: string, org: string, project: string) =>
  `${trimBase(api)}/api/v1/organizations/${seg(org)}/projects/${seg(project)}/my-role`;
export const ADMIN_ROLES = ["workspace_admin", "organization_admin"] as const;
const ROLES = [
  "organization_admin",
  "workspace_admin",
  "ml_engineer",
  "evaluator",
  "approver",
  "viewer",
] as const;

// ---------------------------------------------------------------------------------------------
// Strict parsing
// ---------------------------------------------------------------------------------------------
type Rec = Record<string, unknown>;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const SHA = /^[0-9a-f]{64}$/;
const isRec = (v: unknown): v is Rec => typeof v === "object" && v !== null && !Array.isArray(v);
const isStr = (v: unknown): v is string => typeof v === "string";
const isUuid = (v: unknown): v is string => typeof v === "string" && UUID.test(v);
const isCount = (v: unknown): v is number =>
  typeof v === "number" && Number.isSafeInteger(v) && v >= 0;
const same = (a: string, b: string) => a.toLowerCase() === b.toLowerCase();

export interface Queue {
  id: string;
  dataset_id: string;
  status: string;
  record_count: number;
}

export function parseQueue(v: unknown, projectId: string): Queue | null {
  if (
    !isRec(v) ||
    !isUuid(v.id) ||
    !isUuid(v.project_id) ||
    !same(v.project_id, projectId) ||
    !isUuid(v.dataset_id) ||
    (v.status !== "building" && v.status !== "ready") ||
    !isCount(v.record_count)
  )
    return null;
  return { id: v.id, dataset_id: v.dataset_id, status: v.status, record_count: v.record_count };
}

export function parseQueuePage(
  v: unknown,
  projectId: string,
): { items: Queue[]; next: string | null } | null {
  if (!isRec(v) || !Array.isArray(v.items)) return null;
  if (v.next_after !== null && !isUuid(v.next_after)) return null;
  const items: Queue[] = [];
  for (const raw of v.items) {
    const q = parseQueue(raw, projectId);
    if (q === null) return null;
    items.push(q);
  }
  return { items, next: v.next_after as string | null };
}

export type ItemText =
  { kind: "text"; text: string } | { kind: "masked"; chars: number } | { kind: "none" };

export interface MyResponse {
  decision: "accept" | "reject";
  rationale: string;
  row_version: number;
}

export interface Item {
  id: string;
  record_id: string;
  batch_position: number;
  status: "pending" | "drift";
  drift_reason: string | null;
  text: ItemText;
  my_response: MyResponse | null;
}

function parseText(v: unknown): ItemText | null {
  if (v === null) return { kind: "none" };
  if (isStr(v)) return { kind: "text", text: v };
  if (isRec(v) && v.masked === true && isCount(v.chars) && Object.keys(v).length === 2)
    return { kind: "masked", chars: v.chars };
  return null;
}

function parseMyResponse(v: unknown): MyResponse | null | undefined {
  if (v === null) return null;
  if (
    !isRec(v) ||
    (v.decision !== "accept" && v.decision !== "reject") ||
    !isStr(v.rationale ?? "") ||
    !isCount(v.row_version) ||
    v.row_version < 1
  )
    return undefined;
  return {
    decision: v.decision,
    rationale: (v.rationale ?? "") as string,
    row_version: v.row_version,
  };
}

export function parseItemPage(v: unknown): { items: Item[]; next: number | null } | null {
  if (!isRec(v) || !Array.isArray(v.items)) return null;
  if (v.next_after_position !== null && !isCount(v.next_after_position)) return null;
  const items: Item[] = [];
  for (const raw of v.items) {
    if (!isRec(raw)) return null;
    const text = parseText(raw.text);
    const mine = parseMyResponse(raw.my_response);
    if (
      !isUuid(raw.id) ||
      !isStr(raw.record_id) ||
      raw.record_id === "" ||
      !isCount(raw.batch_position) ||
      (raw.status !== "pending" && raw.status !== "drift") ||
      (raw.drift_reason !== null && raw.drift_reason !== undefined && !isStr(raw.drift_reason)) ||
      text === null ||
      mine === undefined
    )
      return null;
    items.push({
      id: raw.id,
      record_id: raw.record_id,
      batch_position: raw.batch_position,
      status: raw.status,
      drift_reason: (raw.drift_reason ?? null) as string | null,
      text,
      my_response: mine,
    });
  }
  return { items, next: v.next_after_position as number | null };
}

export interface SentResponse {
  recordId: string;
  decision: "accept" | "reject";
  rationale: string;
  expectedVersion: number;
}

/** A recorded decision is shown only when the reply is exactly the decision that was sent. */
export function responseMatches(v: unknown, sent: SentResponse, queueId: string): boolean {
  return (
    isRec(v) &&
    isUuid(v.id) &&
    isStr(v.queue_id) &&
    same(v.queue_id, queueId) &&
    v.record_id === sent.recordId &&
    v.decision === sent.decision &&
    (v.rationale ?? "") === sent.rationale &&
    isStr(v.response_sha256) &&
    SHA.test(v.response_sha256) &&
    v.row_version === sent.expectedVersion + 1
  );
}

export function parseMyRole(v: unknown): string | null {
  return isRec(v) &&
    Object.keys(v).length === 1 &&
    isStr(v.role) &&
    (ROLES as readonly string[]).includes(v.role)
    ? v.role
    : null;
}

export interface ReconcileResult {
  drift: number;
}
export function parseReconcile(v: unknown, queueId: string): ReconcileResult | null {
  if (!isRec(v) || !isStr(v.queue_id) || !same(v.queue_id, queueId) || !Array.isArray(v.drift))
    return null;
  if (!v.drift.every((d) => isRec(d) && isStr(d.reason))) return null;
  return { drift: v.drift.length };
}
export interface SyncResult {
  members: number;
  removed: number;
  revoked: number;
  revocations_completed: number;
}
export function parseSync(v: unknown): SyncResult | null {
  if (!isRec(v)) return null;
  const keys = ["members", "removed", "revoked", "revocations_completed"] as const;
  if (!keys.every((k) => isCount(v[k]))) return null;
  return {
    members: v.members as number,
    removed: v.removed as number,
    revoked: v.revoked as number,
    revocations_completed: v.revocations_completed as number,
  };
}

/** The rationale as sent: trimmed, at most RATIONALE_MAX code points ("" means none). */
export function sentRationale(raw: string): string | null {
  const t = raw.trim();
  return [...t].length <= RATIONALE_MAX ? t : null;
}

// ---------------------------------------------------------------------------------------------
// Fetching
// ---------------------------------------------------------------------------------------------
type Loaded<T> =
  | { state: "loading" }
  | { state: "ok"; value: T }
  | { state: "refused"; refusal: Refusal }
  | { state: "error"; error: UiError };

// ---------------------------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------------------------
export interface DatasetReviewProps {
  apiBaseUrl: string;
  organizationId: string;
  projectId: string;
  datasetId: string;
  locale?: Locale;
}

export function DatasetReview(props: DatasetReviewProps): ReactElement {
  return (
    <ReviewInner
      key={`${props.apiBaseUrl}|${props.organizationId}|${props.projectId}|${props.datasetId}`}
      {...props}
    />
  );
}

interface QueueScan {
  queue: Queue | null;
  checked: number;
  next: string | null;
}
interface Items {
  items: Item[];
  next: number | null;
}
interface Draft {
  decision: "accept" | "reject" | null;
  rationale: string;
}
type Outcome =
  | { kind: "recorded"; decision: "accept" | "reject" }
  | {
      kind: "alert";
      message: string;
      next: string;
      testKind: "conflict" | "refused" | "unknown";
      reference?: string | null;
    };

function ReviewInner({
  apiBaseUrl,
  organizationId,
  projectId,
  datasetId,
  locale = "en",
}: DatasetReviewProps) {
  const lang = resolveLocale(locale);
  const dir = dirFor(locale);
  const uid = useId();
  const tr = (k: MRKey) => tR(k, locale);
  const num = (n: number) => new Intl.NumberFormat(lang).format(n);
  const reviews = reviewsUrl(apiBaseUrl, organizationId, projectId);

  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);
  const seq = useRef<Record<string, number>>({});
  const guard = (name: string) => {
    const n = (seq.current[name] = (seq.current[name] ?? 0) + 1);
    return () => alive.current && seq.current[name] === n;
  };

  const [scan, setScan] = useState<Loaded<QueueScan>>({ state: "loading" });
  // FTF-UX07: a queue reload from its own error keeps that error and a busy Reload on screen until
  // it settles (the loading view used to replace them, dropping keyboard focus to <body>).
  const [queueRetrying, setQueueRetrying] = useState(false);
  const [items, setItems] = useState<Loaded<Items> | null>(null);
  // A refresh keeps the shown list mounted (aria-busy) so keyboard focus is never dropped.
  const [itemsBusy, setItemsBusy] = useState(false);
  const itemsRef = useRef<Loaded<Items> | null>(null);
  itemsRef.current = items;
  // Where focus goes once the target exists (an outcome, a new record, a section heading).
  const [focusTo, setFocusTo] = useState<string | null>(null);
  const [createState, setCreateState] = useState<
    | { kind: "idle" }
    | { kind: "pending" }
    | { kind: "refused"; refusal: Refusal }
    | { kind: "error"; error: UiError }
  >({ kind: "idle" });
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [outcomes, setOutcomes] = useState<Record<string, Outcome>>({});
  const [submitting, setSubmitting] = useState<string | null>(null);
  const createFlight = useSingleFlight();
  const adminFlight = useSingleFlight();
  // FTF-0520-P2a: render-only. Unknown, failed or non-admin -> no admin control (fail closed).
  const [syncConfirming, setSyncConfirming] = useState(false);
  const [syncOpener, setSyncOpener] = useState<HTMLElement | null>(null);
  const [myRole, setMyRole] = useState<
    { state: "loading" } | { state: "ok"; role: string } | { state: "failed" }
  >({ state: "loading" });
  const [adminOutcome, setAdminOutcome] = useState<
    | { kind: "idle" }
    | { kind: "pending"; action: "reconcile" | "sync" }
    | { kind: "reconciled"; drift: number }
    | { kind: "synced"; result: SyncResult }
    | { kind: "refused"; refusal: Refusal }
    | { kind: "error"; error: UiError }
  >({ kind: "idle" });
  const respondFlight = useSingleFlight();

  const failure = (caught: unknown): Loaded<never> => {
    if (caught instanceof Refused) return { state: "refused", refusal: caught.refusal };
    if (caught instanceof Malformed) return { state: "error", error: uiError(tr("malformed")) };
    return { state: "error", error: networkError(caught, locale) };
  };

  const loadItems = useCallback(
    async (
      queue: Queue,
      from: Items | null,
      mode: "replace" | "retry" | "refresh" | "more" = "replace",
    ) => {
      const latest = guard("items");
      const shown = itemsRef.current?.state === "ok" ? itemsRef.current.value : null;
      if (shown && mode !== "replace") setItemsBusy(true);
      else setItems({ state: "loading" });
      // A refresh re-reads at least as many records as are shown, so "Show more" pages stay.
      // Every page but the last holds at least one record, so `target` more pages always suffice.
      const target = mode === "refresh" && shown ? shown.items.length : 0;
      try {
        let list = [...(from?.items ?? [])];
        let next = from?.next ?? null;
        for (let page = 0; page < ITEM_SCAN_PAGES + target; page++) {
          const parsed = parseItemPage(await must(itemsUrl(reviews, queue.id, next)));
          if (parsed === null) throw new Malformed();
          list = [...list, ...parsed.items];
          next = parsed.next;
          if (next === null) break;
          if (page + 1 >= ITEM_SCAN_PAGES && list.length >= target) break;
        }
        if (!latest()) return;
        setItemsBusy(false);
        setItems({ state: "ok", value: { items: list, next } });
        if (mode === "retry") setFocusTo(`${uid}-items`);
        if (mode === "more") {
          const first = list[from?.items.length ?? 0];
          setFocusTo(first ? `${uid}-${first.id}-h` : `${uid}-items`);
        }
      } catch (caught) {
        if (!latest()) return;
        setItemsBusy(false);
        setItems(failure(caught));
        if (mode !== "replace") setFocusTo(`${uid}-items`);
      }
    },
    [],
  );

  useEffect(() => {
    if (focusTo === null) return;
    const target = document.getElementById(focusTo);
    if (target) {
      target.focus();
      setFocusTo(null);
    }
  }, [focusTo, scan, items, outcomes, adminOutcome, createState]);

  const afterQueue = (queue: Queue | null) => {
    if (queue && queue.status === "ready") void loadItems(queue, null);
    else setItems(null);
  };

  const loadQueue = useCallback(async (from: QueueScan | null, focus = false, inPlace = false) => {
    const latest = guard("queue");
    if (inPlace) setQueueRetrying(true);
    else setScan({ state: "loading" });
    setItems(null);
    try {
      let checked = from?.checked ?? 0;
      let next = from?.next ?? null;
      let queue: Queue | null = null;
      for (let page = 0; page < QUEUE_SCAN_PAGES && queue === null; page++) {
        const parsed = parseQueuePage(await must(queuesUrl(reviews, next)), projectId);
        if (parsed === null) throw new Malformed();
        checked += parsed.items.length;
        queue = parsed.items.find((q) => same(q.dataset_id, datasetId)) ?? null;
        next = parsed.next;
        if (next === null) break;
      }
      if (!latest()) return;
      setQueueRetrying(false);
      setScan({ state: "ok", value: { queue, checked, next: queue ? null : next } });
      afterQueue(queue);
      if (focus) setFocusTo(`${uid}-queue`);
    } catch (caught) {
      if (!latest()) return;
      setQueueRetrying(false);
      setScan(failure(caught));
      if (focus) setFocusTo(`${uid}-queue`);
    }
  }, []);

  useEffect(() => {
    void loadQueue(null);
  }, [loadQueue]);

  useEffect(() => {
    void (async () => {
      try {
        const reply = await send(myRoleUrl(apiBaseUrl, organizationId, projectId));
        if (!alive.current) return;
        const role = reply.ok ? parseMyRole(reply.body) : null;
        setMyRole(role === null ? { state: "failed" } : { state: "ok", role });
      } catch {
        if (alive.current) setMyRole({ state: "failed" });
      }
    })();
  }, []);

  const createQueue = async () => {
    if (!createFlight.begin()) return;
    setCreateState({ kind: "pending" });
    let created = false;
    try {
      const reply = await send(reviews, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ dataset_id: datasetId.toLowerCase() }),
      });
      if (!alive.current) return;
      if (!reply.ok) {
        setCreateState({ kind: "refused", refusal: refusalOf(reply) });
        // A partial build is left `building`; re-read so the screen shows the stored state.
        if (reply.status === 503) void loadQueue(null);
        return;
      }
      const queue = parseQueue(reply.body, projectId);
      if (queue === null || !same(queue.dataset_id, datasetId)) {
        setCreateState({ kind: "error", error: uiError(tr("malformed"), "verify-state") });
        void loadQueue(null);
        return;
      }
      setCreateState({ kind: "idle" });
      setScan({ state: "ok", value: { queue, checked: 0, next: null } });
      afterQueue(queue);
      created = true;
    } catch (caught) {
      if (alive.current) {
        setCreateState({ kind: "error", error: networkError(caught, locale, { write: true }) });
        void loadQueue(null);
      }
    } finally {
      createFlight.end();
      // The create outcome unmounts with the empty state on success: focus the queue heading.
      if (alive.current) setFocusTo(created ? `${uid}-queue` : `${uid}-create-outcome`);
    }
  };

  const runAdmin = async (action: "reconcile" | "sync", queue: Queue) => {
    if (!adminFlight.begin()) return;
    setAdminOutcome({ kind: "pending", action });
    try {
      const reply = await send(
        action === "reconcile" ? reconcileUrl(reviews, queue.id) : syncUrl(reviews),
        {
          method: "POST",
        },
      );
      if (!alive.current) return;
      if (!reply.ok) {
        // A role the render check let through but the API refuses is still handled (403).
        setAdminOutcome({ kind: "refused", refusal: refusalOf(reply) });
      } else if (action === "reconcile") {
        const parsed = parseReconcile(reply.body, queue.id);
        setAdminOutcome(
          parsed
            ? { kind: "reconciled", drift: parsed.drift }
            : { kind: "error", error: uiError(tr("malformed"), "verify-state") },
        );
        void loadItems(queue, null, "refresh");
      } else {
        const parsed = parseSync(reply.body);
        setAdminOutcome(
          parsed
            ? { kind: "synced", result: parsed }
            : { kind: "error", error: uiError(tr("malformed"), "verify-state") },
        );
      }
    } catch (caught) {
      if (alive.current)
        setAdminOutcome({ kind: "error", error: networkError(caught, locale, { write: true }) });
    } finally {
      adminFlight.end();
      if (alive.current) setFocusTo(`${uid}-admin-outcome`);
    }
  };

  const respond = async (queue: Queue, item: Item) => {
    const draft = drafts[item.id] ?? { decision: null, rationale: "" };
    const rationale = sentRationale(draft.rationale);
    if (draft.decision === null || rationale === null) return;
    if (!respondFlight.begin()) return;
    const sent: SentResponse = {
      recordId: item.record_id,
      decision: draft.decision,
      rationale,
      expectedVersion: item.my_response?.row_version ?? 0,
    };
    setSubmitting(item.id);
    setOutcomes((o) => {
      const { [item.id]: _drop, ...rest } = o;
      void _drop;
      return rest;
    });
    const outcomeId = `${uid}-${item.id}-outcome`;
    const alert = (
      message: string,
      next: string,
      testKind: "conflict" | "refused" | "unknown",
      reference: string | null = null,
    ) => {
      setOutcomes((o) => ({
        ...o,
        [item.id]: { kind: "alert", message, next, testKind, reference },
      }));
      setFocusTo(outcomeId);
    };
    try {
      const body: Record<string, unknown> = {
        record_id: sent.recordId,
        decision: sent.decision,
        expected_version: sent.expectedVersion,
      };
      if (rationale !== "") body.rationale = rationale;
      const reply = await send(responsesUrl(reviews, queue.id), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (!alive.current) return;
      if (reply.ok && responseMatches(reply.body, sent, queue.id)) {
        setOutcomes((o) => ({ ...o, [item.id]: { kind: "recorded", decision: sent.decision } }));
        setFocusTo(outcomeId);
        setDrafts((d) => ({ ...d, [item.id]: { decision: null, rationale: "" } }));
      } else if (reply.ok) {
        alert(tr("unbound"), "", "unknown");
      } else {
        const code = detailOf(reply.body);
        if (code === "review_version_conflict") {
          alert(tr("conflict"), "", "conflict");
        } else if (!(code && reviewError(code, locale)) && isDatabaseBusy(reply.status, code)) {
          // FTF-LOOP-2-T-W: a busy database is the shared busy text with its next step.
          const server = serverError(reply.status, code, locale);
          alert(
            `${tr("failedRespond")} ${server.message}`,
            server.recoveryText ?? "",
            "refused",
            null,
          );
        } else {
          const text = code ? reviewError(code, locale) : null;
          alert(
            [
              tr("failedRespond"),
              text
                ? isRbacCode(code)
                  ? text.reason
                  : `${text.reason} (${code})`
                : code
                  ? tr("unexpectedAnswer")
                  : `(HTTP ${reply.status})`,
            ].join(" "),
            // Every refusal names a next step, a code this screen does not know included (P4-F5).
            text?.next ?? tr("unexpectedDecisionNext"),
            "refused",
            text ? null : code,
          );
        }
      }
    } catch {
      if (alive.current) alert(tr("unknownOutcome"), "", "unknown");
    } finally {
      respondFlight.end();
      if (alive.current) setSubmitting(null);
    }
    // The stored state is the truth after any attempt: re-read the records (never overwrite).
    if (alive.current) void loadItems(queue, null, "refresh");
  };

  // ---- render --------------------------------------------------------------------------------
  const rootStyle = { overflowWrap: "anywhere" as const, minInlineSize: 0, maxInlineSize: "100%" };
  const busy = (key: MRKey, testId: string) => (
    <p role="status" aria-busy="true" data-testid={testId}>
      {tr(key)}
    </p>
  );
  // One label, one meaning: "Reload" only reads; a retry that writes says what it repeats; a
  // control that only closes the message says "Dismiss" (P4-F3).
  type Action = "reload" | "retryCreate" | "dismiss";
  // A code this screen does not know: a localized "unexpected answer" with the code as a
  // reference, and a next step that fits (the server answered; never "check your connection").
  // The code is shown once, on its own line, in its own <bdi>.
  const refLine = (testId: string, lead: MRKey, code: string) => (
    <p data-testid={testId}>
      {tr(lead)} <bdi>{code}</bdi>
    </p>
  );
  const blockedOrError = (
    r: Refusal,
    lead: MRKey,
    testId: string,
    retry: () => void,
    action: Action = "reload",
    busy = false,
  ) => {
    const text = r.code ? reviewError(r.code, locale) : null;
    const reason = text?.reason ?? (r.code ? tr("unexpectedAnswer") : `HTTP ${r.status}`);
    // FTF-UX07: a known review code stays visible as a reference; an access refusal's shared text
    // is the whole message (the raw code is not repeated to the user).
    const showCode = !!r.code && !!text && !isRbacCode(r.code);
    const kind = kindForStatus(r.status);
    // FTF-LOOP-2-T-W: a busy database is the shared busy text, which names its own next step -- no
    // "unexpected answer" and no code reference. Every other answer keeps this screen's wording.
    const server =
      !text && !r.blocking && isDatabaseBusy(r.status, r.code)
        ? serverError(r.status, r.code, locale)
        : null;
    return (
      <div data-testid={testId} data-kind={r.blocking ? "blocked" : "error"}>
        {r.blocking ? (
          <p role="alert">
            <StatusBadge state="blocked" detail={reason} locale={locale} />
            {showCode ? (
              <>
                {" "}
                (<bdi>{r.code}</bdi>)
              </>
            ) : null}
          </p>
        ) : (
          <AlertMessage
            error={
              server
                ? { ...server, message: `${tr(lead)} ${server.message}` }
                : uiError(
                    `${tr(lead)} ${reason}${showCode ? ` (${r.code})` : ""}`,
                    !text && kind === "retry" ? "verify-state" : kind,
                  )
            }
            locale={locale}
          />
        )}
        {text ? (
          text.next ? (
            <p data-testid={`${testId}-next`}>{text.next}</p>
          ) : null
        ) : r.code && !server ? (
          refLine(`${testId}-next`, "unexpectedNext", r.code)
        ) : null}
        <Button data-testid={`${testId}-reload`} busy={busy} onClick={retry}>
          {tr(action)}
        </Button>
      </div>
    );
  };
  const errorBlock = (
    error: UiError,
    testId: string,
    retry: () => void,
    action: Action = "reload",
    busy = false,
  ) => (
    <div data-testid={testId} data-kind="error">
      <AlertMessage error={error} locale={locale} />
      <Button data-testid={`${testId}-reload`} busy={busy} onClick={retry}>
        {tr(action)}
      </Button>
    </div>
  );

  const createFeedback = () => (
    <div id={`${uid}-create-outcome`} tabIndex={-1}>
      {createFeedbackBody()}
    </div>
  );
  const createFeedbackBody = () => {
    if (createState.kind === "pending") return busy("queueing", "create-pending");
    if (createState.kind === "refused")
      return blockedOrError(
        createState.refusal,
        "failedCreate",
        "create-refused",
        () => void createQueue(),
        "retryCreate",
      );
    if (createState.kind === "error")
      return errorBlock(createState.error, "create-error", () => void loadQueue(null, true));
    return null;
  };

  const queueBody = (() => {
    if (scan.state === "loading") return busy("loadingQueue", "queue-loading");
    if (scan.state === "refused")
      return blockedOrError(
        scan.refusal,
        "failedQueue",
        "queue-refused",
        () => void loadQueue(null, true, true),
        "reload",
        queueRetrying,
      );
    if (scan.state === "error")
      return errorBlock(
        scan.error,
        "queue-error",
        () => void loadQueue(null, true, true),
        "reload",
        queueRetrying,
      );
    const s = scan.value;
    if (s.queue === null) {
      if (s.next !== null)
        return (
          <div data-testid="queues-partial">
            <p>
              <StatusBadge state="validation_required" locale={locale} /> — {tr("partialBefore")}{" "}
              {num(s.checked)} {tr("queuesPartialAfter")}
            </p>
            <Button data-testid="queues-more" onClick={() => void loadQueue(s, true)}>
              {tr("checkMoreQueues")}
            </Button>
          </div>
        );
      return (
        <div data-testid="queue-none">
          <EmptyState
            title={tr("noQueueTitle")}
            why={tr("noQueueWhy")}
            action={
              <Button
                variant="primary"
                data-testid="queue-create"
                busy={createState.kind === "pending"}
                onClick={() => void createQueue()}
              >
                {tr("queueAction")}
              </Button>
            }
          />
          {createFeedback()}
        </div>
      );
    }
    const q = s.queue;
    return (
      <div data-testid="queue-facts">
        {q.status === "ready" ? (
          <p data-testid="queue-status" data-status="ready">
            {tr("ready")}
          </p>
        ) : (
          <>
            <p data-testid="queue-status">
              <StatusBadge state="queued" locale={locale} /> — {tr("building")}
            </p>
            <p data-testid="queue-building-next">{tr("buildingNext")}</p>
            <Button
              variant="primary"
              data-testid="queue-finish"
              busy={createState.kind === "pending"}
              onClick={() => void createQueue()}
            >
              {tr("finishBuilding")}
            </Button>
            {createFeedback()}
          </>
        )}
        <p data-testid="queue-records">
          {tr("records")}: {num(q.record_count)}
        </p>
      </div>
    );
  })();

  const itemText = (item: Item) => {
    if (item.text.kind === "masked")
      return (
        <p data-testid={`item-masked-${item.id}`}>
          {tr("maskedBefore")} ({num(item.text.chars)} {tr("maskedChars")})
        </p>
      );
    if (item.text.kind === "none") return <p>{tr("noText")}</p>;
    return (
      <p data-testid={`item-text-${item.id}`} style={{ whiteSpace: "pre-wrap" }}>
        <bdi>{item.text.text}</bdi>
      </p>
    );
  };

  const decisionWord = (d: "accept" | "reject") => tr(d);

  const itemBlock = (queue: Queue, item: Item) => {
    const draft = drafts[item.id] ?? { decision: null, rationale: "" };
    const rationale = sentRationale(draft.rationale);
    const outcome = outcomes[item.id];
    const masked = item.text.kind === "masked";
    const drift = item.status === "drift";
    const problem =
      draft.decision === null
        ? tr("chooseDecision")
        : rationale === null
          ? tr("rationaleTooLong")
          : null;
    const fid = `${uid}-${item.id}`;
    return (
      <article
        key={item.id}
        data-testid={`item-${item.id}`}
        aria-labelledby={`${fid}-h`}
        style={{
          borderBlockEnd: "1px solid var(--color-border, #CBD5E1)",
          paddingBlock: "var(--space-3)",
        }}
      >
        <h3 id={`${fid}-h`} tabIndex={-1}>
          {tr("position")} {num(item.batch_position + 1)} (<bdi>{item.record_id}</bdi>)
        </h3>
        {itemText(item)}
        <p data-testid={`item-mine-${item.id}`}>
          {tr("yourDecision")}{" "}
          {item.my_response
            ? `${decisionWord(item.my_response.decision)} (${tr("version")} ${num(item.my_response.row_version)})`
            : tr("noDecisionYet")}
        </p>
        <div id={`${fid}-outcome`} tabIndex={-1}>
          {outcome?.kind === "recorded" ? (
            <p role="status" data-testid={`item-recorded-${item.id}`}>
              {tr("recorded")} {decisionWord(outcome.decision)}
            </p>
          ) : outcome?.kind === "alert" ? (
            <div data-testid={`item-alert-${item.id}`} data-alert={outcome.testKind}>
              <p role="alert">
                <bdi>{outcome.message}</bdi>
              </p>
              {outcome.next ? (
                <p>
                  {outcome.next}
                  {outcome.reference ? (
                    <>
                      {" "}
                      <bdi data-testid={`item-ref-${item.id}`}>{outcome.reference}</bdi>
                    </>
                  ) : null}
                </p>
              ) : null}
            </div>
          ) : null}
        </div>
        {drift ? (
          <div data-testid={`item-drift-${item.id}`}>
            <p>
              <StatusBadge state="blocked" detail={tr("drift")} locale={locale} />
              {item.drift_reason ? (
                <>
                  {" "}
                  (<bdi>{item.drift_reason}</bdi>)
                </>
              ) : null}
            </p>
            <p>{tr("driftNext")}</p>
          </div>
        ) : masked ? (
          <p data-testid={`item-masked-next-${item.id}`}>{tr("maskedNext")}</p>
        ) : (
          <form
            data-testid={`item-form-${item.id}`}
            onSubmit={(e) => {
              e.preventDefault();
              void respond(queue, item);
            }}
            style={{ display: "grid", gap: "var(--space-2)" }}
          >
            <fieldset>
              <legend>{tr("decisionLegend")}</legend>
              {(["accept", "reject"] as const).map((d) => (
                <label key={d} style={{ marginInlineEnd: "var(--space-4)" }}>
                  <input
                    type="radio"
                    name={`${fid}-decision`}
                    value={d}
                    data-testid={`item-${d}-${item.id}`}
                    checked={draft.decision === d}
                    onChange={() =>
                      setDrafts((all) => ({ ...all, [item.id]: { ...draft, decision: d } }))
                    }
                    style={{ minInlineSize: "24px", minBlockSize: "24px" }}
                  />{" "}
                  {decisionWord(d)}
                </label>
              ))}
            </fieldset>
            <label htmlFor={`${fid}-rationale`}>
              {tr("rationale")} <span>{tr("rationaleHelp")}</span>
            </label>
            <textarea
              id={`${fid}-rationale`}
              data-testid={`item-rationale-${item.id}`}
              value={draft.rationale}
              aria-invalid={rationale === null}
              aria-describedby={rationale === null ? `${fid}-err` : undefined}
              onChange={(e) =>
                setDrafts((all) => ({ ...all, [item.id]: { ...draft, rationale: e.target.value } }))
              }
              style={{ inlineSize: "100%", boxSizing: "border-box", minBlockSize: "4rem" }}
            />
            {rationale === null ? (
              <p id={`${fid}-err`} data-testid={`item-rationale-error-${item.id}`}>
                {tr("rationaleTooLong")}
              </p>
            ) : null}
            {submitting === item.id ? (
              <p role="status" aria-busy="true" data-testid={`item-busy-${item.id}`}>
                {tr("recordingStatus")}
              </p>
            ) : null}
            <div>
              <Button
                type="submit"
                variant="primary"
                data-testid={`item-submit-${item.id}`}
                // The in-flight button keeps focus (aria-disabled, not disabled: a disabled
                // focused button drops focus to <body>); a second press is ignored by the
                // single-flight guard. Other records' buttons wait, disabled.
                disabled={submitting !== null && submitting !== item.id}
                aria-disabled={submitting === item.id ? true : undefined}
                disabledReason={submitting === null && problem ? problem : undefined}
              >
                {submitting === item.id
                  ? tr("recording")
                  : item.my_response
                    ? tr("changeDecision")
                    : tr("recordDecision")}
              </Button>
            </div>
          </form>
        )}
      </article>
    );
  };

  const itemsBody = (() => {
    if (
      scan.state !== "ok" ||
      scan.value.queue === null ||
      scan.value.queue.status !== "ready" ||
      items === null
    )
      return null;
    const queue = scan.value.queue;
    const reload = () => void loadItems(queue, null, "retry");
    let body: ReactElement;
    if (items.state === "loading") body = busy("loadingItems", "items-loading");
    else if (items.state === "refused")
      body = blockedOrError(items.refusal, "failedItems", "items-refused", reload);
    else if (items.state === "error") body = errorBlock(items.error, "items-error", reload);
    else if (items.value.items.length === 0)
      body = (
        <div data-testid="items-none">
          <EmptyState
            title={tr("noItemsTitle")}
            why={tr("noItemsWhy")}
            action={tr("noItemsAction")}
          />
        </div>
      );
    else {
      const v = items.value;
      body = (
        <>
          {v.items.map((item) => itemBlock(queue, item))}
          {v.next !== null ? (
            <div data-testid="items-partial">
              <p>
                <StatusBadge state="validation_required" locale={locale} /> — {tr("partialBefore")}{" "}
                {num(v.items.length)} {tr("itemsPartialAfter")}
              </p>
              <Button data-testid="items-more" onClick={() => void loadItems(queue, v, "more")}>
                {tr("moreItems")}
              </Button>
            </div>
          ) : null}
        </>
      );
    }
    return (
      <section aria-labelledby={`${uid}-items`} aria-busy={itemsBusy} data-testid="section-items">
        <h2 id={`${uid}-items`} tabIndex={-1}>
          {tr("itemsHeading")}
        </h2>
        {itemsBusy ? busy("refreshingItems", "items-refreshing") : null}
        {body}
      </section>
    );
  })();

  const adminBody = (() => {
    if (scan.state !== "ok" || scan.value.queue === null) return null;
    const queue = scan.value.queue;
    if (myRole.state === "loading") return null;
    if (myRole.state === "failed")
      return (
        <section aria-labelledby={`${uid}-admin`} data-testid="section-admin">
          <h2 id={`${uid}-admin`}>{tr("adminHeading")}</h2>
          <p data-testid="admin-hidden">{tr("adminHidden")}</p>
        </section>
      );
    if (!(ADMIN_ROLES as readonly string[]).includes(myRole.role)) return null;
    const pending = adminOutcome.kind === "pending";
    const confirmSync = (
      <Dialog
        open={syncConfirming}
        onOpenChange={(open) => {
          if (!open) setSyncConfirming(false);
        }}
        locale={locale}
        title={tr("syncConfirmTitle")}
        restoreFocusTo={syncOpener}
        data-testid="sync-dialog"
        description={tr("syncConfirmBody")}
      >
        <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)" }}>
          {/* The least destructive control comes first, so it takes the initial focus: a
              double Enter on "Sync reviewers" can never revoke access (H5). */}
          <Button data-testid="sync-cancel" onClick={() => setSyncConfirming(false)}>
            {tr("keep")}
          </Button>
          <Button
            variant="danger"
            data-testid="sync-confirm"
            onClick={() => {
              // After a confirm, focus goes to the outcome (focusTo), not back to the opener.
              setSyncOpener(null);
              setSyncConfirming(false);
              void runAdmin("sync", queue);
            }}
          >
            {tr("syncConfirm")}
          </Button>
        </div>
      </Dialog>
    );
    const dismissAdmin = () => {
      setAdminOutcome({ kind: "idle" });
      setFocusTo(`${uid}-admin`);
    };
    return (
      <section aria-labelledby={`${uid}-admin`} data-testid="section-admin">
        <h2 id={`${uid}-admin`} tabIndex={-1}>
          {tr("adminHeading")}
        </h2>
        <p>{tr("adminWhy")}</p>
        <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)" }}>
          <Button
            data-testid="admin-reconcile"
            busy={pending && adminOutcome.action === "reconcile"}
            disabled={pending && adminOutcome.action !== "reconcile"}
            onClick={() => void runAdmin("reconcile", queue)}
          >
            {tr("reconcile")}
          </Button>
          <Button
            data-testid="admin-sync"
            busy={pending && adminOutcome.action === "sync"}
            disabled={pending && adminOutcome.action !== "sync"}
            onClick={(e) => {
              // Sync removes reviewers and revokes their access: confirm first (P4-F6).
              setSyncOpener(e.currentTarget);
              setSyncConfirming(true);
            }}
          >
            {tr("syncReviewers")}
          </Button>
        </div>
        {confirmSync}
        <div id={`${uid}-admin-outcome`} tabIndex={-1}>
          {adminOutcome.kind === "pending" ? (
            busy(adminOutcome.action === "reconcile" ? "reconciling" : "syncing", "admin-pending")
          ) : adminOutcome.kind === "reconciled" ? (
            <p role="status" data-testid="admin-reconciled">
              {tr("reconciledBefore")} {num(adminOutcome.drift)} {tr("reconciledAfter")}
            </p>
          ) : adminOutcome.kind === "synced" ? (
            <p role="status" data-testid="admin-synced">
              {tr("syncedMembers")} {num(adminOutcome.result.members)}; {tr("syncedRemoved")}{" "}
              {num(adminOutcome.result.removed)}; {tr("syncedRevoked")}{" "}
              {num(adminOutcome.result.revoked)}
            </p>
          ) : adminOutcome.kind === "refused" ? (
            blockedOrError(
              adminOutcome.refusal,
              "failedAdmin",
              "admin-refused",
              dismissAdmin,
              "dismiss",
            )
          ) : adminOutcome.kind === "error" ? (
            errorBlock(adminOutcome.error, "admin-error", dismissAdmin, "dismiss")
          ) : null}
        </div>
      </section>
    );
  })();

  return (
    <div lang={lang} dir={dir} data-testid="dataset-review" style={rootStyle}>
      <Breadcrumbs
        locale={locale}
        items={[
          { label: tr("home"), href: "/" },
          {
            label: tr("report"),
            href: journeyHref("dataset-report", { organizationId, projectId, datasetId }, locale),
          },
          { label: tr("title") },
        ]}
      />
      <h1>{tr("title")}</h1>
      <p>{tr("intro")}</p>
      <section aria-labelledby={`${uid}-queue`} data-testid="section-queue">
        <h2 id={`${uid}-queue`} tabIndex={-1}>
          {tr("queueHeading")}
        </h2>
        {queueBody}
      </section>
      {itemsBody}
      {scan.state === "ok" && scan.value.queue !== null && scan.value.queue.status === "ready" ? (
        <ExportSection
          reviews={reviews}
          queueId={scan.value.queue.id}
          canExport={
            myRole.state === "ok" && (ADMIN_ROLES as readonly string[]).includes(myRole.role)
          }
          reportHref={(id) =>
            journeyHref("dataset-report", { organizationId, projectId, datasetId: id }, locale)
          }
          locale={locale}
          num={num}
        />
      ) : null}
      {adminBody}
    </div>
  );
}
