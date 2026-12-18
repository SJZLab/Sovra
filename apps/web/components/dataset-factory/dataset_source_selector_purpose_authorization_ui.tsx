/**
 * Dataset source selector + purpose-authorization UI (FTF-0500A, Section
 * 6.8F/7A.10/9/45/65-67/77/81).
 *
 * Assembles FTF-0500's real, already-CERTIFIED `DatasetSourceConnection`
 * surface (`apps/api/app/datasets/dataset_source_connection_routes.py`)
 * into the one screen this task's own acceptance clause names: "UI
 * selects explicit source, credentials scope, purpose and privacy
 * boundary with preview and approval."
 *
 *  - **Source / credentials scope / purpose / privacy boundary selection:**
 *    the "New connection" form's `source_type`/`credential`/
 *    `allowed_purposes`/`security_classification` fields map exactly onto
 *    FTF-0500's own closed vocabularies (redeclared below, not imported --
 *    this repository has no shared TS/Python contract package for domain
 *    enums yet, the same precedent `requirements_ui.tsx`'s own
 *    `BUDGET_SCOPES` already established). The raw credential value is
 *    never re-displayed once entered; only `has_credential` (a boolean)
 *    ever comes back from the real backend (Section 46).
 *  - **Preview:** a real, local review-before-submit step -- "Review"
 *    moves the form into a `preview` step that echoes back exactly the
 *    fields about to be sent (never the raw credential, only whether one
 *    was provided) and requires a separate, explicit "Confirm and create"
 *    click before anything is actually submitted. This is deliberately
 *    *not* Section 7A.10's connector-based external source-metadata
 *    preview (estimated record/byte counts scraped from the real S3/
 *    Postgres/REST source) -- no source-connector validation call exists
 *    anywhere in this repository yet (`dataset_source_connection_routes.py`'s
 *    own module docstring discloses this explicitly: "does not implement
 *    any actual source-connector call ... FTF-0501-and-later's own job").
 *    Building that preview against a connector that does not exist would
 *    be exactly the "production placeholder path" Law 11 forbids; the
 *    disclosed local review-before-submit step is the real capability
 *    this repository can honestly ship today.
 *  - **Approval:** two real, backend-enforced approval points, not a
 *    client-side illusion of one -- (1) the explicit "Confirm and create"
 *    click is the only code path that ever calls the real `POST
 *    .../dataset-sources`, and (2) "Check authorization" calls the real
 *    `POST .../dataset-sources/{id}/authorize` (FTF-0500's own "purpose
 *    authorization before import" primitive), surfacing the real 200
 *    `authorized`/403 `denied` outcome rather than a UI-only guess. The
 *    authorization panel offers every purpose in the closed vocabulary,
 *    not only the ones the selected connection already grants -- so a
 *    denial for an out-of-grant purpose is the real backend saying so
 *    (`DatasetSourceAuthorizationError`), never a client-side filter
 *    quietly hiding the negative case this task's own negative_acceptance
 *    requires be provable.
 *
 * negative_acceptance ("No automatic repo/log harvesting or hidden broad
 * source permissions") is met structurally: every field reaching the real
 * backend is a value the user explicitly typed, checked or selected --
 * `allowedPurposes`/`securityClassification` start empty and the "Review"
 * step is disabled until the user has made an explicit choice for each;
 * there is no code path that defaults `security_classification` to a
 * value the user did not pick, and no bulk-import or source-listing
 * capability exists in this component at all.
 *
 * A real, DOM-level tested component (Vitest + React Testing Library +
 * jsdom with a mocked `fetch`), not a full browser E2E -- the same
 * precedent `requirements_ui.tsx`/`github_accessible_repository_selector_ui.tsx`
 * already established (no Next.js app shell exists yet in this
 * repository).
 */

import { useEffect, useRef, useState } from "react";

import {
  Button,
  EmptyState,
  ErrorSummary,
  Field,
  PendingView,
  rbacText,
  useFocusNext,
  serverFailureText,
  isServerFailure,
} from "../ui";
import { dirFor, phrase, resolveLocale, type Locale } from "../ui/phrases";
import {
  DIRECT_UPLOAD_TYPES,
  INGESTION_TYPES,
  buildSourceBody,
  connectorOf,
  fieldsFor,
  initialSettings,
  previewSettings,
  problemText,
  validateSettings,
  type Problem,
  type SettingsState,
} from "./dataset_source_config";
import { SOURCE_TYPES } from "./dataset_source_contract.gen";
import { DatasetSourceIngestionPanel } from "./dataset_source_ingestion_panel_ui";
import { DatasetSourceSettings, settingId } from "./dataset_source_settings_ui";
import { t6 } from "./strings_h012_p6";
import { t5 } from "./strings_h012_p5";

