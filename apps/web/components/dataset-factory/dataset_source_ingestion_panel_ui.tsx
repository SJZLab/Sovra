// FTF-H012-P6: the ingestion panel on the source screen (FTF-0500A), reached from "/".
//
// For a selected source of a type the Factory reads from, a user starts an import, watches it and
// cancels it, and sees the source's past imports -- all through the existing FTF-H012 routes
// (`POST/GET .../ingestions`, `GET .../ingestions/{id}`, `POST .../{id}/run`, `POST .../{id}/cancel`).
//
// Nothing in the product advances an import by itself: one bounded step runs per `POST .../run`.
// So while the user has started or continued an import, this panel calls the run route, one step
// at a time with a bounded gap (and never before the source's `not_before`), and shows exactly the
// state the API returned after each step. When the user pauses or leaves, the import stays where
// its last committed part left it, and "Continue import" resumes it. When this panel is not driving
// an unfinished import (another tab may be), it re-reads it on a bounded interval. Progress is only
// what the API reports (parts stored, bytes written, stalled steps, duplicates dropped): the API
// reports no total, so there is no percentage and nothing is estimated (Law 11, Law 17). Every
// refusal and failure is the API's typed code, shown as a sentence in the page's language.
import { useCallback, useEffect, useRef, useState } from "react";

import {
  Button,
  Dialog,
  Field,
  PendingView,
  isServerFailure,
  rbacText,
  serverFailureText,
} from "../ui";
import { dirFor, phrase, resolveLocale, type Locale } from "../ui/phrases";
import { ERRORS_0501 } from "./strings_0501";
import { codeText, INGESTION_CODES, t6 } from "./strings_h012_p6";
import { t5 } from "./strings_h012_p5";

/** The gap between two steps this panel runs, and the re-read interval when it is not driving. */
export const STEP_GAP_MS = 1000;
export const POLL_MS = 5000;
const FINAL = new Set(["completed", "failed", "cancelled"]);

export interface IngestionView {
  id: string;
  dataset_source_connection_id: string;
  source_type: string;
  purpose: string;
  dataset_name: string;
  status: string;
  failure_code: string | null;
  last_error: string | null;
  snapshot_object_count: number | null;
  snapshot_source_bytes: number | null;
  parts_stored: number;
  extract_bytes_written: number;
  stalled_steps: number;
  not_before: string | null;
  cancel_requested: boolean;
  duplicates_dropped: number;
  dataset_id: string | null;
  dataset_version: number | null;
  created_at: string;
  completed_at: string | null;
}

export interface IngestionPanelProps {
  apiBaseUrl: string;
  organizationId: string;
  projectId: string;
  connectionId: string;
  allowedPurposes: string[];
  locale?: Locale;
  /** Test seams for the two bounded intervals (defaults above). */
  stepGapMs?: number;
  pollMs?: number;
}

export function ingestionsUrl(
  apiBaseUrl: string,
  organizationId: string,
  projectId: string,
  connectionId: string,
): string {
  return (
    `${apiBaseUrl.replace(/\/$/, "")}/api/v1/organizations/${organizationId}` +
    `/projects/${projectId}/dataset-sources/${connectionId}/ingestions`
  );
}

export function isFinal(view: Pick<IngestionView, "status">): boolean {
  return FINAL.has(view.status);
}

/** A stable name for the state shown (for styling hooks and tests; the words are below). */
export function stateKey(view: IngestionView, running: boolean, now: Date = new Date()): string {
  if (isFinal(view)) return view.status;
  if (running) return "running";
  if (view.cancel_requested) return "cancelling";
  if (view.status === "blocked") {
    return view.not_before && Date.parse(view.not_before) > now.getTime() ? "waiting" : "blocked";
  }
  return "in_progress";
}

/** The section 72.2 state word for what the API reported (`running`: a step is in flight). */
export function stateText(
  view: IngestionView,
  running: boolean,
  locale: Locale,
  now: Date = new Date(),
): string {
  if (view.status === "completed") return t6("stateCompleted", locale);
  if (view.status === "failed") {
    return t6("stateFailed", locale, { reason: codeText(view.failure_code ?? "", locale) });
  }
  if (view.status === "cancelled") return t6("stateCancelled", locale);
  if (running) return t6("stateRunning", locale);
  if (view.cancel_requested) return t6("stateCancelling", locale);
  if (view.status === "blocked") {
    if (view.not_before && Date.parse(view.not_before) > now.getTime()) {
      // FTF-LOOP-2-T-W: the wait after a busy database is not the source's back-off.
      const key = view.last_error === "database_busy" ? "stateWaitingBusy" : "stateWaiting";
      return t6(key, locale, { time: formatTime(view.not_before, locale) });
    }
    return t6("stateBlocked", locale, { reason: codeText(view.last_error ?? "", locale) });
  }
  return t6("stateInProgress", locale);
}