// FTF-H012-P5: the API's own `ALLOWED_SOURCE_TYPES`, generated from
// `dataset_source_connection_schema.py` (tools/gen_dataset_source_contract.py) -- never redeclared.
export const DATASET_SOURCE_TYPES = SOURCE_TYPES;
export type DatasetSourceType = (typeof DATASET_SOURCE_TYPES)[number];

// `dataset_source_connection_schema.py::ALLOWED_PURPOSES`.
export const DATASET_SOURCE_PURPOSES = [
  "training",
  "validation",
  "held_out_evaluation",
  "candidate_development",
  "baseline_only",
] as const;
export type DatasetSourcePurpose = (typeof DATASET_SOURCE_PURPOSES)[number];

// `dataset_source_connection_schema.py::ALLOWED_SECURITY_CLASSIFICATIONS`.
export const DATASET_SOURCE_SECURITY_CLASSIFICATIONS = [
  "public",
  "internal",
  "confidential",
  "restricted",
] as const;
export type DatasetSourceSecurityClassification =
  (typeof DATASET_SOURCE_SECURITY_CLASSIFICATIONS)[number];

// FTF-H029-P0-F1 (F-A): Arabic labels for the three closed vocabularies. English keeps the raw API
// code exactly as before (certified FTF-0500 proofs); the option `value` is always the code. The
// purpose terms are the ones the mapping wizard and the export screen already use.
const VOCAB_AR: Readonly<Record<string, string>> = {
  upload: "رفع ملف",
  s3: "S3",
  minio: "MinIO",
  database: "قاعدة بيانات",
  agent_traces: "سجلات تنفيذ الوكلاء",
  production_conversations: "محادثات الإنتاج",
  api: "واجهة برمجة التطبيقات (API)",
  training: "التدريب",
  validation: "التحقق",
  held_out_evaluation: "التقييم المحجوز",
  candidate_development: "تطوير المرشحين",
  baseline_only: "خط الأساس فقط",
  public: "عام",
  internal: "داخلي",
  confidential: "سري",
  restricted: "مقيد",
};

/** The label of a closed-vocabulary code: the raw code in English, the Arabic term under ar. */
export function vocabLabel(code: string, locale: Locale): string {
  if (resolveLocale(locale) !== "ar") return code;
  return Object.hasOwn(VOCAB_AR, code) ? VOCAB_AR[code]! : code;
}

export interface DatasetSourceConnectionSummary {
  id: string;
  organization_id: string;
  project_id: string;
  source_type: string;
  display_name: string;
  has_credential: boolean;
  has_connection_config: boolean;
  allowed_purposes: string[];
  security_classification: string;
  connection_status: string;
  last_validated_at: string | null;
  created_by: string;
  created_at: string;
  updated_at: string;
  revoked_at: string | null;
}

export interface DatasetSourceSelectorPurposeAuthorizationProps {
  apiBaseUrl: string;
  organizationId: string;
  projectId: string;
  /** Standard-phrase language; "ar" renders right-to-left. */
  locale?: Locale;
}

type FormStep = "form" | "preview";
type AuthorizeState = "idle" | "checking" | "authorized" | "denied";

function trimBase(apiBaseUrl: string): string {
  return apiBaseUrl.replace(/\/$/, "");
}

export function datasetSourceConnectionsUrl(
  apiBaseUrl: string,
  organizationId: string,
  projectId: string,
): string {
  return (
    `${trimBase(apiBaseUrl)}/api/v1/organizations/${organizationId}` +
    `/projects/${projectId}/dataset-sources`
  );
}

export function datasetSourceAuthorizeUrl(
  apiBaseUrl: string,
  organizationId: string,
  projectId: string,
  connectionId: string,
): string {
  return `${datasetSourceConnectionsUrl(apiBaseUrl, organizationId, projectId)}/${connectionId}/authorize`;
}

type PhraseKey = Parameters<typeof phrase>[0];

// FTF-UX02 round-2 pre-review round 2 (SERVER-DETAIL-ENGLISH-IN-AR): `dataset_source_connection_
// routes.py` raises `str(exc)`/an f-string for these four cases -- real English prose with
// embedded dynamic values (a connection id, a purpose, an allowed-purposes list), never a fixed
// code this frontend could echo as-is. Pattern-matching the stable PREFIX of each known shape
// (never the dynamic suffix) lets English locale keep showing the server's own text unchanged
// (already correct there) while Arabic gets a real translation instead of raw English prose.
const FIELD_LABEL_PHRASE: Partial<Record<string, PhraseKey>> = {
  source_type: "sourceTypeLabel",
  display_name: "displayNameLabel",
  allowed_purposes: "allowedPurposesLegend",
  security_classification: "securityClassificationLabel",
  credential: "credentialLabel",
};

function translateServerDetailToArabic(detail: string): string {
  if (detail === "project_not_found") return phrase("detailProjectNotFound", "ar");
  if (detail === "not_found") return phrase("detailConnectionNotFound", "ar");
  if (detail.includes("no secret-manager backend configuration")) {
    return phrase("detailSecretManagerUnavailable", "ar");
  }
  if (/ is not active \(connection_status=/.test(detail)) {
    return phrase("detailConnectionNotActive", "ar");
  }
  const purposeMatch = detail.match(/is not granted for purpose '([^']+)'/);
  if (purposeMatch) {
    // FTF-0500A-F1: the purpose in its Arabic term, not the raw code.
    return phrase("detailPurposeNotGranted", "ar").replace(
      "{purpose}",
      vocabLabel(purposeMatch[1]!, "ar"),
    );
  }
  const requiredMatch = detail.match(/^(\w+) (?:is required and must be|must be)/);
  const labelKey = requiredMatch ? FIELD_LABEL_PHRASE[requiredMatch[1]!] : undefined;
  if (labelKey) {
    return phrase("detailFieldRequiredTemplate", "ar").replace("{field}", phrase(labelKey, "ar"));
  }
  return phrase("detailUnexpectedRetryable", "ar");
}

/** FTF-H012-P6-F1: a source as the API describes it -- the fields this screen reads. A 200 that is not
 * one (a list item or a create answer) is never taken as success (Law 17). */
export function isConnectionSummary(value: unknown): value is DatasetSourceConnectionSummary {
  if (typeof value !== "object" || value === null) return false;
  const v = value as Record<string, unknown>;
  return (
    typeof v.id === "string" &&
    v.id !== "" &&
    typeof v.source_type === "string" &&
    typeof v.display_name === "string" &&
    typeof v.connection_status === "string" &&
    Array.isArray(v.allowed_purposes) &&
    v.allowed_purposes.every((p) => typeof p === "string")
  );
}

async function readErrorDetail(response: Response, locale: Locale): Promise<string> {
  try {
    const body = await response.json();
    if (body && typeof body.detail === "string") {
      // FTF-UX07 (N1): an access refusal names its recovery from the shared map.
      const access = rbacText(body.detail, locale);
      if (access !== null) return access;
      // FTF-0500A-F1: the two bare codes are worded in English too (they were shown raw).
      if (locale !== "ar" && body.detail === "not_found") {
        return phrase("detailConnectionNotFound", "en");
      }
      if (locale !== "ar" && body.detail === "project_not_found") {
        return phrase("detailProjectNotFound", "en");
      }
      // FTF-LOOP-2-T-W2: a server-side failure is the shared server text, never the raw code.
      if (isServerFailure(response.status)) {
        return serverFailureText(response.status, body.detail, locale);
      }
      return locale === "ar" ? translateServerDetailToArabic(body.detail) : body.detail;
    }
  } catch {
    // fall through to the generic message below
  }
  // FTF-LOOP-2-T-W2: a 5xx with no readable detail is the shared server text too.
  if (isServerFailure(response.status)) return serverFailureText(response.status, null, locale);
  // FTF-UX02 round-2 pre-review round 1 (ERRORS-NOT-ANNOUNCED-0500A): a 5xx (or any failure with
  // no server-supplied `detail`) used to render the raw, untranslated `request failed (${status})`
  // -- never in Arabic, and with no retry affordance.
  return phrase("requestFailedRetryable", locale);
}

function networkErrorMessage(caught: unknown, locale: Locale): string {
  // Distinguish from the above only for logging/debugging; the user-facing text is the same
  // bilingual, retryable message either way (Law 17: never silent, never a crash).
  void caught;
  return phrase("networkErrorRetryable", locale);
}

export function DatasetSourceSelectorPurposeAuthorizationUi(
  props: DatasetSourceSelectorPurposeAuthorizationProps,
) {
  // FTF-UX02 round-2 pre-review round 1 (STALE-IDENTITY-0500A): any identity change fully remounts
  // this component (same pattern as the sibling FTF-0501-UI `ResumableDatasetUploadUI`), so a
  // still-in-flight request for the OLD organization/project can never land on the NEW identity's
  // state, and the new identity starts from a real loading state immediately instead of showing
  // the previous identity's stale, still-usable list and authorization panel.
  return (
    <DatasetSourceSelectorInner
      key={`${props.apiBaseUrl}|${props.organizationId}|${props.projectId}`}
      {...props}
    />
  );
}