export function formatTime(iso: string, locale: Locale): string {
  const when = new Date(iso);
  if (Number.isNaN(when.getTime())) return iso;
  return `${new Intl.DateTimeFormat(resolveLocale(locale) === "ar" ? "ar" : "en", {
    dateStyle: "medium",
    timeStyle: "medium",
    timeZone: "UTC",
  }).format(when)} UTC`;
}

const formatNumber = (n: number, locale: Locale) =>
  new Intl.NumberFormat(resolveLocale(locale) === "ar" ? "ar" : "en").format(n);

/**
 * A refusal code in words: an access refusal from the shared map, a code this panel knows in its
 * own words. FTF-LOOP-2-T-W2: a 5xx whose code the panel does not know is the shared server text
 * (busy, unavailable or generic) -- never the raw code, which `codeText` would return as is.
 */
function detailText(status: number, detail: string, locale: Locale): string {
  const access = rbacText(detail, locale);
  if (access !== null) return access;
  const known = Object.hasOwn(INGESTION_CODES, detail) || Object.hasOwn(ERRORS_0501, detail);
  if (!known && isServerFailure(status)) {
    return serverFailureText(status, detail, resolveLocale(locale));
  }
  return codeText(detail, locale);
}

async function refusalText(response: Response, locale: Locale): Promise<string> {
  try {
    const body = await response.json();
    if (body && typeof body.detail === "string") {
      return detailText(response.status, body.detail, locale);
    }
  } catch {
    // fall through
  }
  return noDetailText(response.status, locale);
}

/** FTF-LOOP-2-T-W2: a reply with no readable code -- a 5xx is the shared server text (an HTML
 * 502 from a proxy, say), anything else the panel's own retryable sentence. */
function noDetailText(status: number, locale: Locale): string {
  return isServerFailure(status)
    ? serverFailureText(status, null, locale)
    : phrase("requestFailedRetryable", locale);
}

// FTF-H012-P6-F1: the statuses the API (its status CHECK) can answer; any other is not an import.
const STATUSES = new Set(["capturing", "blocked", "completed", "failed", "cancelled"]);

/** An import as the API describes it -- the fields this panel reads. A 200 that is not one (a
 * start, a step, a re-read, a cancel or a list item) is said, never taken as success (Law 17). */
export function isView(body: unknown): body is IngestionView {
  if (typeof body !== "object" || body === null) return false;
  const v = body as Record<string, unknown>;
  return (
    typeof v.id === "string" &&
    v.id !== "" &&
    typeof v.status === "string" &&
    STATUSES.has(v.status) &&
    typeof v.dataset_name === "string" &&
    typeof v.parts_stored === "number" &&
    typeof v.extract_bytes_written === "number" &&
    typeof v.cancel_requested === "boolean" &&
    typeof v.created_at === "string"
  );
}

const newKey = () =>
  typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID()
    : `${Date.now()}-${Math.random().toString(16).slice(2)}`;

// The API's own limit on a dataset name (apps/api/app/datasets/dataset_upload_store.py).
export const DATASET_NAME_MAX_LENGTH = 200;
const NOT_BEFORE_MARGIN_MS = 100;

const blockLabel = { display: "block", marginBlockEnd: "var(--space-1)" } as const;
const stack = { display: "grid", gap: "var(--space-3)", marginBlock: "var(--space-3)" } as const;