function DatasetSourceSelectorInner({
  apiBaseUrl,
  organizationId,
  projectId,
  locale = "en",
}: DatasetSourceSelectorPurposeAuthorizationProps) {
  const [connections, setConnections] = useState<DatasetSourceConnectionSummary[] | null>(null);
  const [listError, setListError] = useState<string | null>(null);
  // FTF-UX07: a Retry keeps the error and a busy Retry on screen until the reload settles (it used
  // to unmount at once, dropping keyboard focus to <body>); success moves focus to the list section.
  const [listRetrying, setListRetrying] = useState(false);
  const focusNext = useFocusNext();

  // Guards every state update after an `await` so a request from an identity this component has
  // since remounted away from (key change above) can never write into the new instance's state --
  // belt-and-suspenders alongside the key-based remount itself.
  const aliveRef = useRef(true);
  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  const [formStep, setFormStep] = useState<FormStep>("form");
  const [sourceType, setSourceType] = useState<DatasetSourceType>(DATASET_SOURCE_TYPES[0]);
  const [displayName, setDisplayName] = useState("");
  const [purposes, setPurposes] = useState<Set<DatasetSourcePurpose>>(new Set());
  const [securityClassification, setSecurityClassification] = useState<
    DatasetSourceSecurityClassification | ""
  >("");
  // FTF-H012-P5: the selected type's connection settings and credentials, checked with the API's
  // own rules. A field's problem is shown once the field was left or Review was tried (NN/g:
  // inline validation on blur, never on every keystroke); Review focuses the error summary.
  const [settings, setSettings] = useState<SettingsState>(initialSettings);
  const [left, setLeft] = useState<Set<string>>(new Set());
  const [reviewTried, setReviewTried] = useState(false);
  const [reviewAttempts, setReviewAttempts] = useState(0);
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);

  const [selectedConnectionId, setSelectedConnectionId] = useState<string | null>(null);
  const [purposeToCheck, setPurposeToCheck] = useState<DatasetSourcePurpose | "">("");
  const [authorizeState, setAuthorizeState] = useState<AuthorizeState>("idle");
  const [authorizeMessage, setAuthorizeMessage] = useState<string | null>(null);

  // FTF-UX02 round-2 pre-review round 2 (AUTH-RESULT-SILENT-AND-FOCUS-LOST): "Check authorization"/
  // "Confirm and create"/"Retry" each disable themselves while their request is in flight, and a
  // browser blurs an element the instant it becomes `disabled` -- re-enabling it afterward never
  // gives focus back on its own, so it fell through to `<body>` with nothing announced. Each ref
  // below tracks "was this the busy state a moment ago" so the matching effect can restore focus
  // to the real control (or the only sensible place left) exactly once, right after it is safe to
  // focus again -- never before the DOM has actually dropped `disabled` (same two-step shape as
  // the sibling FTF-0501-UI `pendingAbandon`/`needsFocusOnIdle` fix for the same bug class).
  const wasCheckingRef = useRef(false);
  const wasCreatingRef = useRef(false);
  const pendingRetryFocusRef = useRef(false);

  useEffect(() => {
    if (wasCheckingRef.current && authorizeState !== "checking") {
      document
        .querySelector<HTMLElement>('[data-testid="dataset-source-check-authorization-button"]')
        ?.focus();
    }
    wasCheckingRef.current = authorizeState === "checking";
  }, [authorizeState]);

  useEffect(() => {
    if (wasCreatingRef.current && !creating && createError) {
      // On success the preview section unmounts instead (handled by resetForm), so this only
      // ever fires on the real failure path -- never stealing focus from the fresh form.
      document.querySelector<HTMLElement>('[data-testid="dataset-source-confirm-button"]')?.focus();
    }
    wasCreatingRef.current = creating;
  }, [creating, createError]);

  // Set true ONLY in a genuine retry failure branch below (never on the transient `setListError
  // (null)` at the top of a retry, which would otherwise race this same ref if it were instead
  // keyed off "listError just became falsy") -- so this effect only ever fires on a real repeat
  // failure, landing focus on the newly (re)mounted Retry button rather than `<body>`.
  useEffect(() => {
    if (pendingRetryFocusRef.current && listError) {
      pendingRetryFocusRef.current = false;
      document
        .querySelector<HTMLElement>('[data-testid="dataset-source-list-retry-button"]')
        ?.focus();
    }
  }, [listError]);

  async function refreshConnections(options?: { focusRetryOnFailure?: boolean }) {
    const inPlace = options?.focusRetryOnFailure === true;
    if (inPlace) setListRetrying(true);
    else setListError(null);
    const failed = (message: string) => {
      setListRetrying(false);
      setListError(message);
      if (options?.focusRetryOnFailure) pendingRetryFocusRef.current = true;
      // The same message again does not re-run the effect above: hand focus to the Retry that
      // stayed on screen (a no-op when it already has it).
      if (inPlace) {
        focusNext(() =>
          document.querySelector<HTMLElement>('[data-testid="dataset-source-list-retry-button"]'),
        );
      }
    };
    try {
      const response = await fetch(
        datasetSourceConnectionsUrl(apiBaseUrl, organizationId, projectId),
        {
          credentials: "include",
        },
      );
      if (!aliveRef.current) return;
      if (!response.ok) {
        failed(await readErrorDetail(response, locale));
        return;
      }
      const body = await response.json().catch(() => null);
      if (!aliveRef.current) return;
      // FTF-UX02 round-2 pre-review round 1 (ERRORS-NOT-ANNOUNCED-0500A): a 200 whose body is not
      // an array (an object like `{items: []}`, `null`, a string, ...) used to crash the component
      // outright (`connections?.find is not a function`) or spin the loading state forever -- a
      // malformed 2xx is never success (Law 17), so it becomes a typed, retryable, announced error.
      if (!Array.isArray(body) || !body.every(isConnectionSummary)) {
        failed(phrase("responseMalformedRetryable", locale));
        return;
      }
      setListRetrying(false);
      setListError(null);
      setConnections(body);
      if (inPlace) {
        focusNext(() => {
          // Made focusable only when focus is sent to it (it is not a Tab stop).
          const heading = document.querySelector<HTMLElement>("#dataset-source-list-heading");
          heading?.setAttribute("tabindex", "-1");
          return heading;
        });
      }
    } catch (caught) {
      if (!aliveRef.current) return;
      // A thrown fetch (offline, DNS failure, a dropped connection) used to leave the loading
      // state showing forever with an unhandled rejection and nothing announced to assistive tech.
      failed(networkErrorMessage(caught, locale));
    }
  }

  // Deliberately runs once per identity triple, not on every keystroke of
  // the in-progress "New connection" form below.
  useEffect(() => {
    void refreshConnections();
  }, [apiBaseUrl, organizationId, projectId]);

  function togglePurpose(purpose: DatasetSourcePurpose) {
    setPurposes((previous) => {
      const next = new Set(previous);
      if (next.has(purpose)) {
        next.delete(purpose);
      } else {
        next.add(purpose);
      }
      return next;
    });
  }

  const formIsReadyForReview =
    displayName.trim().length > 0 && purposes.size > 0 && securityClassification !== "";

  const settingsProblems = validateSettings(sourceType, settings);
  const shownProblems: Record<string, Problem> = Object.fromEntries(
    Object.entries(settingsProblems).filter(
      // Filter rows and the trace schema have no single field to leave: their problems show
      // once Review was tried, never while they are being built (no premature alerts).
      ([key]) => reviewTried || (left.has(key) && !key.startsWith("filter") && key !== "schema"),
    ),
  );
  const summary = reviewTried
    ? Object.entries(settingsProblems).map(([key, problem]) => ({
        fieldId: key === "schema" ? "dataset-source-trace-schema" : settingId(key),
        message: problemText(problem, locale),
      }))
    : [];

  function handleReview(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!formIsReadyForReview) {
      return;
    }
    if (Object.keys(settingsProblems).length > 0) {
      setReviewTried(true);
      setReviewAttempts((n) => n + 1);
      return;
    }
    setCreateError(null);
    setFormStep("preview");
  }

  function handleBackToEdit() {
    setFormStep("form");
  }

  function resetForm() {
    setSourceType(DATASET_SOURCE_TYPES[0]);
    setDisplayName("");
    setPurposes(new Set());
    setSecurityClassification("");
    setSettings(initialSettings());
    setLeft(new Set());
    setReviewTried(false);
    setFormStep("form");
  }

  async function handleConfirmCreate() {
    setCreating(true);
    setCreateError(null);
    try {
      const response = await fetch(
        datasetSourceConnectionsUrl(apiBaseUrl, organizationId, projectId),
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          body: JSON.stringify({
            source_type: sourceType,
            display_name: displayName,
            allowed_purposes: Array.from(purposes),
            security_classification: securityClassification,
            ...buildSourceBody(sourceType, settings),
          }),
        },
      );
      if (!aliveRef.current) return;
      if (!response.ok) {
        // Preserve the draft on a real failure -- never revert the user's
        // own in-progress entries back to empty fields.
        setCreateError(await readErrorDetail(response, locale));
        return;
      }
      const created: unknown = await response.json().catch(() => null);
      if (!aliveRef.current) return;
      if (!isConnectionSummary(created)) {
        // FTF-H012-P6-F1: an answer that is not a source is said, and the draft is kept (Law 17).
        setCreateError(phrase("responseMalformedRetryable", locale));
        return;
      }
      setConnections((previous) => (previous ? [...previous, created] : [created]));
      setSelectedConnectionId(created.id);
      setAuthorizeState("idle");
      setAuthorizeMessage(null);
      resetForm();
    } catch (caught) {
      // FTF-UX02 round-2 pre-review round 1 (ERRORS-NOT-ANNOUNCED-0500A): a dropped connection
      // here used to throw past this function's own `finally` as an unhandled rejection, leaving
      // the preview showing with no error and `creating` never cleared except by the `finally`.
      if (!aliveRef.current) return;
      setCreateError(networkErrorMessage(caught, locale));
    } finally {
      if (aliveRef.current) setCreating(false);
    }
  }

  function handleSelectConnection(connection: DatasetSourceConnectionSummary) {
    setSelectedConnectionId(connection.id);
    setPurposeToCheck("");
    setAuthorizeState("idle");
    setAuthorizeMessage(null);
  }

  async function handleCheckAuthorization() {
    if (!selectedConnectionId || !purposeToCheck) {
      return;
    }
    setAuthorizeState("checking");
    setAuthorizeMessage(null);
    try {
      const response = await fetch(
        datasetSourceAuthorizeUrl(apiBaseUrl, organizationId, projectId, selectedConnectionId),
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          credentials: "include",
          body: JSON.stringify({ purpose: purposeToCheck }),
        },
      );
      if (!aliveRef.current) return;
      if (response.status === 403) {
        setAuthorizeState("denied");
        setAuthorizeMessage(await readErrorDetail(response, locale));
        return;
      }
      if (!response.ok) {
        setAuthorizeState("idle");
        setAuthorizeMessage(await readErrorDetail(response, locale));
        return;
      }
      setAuthorizeState("authorized");
      setAuthorizeMessage(null);
    } catch (caught) {
      // FTF-UX02 round-2 pre-review round 1 (ERRORS-NOT-ANNOUNCED-0500A): a dropped connection
      // here used to leave "Check authorization" disabled forever (`checking` state) with an
      // unhandled rejection and nothing announced -- now a typed, retryable, announced error.
      if (!aliveRef.current) return;
      setAuthorizeState("idle");
      setAuthorizeMessage(networkErrorMessage(caught, locale));
    }
  }

  const selectedConnection =
    connections?.find((connection) => connection.id === selectedConnectionId) ?? null;

  function connectionStatusLabel(status: string): string {
    if (status === "active") return phrase("connectionStatusActive", locale);
    if (status === "revoked") return phrase("connectionStatusRevoked", locale);
    return status;
  }

  return (
    <div data-testid="dataset-source-selector" lang={resolveLocale(locale)} dir={dirFor(locale)}>
      <section data-testid="dataset-source-list-section">
        <h2 id="dataset-source-list-heading">{phrase("datasetSourceHeading", locale)}</h2>
        {listError && (
          <div data-testid="dataset-source-list-error-section">
            <p role="alert" data-testid="dataset-source-list-error">
              {listError}
            </p>
            <Button
              variant="secondary"
              data-testid="dataset-source-list-retry-button"
              busy={listRetrying}
              onClick={() => void refreshConnections({ focusRetryOnFailure: true })}
            >
              {phrase("retry", locale)}
            </Button>
          </div>
        )}
        {connections === null && !listError && (
          <PendingView
            phase="busy"
            label={phrase("datasetSourceLoading", locale)}
            locale={locale}
          />
        )}
        {connections !== null && connections.length === 0 && !listError && (
          <div data-testid="dataset-source-empty-state">
            <EmptyState
              title={phrase("noConnectionsTitle", locale)}
              why={phrase("noConnectionsWhy", locale)}
              action={
                <Button
                  data-testid="dataset-source-empty-state-action"
                  onClick={() => document.getElementById("dataset-source-display-name")?.focus()}
                >
                  {phrase("newConnectionHeading", locale)}
                </Button>
              }
            />
          </div>
        )}
        <ul data-testid="dataset-source-connection-list">
          {(connections ?? []).map((connection) => (
            <li key={connection.id}>
              <Button
                variant="secondary"
                data-testid={`dataset-source-option-${connection.id}`}
                aria-pressed={selectedConnectionId === connection.id}
                onClick={() => handleSelectConnection(connection)}
              >
                <bdi>{connection.display_name}</bdi> ({vocabLabel(connection.source_type, locale)},{" "}
                {vocabLabel(connection.security_classification, locale)},{" "}
                {connectionStatusLabel(connection.connection_status)})
              </Button>
            </li>
          ))}
        </ul>
      </section>

      <section data-testid="dataset-source-new-connection-section">
        <h2>{phrase("newConnectionHeading", locale)}</h2>
        {createError && (
          <p role="alert" data-testid="dataset-source-create-error">
            {createError}
          </p>
        )}

        {formStep === "form" && (
          <form onSubmit={handleReview} data-testid="dataset-source-form" noValidate>
            <ErrorSummary errors={summary} locale={locale} submitCount={reviewAttempts} />
            {/* FTF-UX02 round-2 pre-review round 1 (LABELS-ABOVE-FIELDS): block labels, same fix
                as `Field` itself -- real layout, not DOM order, is what NN/g forms measures. */}
            <label
              htmlFor="dataset-source-type"
              style={{ display: "block", marginBlockEnd: "var(--space-1)" }}
            >
              {phrase("sourceTypeLabel", locale)}
            </label>
            <select
              id="dataset-source-type"
              data-testid="dataset-source-type-select"
              value={sourceType}
              onChange={(event) => setSourceType(event.target.value as DatasetSourceType)}
            >
              <optgroup label={t5("ingestionGroup", locale)}>
                {INGESTION_TYPES.map((type) => (
                  <option key={type} value={type}>
                    {vocabLabel(type, locale)}
                  </option>
                ))}
              </optgroup>
              <optgroup label={t5("uploadGroup", locale)}>
                {DIRECT_UPLOAD_TYPES.map((type) => (
                  <option key={type} value={type}>
                    {vocabLabel(type, locale)}
                  </option>
                ))}
              </optgroup>
            </select>

            <Field
              id="dataset-source-display-name"
              data-testid="dataset-source-display-name-input"
              label={phrase("displayNameLabel", locale)}
              requirement="required"
              locale={locale}
              value={displayName}
              onChange={(event) => setDisplayName(event.target.value)}
              required
            />

            <fieldset data-testid="dataset-source-purposes-fieldset">
              <legend>{phrase("allowedPurposesLegend", locale)}</legend>
              {DATASET_SOURCE_PURPOSES.map((purpose) => (
                <label key={purpose}>
                  <input
                    type="checkbox"
                    data-testid={`dataset-source-purpose-${purpose}`}
                    checked={purposes.has(purpose)}
                    onChange={() => togglePurpose(purpose)}
                  />
                  {vocabLabel(purpose, locale)}
                </label>
              ))}
            </fieldset>

            <label
              htmlFor="dataset-source-security-classification"
              style={{ display: "block", marginBlockEnd: "var(--space-1)" }}
            >
              {phrase("securityClassificationLabel", locale)}
            </label>
            <select
              id="dataset-source-security-classification"
              data-testid="dataset-source-security-classification-select"
              value={securityClassification}
              onChange={(event) =>
                setSecurityClassification(
                  event.target.value as DatasetSourceSecurityClassification | "",
                )
              }
            >
              <option value="">{phrase("selectPlaceholder", locale)}</option>
              {DATASET_SOURCE_SECURITY_CLASSIFICATIONS.map((classification) => (
                <option key={classification} value={classification}>
                  {vocabLabel(classification, locale)}
                </option>
              ))}
            </select>

            <DatasetSourceSettings
              type={sourceType}
              state={settings}
              onChange={setSettings}
              shown={shownProblems}
              onLeave={(key) => setLeft((previous) => new Set(previous).add(key))}
              locale={locale}
            />

            <Button
              type="submit"
              data-testid="dataset-source-review-button"
              // FTF-H012-P5: a mouse press keeps focus in the field being edited, so its blur
              // check (which adds an error line above) cannot shift this button away before the
              // click lands; the click itself then checks every field and shows the summary.
              onMouseDown={(event) => event.preventDefault()}
              disabled={!formIsReadyForReview}
            >
              {phrase("reviewButton", locale)}
            </Button>
          </form>
        )}

        {formStep === "preview" && (
          // FTF-H012-P5 (pre-review r1, OVERFLOW-LONG-NAMES): every reviewed value wraps -- the
          // API's longest valid names (a 63-character bucket, a 200-character display name) never
          // push the page sideways (WCAG 1.4.10 reflow).
          <div data-testid="dataset-source-preview" style={{ overflowWrap: "anywhere" }}>
            <p data-testid="dataset-source-preview-notice">{phrase("previewNotice", locale)}</p>
            <dl>
              <dt>{phrase("previewSourceTypeLabel", locale)}</dt>
              <dd data-testid="dataset-source-preview-source-type">
                {vocabLabel(sourceType, locale)}
              </dd>
              <dt>{phrase("previewDisplayNameLabel", locale)}</dt>
              <dd data-testid="dataset-source-preview-display-name">
                <bdi>{displayName}</bdi>
              </dd>
              <dt>{phrase("previewCredentialScopeLabel", locale)}</dt>
              <dd data-testid="dataset-source-preview-credential">
                {fieldsFor(sourceType).secrets.length > 0
                  ? phrase("credentialProvided", locale)
                  : phrase("credentialNotProvided", locale)}
              </dd>
              <dt>{phrase("previewPurposesLabel", locale)}</dt>
              <dd data-testid="dataset-source-preview-purposes">
                {Array.from(purposes)
                  .map((purpose) => vocabLabel(purpose, locale))
                  .join(resolveLocale(locale) === "ar" ? "، " : ", ")}
              </dd>
              <dt>{phrase("previewPrivacyBoundaryLabel", locale)}</dt>
              <dd data-testid="dataset-source-preview-security-classification">
                {vocabLabel(securityClassification, locale)}
              </dd>
              {connectorOf(sourceType) !== null ? (
                <>
                  <dt>{t5("previewSettingsLabel", locale)}</dt>
                  <dd data-testid="dataset-source-preview-settings">
                    <dl>
                      {previewSettings(sourceType, settings).map(([label, value]) => (
                        <div key={label}>
                          <dt>{t5(label, locale)}</dt>
                          <dd dir="ltr" style={{ overflowWrap: "anywhere" }}>
                            <bdi>{value}</bdi>
                          </dd>
                        </div>
                      ))}
                      {settings.filters.length > 0 && connectorOf(sourceType) === "database" ? (
                        <div>
                          <dt>{t5("dbFilters", locale)}</dt>
                          <dd>{t5("previewFilters", locale, { n: settings.filters.length })}</dd>
                        </div>
                      ) : null}
                    </dl>
                  </dd>
                </>
              ) : null}
            </dl>
            <Button
              variant="secondary"
              data-testid="dataset-source-back-button"
              onClick={handleBackToEdit}
              disabled={creating}
            >
              {phrase("backButton", locale)}
            </Button>
            <Button
              data-testid="dataset-source-confirm-button"
              onClick={handleConfirmCreate}
              disabled={creating}
            >
              {phrase("confirmCreateButton", locale)}
            </Button>
          </div>
        )}
      </section>

      {selectedConnection && (
        <section data-testid="dataset-source-authorization-section">
          <h2>{phrase("authorizationHeading", locale)}</h2>
          <p data-testid="dataset-source-authorization-selected-connection">
            <bdi>{selectedConnection.display_name}</bdi>
          </p>
          {/* FTF-UX02 round-2 pre-review round 2 (LABELS-ABOVE-FIELDS-PURPOSE-TO-CHECK): this
              label was missed when the other four got the same block-layout fix last round --
              real layout (not DOM order) still put it beside, not above, its select. */}
          <label
            htmlFor="dataset-source-purpose-to-check"
            style={{ display: "block", marginBlockEnd: "var(--space-1)" }}
          >
            {phrase("purposeToCheckLabel", locale)}
          </label>
          <select
            id="dataset-source-purpose-to-check"
            data-testid="dataset-source-purpose-to-check-select"
            value={purposeToCheck}
            onChange={(event) => setPurposeToCheck(event.target.value as DatasetSourcePurpose | "")}
          >
            <option value="">{phrase("selectPlaceholder", locale)}</option>
            {DATASET_SOURCE_PURPOSES.map((purpose) => (
              <option key={purpose} value={purpose}>
                {vocabLabel(purpose, locale)}
              </option>
            ))}
          </select>
          <Button
            data-testid="dataset-source-check-authorization-button"
            onClick={handleCheckAuthorization}
            disabled={!purposeToCheck || authorizeState === "checking"}
          >
            {phrase("checkAuthorizationButton", locale)}
          </Button>
          {authorizeState === "authorized" && (
            // FTF-UX02 round-2 pre-review round 2 (AUTH-RESULT-SILENT-AND-FOCUS-LOST): a
            // successful check had no role/aria-live anywhere, so a screen-reader user who just
            // triggered it heard nothing at all -- "status", not "alert" (this is good news).
            <p role="status" data-testid="dataset-source-authorization-result-authorized">
              {phrase("authorizedResult", locale)}
            </p>
          )}
          {authorizeState === "denied" && (
            <p role="alert" data-testid="dataset-source-authorization-result-denied">
              {authorizeMessage}
            </p>
          )}
          {authorizeState === "idle" && authorizeMessage && (
            <p role="alert" data-testid="dataset-source-authorization-error">
              {authorizeMessage}
            </p>
          )}
          {/* FTF-H012-P6: imports from the selected source (never from a direct upload). */}
          {connectorOf(selectedConnection.source_type) !== null ? (
            <DatasetSourceIngestionPanel
              key={selectedConnection.id}
              apiBaseUrl={apiBaseUrl}
              organizationId={organizationId}
              projectId={projectId}
              connectionId={selectedConnection.id}
              allowedPurposes={selectedConnection.allowed_purposes}
              locale={locale}
            />
          ) : (
            <p data-testid="ingestion-upload-note">{t6("uploadNote", locale)}</p>
          )}
        </section>
      )}
    </div>
  );
}