export function DatasetSourceIngestionPanel({
  apiBaseUrl,
  organizationId,
  projectId,
  connectionId,
  allowedPurposes,
  locale = "en",
  stepGapMs = STEP_GAP_MS,
  pollMs = POLL_MS,
}: IngestionPanelProps) {
  const base = ingestionsUrl(apiBaseUrl, organizationId, projectId, connectionId);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  const [items, setItems] = useState<IngestionView[] | null>(null);
  const [listError, setListError] = useState<string | null>(null);
  const [current, setCurrent] = useState<IngestionView | null>(null);
  const [driving, setDriving] = useState(false);
  const [stepping, setStepping] = useState(false);
  const [steps, setSteps] = useState(0);
  const [lastUpdated, setLastUpdated] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [purpose, setPurpose] = useState(allowedPurposes.length === 1 ? allowedPurposes[0]! : "");
  const [startTried, setStartTried] = useState(false);
  const [starting, setStarting] = useState(false);
  // One retry key per set of start inputs: a retry after a lost answer is the same import.
  const [startKey, setStartKey] = useState(newKey);
  const [confirmingCancel, setConfirmingCancel] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  // A re-read refused (403/404) stops the watch: the same refusal is not asked again every 5 s.
  const [watchRefused, setWatchRefused] = useState(false);
  // Focus after the cancel decision: back to its opener when kept, to the state when it is done.
  const cancelOpener = useRef<HTMLButtonElement | null>(null);
  const detailHeading = useRef<HTMLHeadingElement | null>(null);
  const cancelDone = useRef(false);

  const call = useCallback(
    async (url: string, init?: RequestInit): Promise<Response | null> => {
      try {
        return await fetch(url, { credentials: "include", ...init });
      } catch {
        if (alive.current) setMessage(phrase("networkErrorRetryable", locale));
        return null;
      }
    },
    [locale],
  );

  const seen = (view: IngestionView) => {
    setWatchRefused(false);
    setCurrent(view);
    setLastUpdated(new Date().toISOString());
  };

  const loadList = useCallback(async () => {
    const response = await call(`${base}?limit=50`);
    if (!alive.current || !response) return;
    if (!response.ok) {
      setListError(await refusalText(response, locale));
      return;
    }
    const body = await response.json().catch(() => null);
    if (!alive.current) return;
    const list = body && Array.isArray(body.items) ? (body.items as unknown[]) : null;
    if (!list || !list.every(isView)) {
      setListError(phrase("responseMalformedRetryable", locale));
      return;
    }
    setListError(null);
    setItems(list);
  }, [base, call, locale]);

  useEffect(() => {
    void loadList();
  }, [loadList]);

  const reread = useCallback(
    async (id: string) => {
      const response = await call(`${base}/${id}`);
      if (!alive.current || !response) return;
      if (!response.ok) {
        const text = await refusalText(response, locale);
        if (!alive.current) return;
        setMessage(text);
        if (response.status === 403 || response.status === 404) setWatchRefused(true);
        return;
      }
      const body = await response.json().catch(() => null);
      if (!alive.current) return;
      // A 200 that is not an import is said, never passed over in silence (Law 17).
      if (isView(body)) seen(body);
      else setMessage(phrase("responseMalformedRetryable", locale));
    },
    [base, call, locale],
  );

  // Drive: one step through the run route, a bounded gap, never before `not_before`.
  useEffect(() => {
    // No step while the user decides on a cancel: the import does not move under that decision.
    if (!driving || confirmingCancel || !current || isFinal(current)) return;
    // A timer can fire a little early; a margin keeps the step after `not_before`, never at it.
    const waitUntil = current.not_before
      ? Date.parse(current.not_before) - Date.now() + NOT_BEFORE_MARGIN_MS
      : 0;
    const timer = setTimeout(
      async () => {
        setStepping(true);
        const response = await call(`${base}/${current.id}/run`, { method: "POST" });
        if (!alive.current) return;
        setStepping(false);
        if (!response) {
          setDriving(false);
          return;
        }
        if (response.ok) {
          const body = await response.json().catch(() => null);
          if (!alive.current) return;
          if (!isView(body)) {
            setMessage(phrase("responseMalformedRetryable", locale));
            setDriving(false);
            return;
          }
          seen(body);
          setMessage(null);
          setSteps((n) => n + 1);
          if (isFinal(body)) {
            setDriving(false);
            void loadList();
          } else if (body.status === "blocked" && !body.not_before) {
            // A transient block with no time from the source: never retried on a timer. Only the
            // user's Continue tries again (a source that names a time is retried at that time).
            setMessage(t6("blockedStopped", locale));
            setDriving(false);
          }
          return;
        }
        const detail = await response
          .json()
          .then((b: { detail?: unknown }) => (typeof b?.detail === "string" ? b.detail : null))
          .catch(() => null);
        if (!alive.current) return;
        if (detail === "ingestion_in_progress" || detail === "lease_lost") {
          // Another step holds this import: show it, re-read, and try again after the gap.
          setMessage(t6("anotherStep", locale));
          await reread(current.id);
          setSteps((n) => n + 1);
          return;
        }
        if (detail === "database_busy") {
          // FTF-LOOP-2-T-W: a busy database changed nothing (503): say so, re-read, and try the
          // step again after the gap -- never stop the import for it.
          setMessage(t6("busyRetrying", locale));
          await reread(current.id);
          setSteps((n) => n + 1);
          return;
        }
        setMessage(
          detail === null
            ? noDetailText(response.status, locale)
            : detailText(response.status, detail, locale),
        );
        setDriving(false);
      },
      Math.max(stepGapMs, waitUntil),
    );
    return () => clearTimeout(timer);
  }, [driving, confirmingCancel, current?.id, current?.status, current?.not_before, steps]);

  // Watch: an unfinished import this panel is not driving is re-read on a bounded interval --
  // except while the user is deciding on a cancel (the screen never changes under that decision).
  useEffect(() => {
    if (driving || confirmingCancel || watchRefused || !current || isFinal(current)) return;
    const timer = setInterval(() => {
      // A hidden tab is not re-read; the next interval after it is shown again catches up.
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
      void reread(current.id);
    }, pollMs);
    return () => clearInterval(timer);
  }, [driving, confirmingCancel, watchRefused, current?.id, current?.status, pollMs, reread]);

  async function start(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setStartTried(true);
    const datasetName = name.trim();
    if (!datasetName || datasetName.length > DATASET_NAME_MAX_LENGTH || !purpose) return;
    setStarting(true);
    setMessage(null);
    const response = await call(base, {
      method: "POST",
      headers: { "Content-Type": "application/json", "Idempotency-Key": startKey },
      body: JSON.stringify({ purpose, dataset_name: datasetName }),
    });
    if (!alive.current) return;
    setStarting(false);
    if (!response) return;
    if (!response.ok) {
      setMessage(await refusalText(response, locale));
      return;
    }
    const body = await response.json().catch(() => null);
    if (!alive.current) return;
    if (!isView(body)) {
      setMessage(phrase("responseMalformedRetryable", locale));
      return;
    }
    seen(body);
    setName("");
    setStartTried(false);
    setStartKey(newKey());
    setConfirmingCancel(false);
    setDriving(!isFinal(body));
    void loadList();
  }

  async function cancel() {
    if (!current) return;
    setCancelling(true);
    setMessage(null);
    const response = await call(`${base}/${current.id}/cancel`, { method: "POST" });
    if (!alive.current) return;
    setCancelling(false);
    cancelDone.current = true;
    setConfirmingCancel(false);
    if (!response) return;
    if (!response.ok) {
      setMessage(await refusalText(response, locale));
      await reread(current.id);
      return;
    }
    const body = await response.json().catch(() => null);
    if (!alive.current) return;
    if (isView(body)) {
      seen(body);
    } else {
      // The cancel's answer is unreadable: say so and read what the API now holds.
      setMessage(phrase("responseMalformedRetryable", locale));
      await reread(current.id);
    }
    void loadList();
  }

  const nameError = !startTried
    ? undefined
    : !name.trim()
      ? t5("errRequired", locale, { field: t6("datasetName", locale) })
      : name.trim().length > DATASET_NAME_MAX_LENGTH
        ? t6("nameTooLong", locale, { max: DATASET_NAME_MAX_LENGTH })
        : undefined;
  const purposeError =
    startTried && !purpose
      ? t5("errRequired", locale, { field: t6("purpose", locale) })
      : undefined;
  const lang = resolveLocale(locale);

  return (
    <section
      data-testid="ingestion-panel"
      aria-labelledby="ingestion-panel-heading"
      lang={lang}
      dir={dirFor(locale)}
    >
      <h3 id="ingestion-panel-heading">{t6("heading", locale)}</h3>
      <p data-testid="ingestion-drives-note">{t6("drivesNote", locale)}</p>
      {message ? (
        <p role="alert" data-testid="ingestion-message" style={{ overflowWrap: "anywhere" }}>
          {message}
        </p>
      ) : null}

      <form onSubmit={start} noValidate data-testid="ingestion-start-form" style={stack}>
        <h4>{t6("startHeading", locale)}</h4>
        <Field
          id="ingestion-dataset-name"
          data-testid="ingestion-dataset-name"
          label={t6("datasetName", locale)}
          helper={t6("datasetNameHelp", locale)}
          requirement="required"
          locale={locale}
          value={name}
          error={nameError}
          onChange={(e) => {
            setName(e.target.value);
            setStartKey(newKey());
          }}
        />
        <div>
          <label htmlFor="ingestion-purpose" style={blockLabel}>
            {t6("purpose", locale)} <span>{phrase("fieldRequired", locale)}</span>
          </label>
          <select
            id="ingestion-purpose"
            data-testid="ingestion-purpose"
            value={purpose}
            aria-invalid={purposeError ? true : undefined}
            aria-describedby={purposeError ? "ingestion-purpose-error" : undefined}
            onChange={(e) => {
              setPurpose(e.target.value);
              setStartKey(newKey());
            }}
            style={{ minBlockSize: "var(--target-min)" }}
          >
            <option value="">{phrase("selectPlaceholder", locale)}</option>
            {allowedPurposes.map((p) => (
              <option key={p} value={p}>
                {purposeLabel(p, locale)}
              </option>
            ))}
          </select>
          {purposeError ? (
            <div id="ingestion-purpose-error" role="alert">
              {purposeError}
            </div>
          ) : null}
        </div>
        <Button
          type="submit"
          variant="primary"
          data-testid="ingestion-start"
          busy={starting}
          onMouseDown={(e) => e.preventDefault()}
        >
          {t6("start", locale)}
        </Button>
      </form>

      {current ? (
        <div data-testid="ingestion-detail" style={{ ...stack, overflowWrap: "anywhere" }}>
          <h4 ref={detailHeading} tabIndex={-1} data-testid="ingestion-detail-heading">
            {t6("detailHeading", locale, { name: "" })}
            <bdi>{current.dataset_name}</bdi>
          </h4>
          {/* The live state: its own status line (a role on a <dd> would break the list). */}
          <p>
            {t6("state", locale)}:{" "}
            <span
              role="status"
              aria-live="polite"
              data-testid="ingestion-state"
              data-state={stateKey(current, stepping)}
            >
              {stateText(current, stepping, locale)}
            </span>
          </p>
          <dl>
            <dt>{t6("partsStored", locale)}</dt>
            <dd data-testid="ingestion-parts">{formatNumber(current.parts_stored, locale)}</dd>
            <dt>{t6("bytesWritten", locale)}</dt>
            <dd data-testid="ingestion-bytes">
              {formatNumber(current.extract_bytes_written, locale)}
            </dd>
            {current.snapshot_object_count !== null ? (
              <>
                <dt>{t6("sourceObjects", locale)}</dt>
                <dd>{formatNumber(current.snapshot_object_count, locale)}</dd>
              </>
            ) : null}
            {current.snapshot_source_bytes !== null ? (
              <>
                <dt>{t6("sourceBytes", locale)}</dt>
                <dd>{formatNumber(current.snapshot_source_bytes, locale)}</dd>
              </>
            ) : null}
            {current.stalled_steps > 0 ? (
              <>
                <dt>{t6("stalledSteps", locale)}</dt>
                <dd data-testid="ingestion-stalled">
                  {formatNumber(current.stalled_steps, locale)}
                </dd>
              </>
            ) : null}
            {current.duplicates_dropped > 0 ? (
              <>
                <dt>{t6("duplicatesDropped", locale)}</dt>
                <dd>{formatNumber(current.duplicates_dropped, locale)}</dd>
              </>
            ) : null}
            <dt>{t6("startedAt", locale)}</dt>
            <dd>{formatTime(current.created_at, locale)}</dd>
            <dt>{t6("lastUpdated", locale)}</dt>
            <dd data-testid="ingestion-last-updated">
              {lastUpdated ? formatTime(lastUpdated, locale) : t6("notYetUpdated", locale)}
            </dd>
          </dl>
          {current.status === "completed" && current.dataset_id ? (
            <a
              data-testid="ingestion-open-dataset"
              href={
                `/dataset-mapping?organizationId=${encodeURIComponent(organizationId)}` +
                `&projectId=${encodeURIComponent(projectId)}` +
                `&datasetId=${encodeURIComponent(current.dataset_id)}&lang=${lang}`
              }
            >
              {t6("openDataset", locale, { n: current.dataset_version ?? "" })}
            </a>
          ) : null}
          {!isFinal(current) ? (
            <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)" }}>
              {driving ? (
                <Button
                  variant="secondary"
                  data-testid="ingestion-pause"
                  onClick={() => setDriving(false)}
                >
                  {t6("pause", locale)}
                </Button>
              ) : (
                <Button
                  variant="primary"
                  data-testid="ingestion-continue"
                  onClick={() => {
                    setMessage(null);
                    setDriving(true);
                  }}
                >
                  {t6("continue", locale)}
                </Button>
              )}
              {!current.cancel_requested ? (
                <Button
                  variant="danger"
                  data-testid="ingestion-cancel"
                  onClick={(event) => {
                    cancelOpener.current = event.currentTarget;
                    cancelDone.current = false;
                    setConfirmingCancel(true);
                  }}
                >
                  {t6("cancel", locale)}
                </Button>
              ) : null}
            </div>
          ) : null}
          {!driving && !isFinal(current) ? (
            <p data-testid="ingestion-paused">{t6("paused", locale)}</p>
          ) : null}
          <Dialog
            open={confirmingCancel && !isFinal(current)}
            onOpenChange={(open) => {
              if (!open) setConfirmingCancel(false);
            }}
            title={t6("cancelTitle", locale)}
            description={t6("cancelConfirmText", locale)}
            locale={locale}
            role="alertdialog"
            data-testid="ingestion-cancel-confirm"
            restoreFocusTo={() =>
              cancelDone.current || !cancelOpener.current?.isConnected
                ? detailHeading.current
                : cancelOpener.current
            }
          >
            <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-2)" }}>
              <Button
                variant="danger"
                data-testid="ingestion-cancel-confirm-button"
                busy={cancelling}
                onClick={() => void cancel()}
              >
                {t6("cancelConfirm", locale)}
              </Button>
              <Button
                variant="secondary"
                data-testid="ingestion-cancel-keep"
                onClick={() => setConfirmingCancel(false)}
              >
                {t6("cancelKeep", locale)}
              </Button>
            </div>
          </Dialog>
        </div>
      ) : null}

      <div data-testid="ingestion-list-section" style={stack}>
        <h4>{t6("listHeading", locale)}</h4>
        {listError ? (
          <div>
            <p role="alert" data-testid="ingestion-list-error">
              {listError}
            </p>
            <Button
              variant="secondary"
              data-testid="ingestion-list-retry"
              onClick={() => void loadList()}
            >
              {t6("retry", locale)}
            </Button>
          </div>
        ) : items === null ? (
          <PendingView phase="busy" label={t6("listLoading", locale)} locale={locale} />
        ) : items.length === 0 ? (
          <p data-testid="ingestion-list-empty">{t6("listEmpty", locale)}</p>
        ) : (
          <ul data-testid="ingestion-list" style={{ display: "grid", gap: "var(--space-2)" }}>
            {items.map((item) => (
              <li key={item.id} style={{ overflowWrap: "anywhere" }}>
                <Button
                  variant="secondary"
                  data-testid={`ingestion-item-${item.id}`}
                  aria-pressed={current?.id === item.id}
                  onClick={() => {
                    setDriving(false);
                    setConfirmingCancel(false);
                    setMessage(null);
                    seen(item);
                  }}
                >
                  {t6("open", locale, { name: "" })}
                  <bdi>{item.dataset_name}</bdi>
                </Button>{" "}
                <span data-testid={`ingestion-item-state-${item.id}`}>
                  {stateText(item, false, locale)}
                </span>{" "}
                <span>{formatTime(item.created_at, locale)}</span>
              </li>
            ))}
          </ul>
        )}
      </div>
    </section>
  );
}

const PURPOSES_AR: Readonly<Record<string, string>> = {
  training: "التدريب",
  validation: "التحقق",
  held_out_evaluation: "التقييم المحجوز",
  candidate_development: "تطوير المرشحين",
  baseline_only: "خط الأساس فقط",
};

function purposeLabel(code: string, locale: Locale): string {
  if (resolveLocale(locale) !== "ar") return code;
  return Object.hasOwn(PURPOSES_AR, code) ? PURPOSES_AR[code]! : code;
}
