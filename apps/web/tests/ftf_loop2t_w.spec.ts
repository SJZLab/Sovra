// @vitest-environment jsdom
//
// FTF-LOOP-2-T-W -- the API's 503 `{"detail":"database_busy"}` (Retry-After: 5; nothing was changed)
// and any other unmapped 5xx are shown with the shared server text, never the raw code.
//
// (S)  the shared helpers (ui/errors.ts) and target-application/common.ts failure texts;
// (E1-E13) each changed screen, rendered, with one request answering 503 database_busy: the shared
//      busy text is visible (and in Arabic where the code is locale-sensitive), the raw code is not,
//      the error is announced, and an outage is never shown as an empty state;
// (B1) the ingestion panel keeps driving across a busy step; (B2) a busy export create is resumable
//      with the SAME Idempotency-Key; (B3) a busy role assign / revoke is retryable, the assign with
//      the SAME key.
//
// Every text is compared against a literal string, never against `phrase()` itself, so a fault in
// the phrase table cannot pass by agreement. Each test names, in a comment, the revert that turns it
// red.
import { createElement } from "react";

import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";

import { CapabilityCompatibilityUI } from "../components/artifact-capabilities/capability_compatibility_ui";
import { ModelToArtifactMappingUI } from "../components/artifact-capabilities/model_to_artifact_mapping_ui";
import { CostProfileSearchPanel } from "../components/cost-and-model-search/costprofile_schema_ui";
import { DatasetIssueResolutionUI } from "../components/dataset-factory/dataset_issue_resolution_ui";
import {
  DatasetMappingWizard,
  replyError as wizardReplyError,
} from "../components/dataset-factory/dataset_mapping_wizard_ui";
import { DatasetReport } from "../components/dataset-factory/dataset_report_ui";
import { DatasetReview } from "../components/dataset-factory/dataset_review_ui";
import { classifyFailure } from "../components/dataset-factory/resumable_dataset_upload_ui";
import {
  DatasetSourceIngestionPanel,
  ingestionsUrl,
  stateText,
} from "../components/dataset-factory/dataset_source_ingestion_panel_ui";
import { codeText, t6 } from "../components/dataset-factory/strings_h012_p6";
import {
  DatasetSourceSelectorPurposeAuthorizationUi,
  datasetSourceConnectionsUrl,
} from "../components/dataset-factory/dataset_source_selector_purpose_authorization_ui";
import { EvaluationCaseEditorImport } from "../components/evaluation-factory/evaluation_case_editor_import";
import { SuiteValidationLocking } from "../components/evaluation-factory/suite_validation_locking";
import { ModelCatalogUI } from "../components/litellm-gateway/model_catalog_ui";
import {
  MODEL_ACTIONS,
  ModelVersionPanel,
} from "../components/model-import/model_version_panel_ui";
import { failureMessage, safeFailureMessage } from "../components/target-application/common";
import {
  DATABASE_BUSY,
  isServerFailure,
  serverError,
  serverFailureText,
} from "../components/ui/errors";
import {
  API as API_0520,
  DATASET as DATASET_0520,
  EXPORT_DONE,
  ITEM_A,
  ITEMS,
  MY_ROLE,
  ORG as ORG_0520,
  PROJECT as PROJECT_0520,
  QUEUE,
  RESPONSES,
  URLS,
  exportRow,
  fullRoutes,
  item,
  queue,
  type RouteTable,
} from "./support/ftf_0520_fixtures";

// ---------------------------------------------------------------------------------------------
// Literal texts (never phrase() itself)
// ---------------------------------------------------------------------------------------------
const EN_BUSY = "The service is busy right now and could not finish this.";
const EN_BUSY_NEXT = "Wait a few seconds, then try again.";
const EN_BUSY_FULL = `${EN_BUSY} ${EN_BUSY_NEXT}`;
const AR_BUSY = "الخدمة مشغولة الآن ولم تتمكن من إكمال هذا.";
const AR_BUSY_NEXT = "انتظر بضع ثوانٍ ثم حاول مرة أخرى.";
const AR_BUSY_FULL = `${AR_BUSY} ${AR_BUSY_NEXT}`;
const EN_SERVER = (s: number) => `The service had a problem (${s}).`;
const EN_SERVER_NEXT = "Wait a minute, then try again.";
const AR_SERVER = (s: number) => `واجهت الخدمة مشكلة (${s}).`;
const AR_SERVER_NEXT = "انتظر دقيقة ثم حاول مرة أخرى.";

// ---------------------------------------------------------------------------------------------
// One route-table fetch stub for every screen (real `Response` objects, as the browser gives).
// ---------------------------------------------------------------------------------------------
type Rep =
  | { status: number; body?: unknown; headers?: Record<string, string>; raw?: string }
  | "reject"
  | "hang";
interface Route {
  method: string;
  match: (url: string) => boolean;
  reply: Rep | ((n: number, init: RequestInit) => Rep);
}
interface Call {
  method: string;
  url: string;
  headers: Headers;
  body: unknown;
}
let calls: Call[] = [];

const BUSY: Rep = {
  status: 503,
  body: { detail: "database_busy" },
  headers: { "Retry-After": "5" },
};
const ok = (body: unknown, status = 200): Rep => ({ status, body });

const eq = (u: string) => (url: string) => url === u;
const starts = (u: string) => (url: string) => url.startsWith(u);
const pathEnds = (p: string) => (url: string) => new URL(url).pathname.endsWith(p);

function stub(routes: Route[], fallback: Rep = { status: 404, body: { detail: "not_found" } }) {
  calls = [];
  const counts = new Map<Route, number>();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: string, init: RequestInit = {}) => {
      const url = String(input);
      const method = init.method ?? "GET";
      let body: unknown = undefined;
      if (typeof init.body === "string") {
        try {
          body = JSON.parse(init.body);
        } catch {
          body = init.body;
        }
      }
      calls.push({ method, url, headers: new Headers(init.headers), body });
      const route = routes.find((r) => r.method === method && r.match(url));
      let rep: Rep = fallback;
      if (route) {
        const n = counts.get(route) ?? 0;
        counts.set(route, n + 1);
        rep = typeof route.reply === "function" ? route.reply(n, init) : route.reply;
      }
      if (rep === "reject") throw new TypeError("Failed to fetch");
      if (rep === "hang") return new Promise(() => undefined);
      // A body that is not JSON at all (a proxy's HTML error page).
      if (rep.raw !== undefined)
        return new Response(rep.raw, {
          status: rep.status,
          headers: { "Content-Type": "text/html" },
        });
      return new Response(JSON.stringify(rep.body ?? {}), {
        status: rep.status,
        headers: { "Content-Type": "application/json", ...(rep.headers ?? {}) },
      });
    }),
  );
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

/** The raw code is never in the rendered text (attributes are not text). */
function expectNoRawCode() {
  expect(document.body.textContent ?? "").not.toContain("database_busy");
}

// FTF-LOOP-2-T-W2 sweep: the same flows answered by a 500 with a code no screen maps.
const W2_CODE = "w2_unmapped_code";
const W2_500: Rep = { status: 500, body: { detail: W2_CODE } };
const EN_SERVER_FULL = `${EN_SERVER(500)} ${EN_SERVER_NEXT}`;
const AR_SERVER_FULL = `${AR_SERVER(500)} ${AR_SERVER_NEXT}`;
/** A W2 answer never shows its code, and is never the busy text (en or ar). */
function expectW2NoCodeNotBusy() {
  const text = document.body.textContent ?? "";
  expect(text).not.toContain(W2_CODE);
  expect(text).not.toContain(EN_BUSY);
  expect(text).not.toContain(AR_BUSY);
}

// =============================================================================================
// (S) Shared helpers
// =============================================================================================
describe("(S) shared helpers", () => {
  // Revert errors.ts/phrases.ts additions -> the imports fail, every case red. Reverting the
  // database_busy branch of serverError -> the busy cases read "The service had a problem (503)."
  test("S1 serverError / serverFailureText: database_busy has its own text and next step, en and ar", () => {
    expect(DATABASE_BUSY).toBe("database_busy");
    expect(serverError(503, "database_busy", "en")).toEqual({
      message: EN_BUSY,
      kind: "retry",
      recoveryText: EN_BUSY_NEXT,
    });
    expect(serverError(503, "database_busy", "ar")).toEqual({
      message: AR_BUSY,
      kind: "retry",
      recoveryText: AR_BUSY_NEXT,
    });
    expect(serverFailureText(503, "database_busy", "en")).toBe(EN_BUSY_FULL);
    expect(serverFailureText(503, "database_busy", "ar")).toBe(AR_BUSY_FULL);
  });

  // Revert the generic branch (or the serverProblem/serverProblemNext phrases) -> red.
  test("S2 a generic 503 / 500 (any other or no detail) names the status and the longer wait, en and ar", () => {
    for (const [status, detail] of [
      [503, null],
      [500, "internal_error"],
      [500, undefined],
    ] as const) {
      expect(serverError(status, detail, "en")).toEqual({
        message: EN_SERVER(status),
        kind: "retry",
        recoveryText: EN_SERVER_NEXT,
      });
      expect(serverFailureText(status, detail, "en")).toBe(
        `${EN_SERVER(status)} ${EN_SERVER_NEXT}`,
      );
      expect(serverFailureText(status, detail, "ar")).toBe(
        `${AR_SERVER(status)} ${AR_SERVER_NEXT}`,
      );
      expect(serverFailureText(status, detail, "en")).not.toContain("internal_error");
    }
    expect([499, 500, 503, 599, 600].map(isServerFailure)).toEqual([
      false,
      true,
      true,
      true,
      false,
    ]);
  });

  // Revert common.ts failureMessage to failureWord("server") -> the database_busy cases read the
  // generic text; revert safeFailureMessage to `detail: null` -> its database_busy cases are red.
  test("S3 failureMessage / safeFailureMessage: 503 database_busy is the busy text; 502 with no detail keeps the exact server text", () => {
    const busy = { kind: "http", status: 503, detail: "database_busy" } as const;
    expect(failureMessage(busy, "en")).toBe(EN_BUSY_FULL);
    expect(failureMessage(busy, "ar")).toBe(AR_BUSY_FULL);
    expect(safeFailureMessage(busy, "en")).toBe(EN_BUSY_FULL);
    expect(safeFailureMessage(busy, "ar")).toBe(AR_BUSY_FULL);
    const bad = { kind: "http", status: 502, detail: null } as const;
    expect(failureMessage(bad, "en")).toBe(
      "The service had a problem (502). Wait a minute, then try again.",
    );
    expect(safeFailureMessage(bad, "en")).toBe(
      "The service had a problem (502). Wait a minute, then try again.",
    );
    expect(failureMessage(bad, "ar")).toBe(
      "واجهت الخدمة مشكلة (502). انتظر دقيقة ثم حاول مرة أخرى.",
    );
    // An unmapped 5xx in safeFailureMessage's default branch carries the detail too.
    expect(safeFailureMessage({ kind: "http", status: 507, detail: "database_busy" }, "en")).toBe(
      EN_BUSY_FULL,
    );
  });
});

// =============================================================================================
// Fixtures shared by the FTF-0214 / 0308 / 0309 / 1301 screens (as in ftf_ux05_r3.spec.ts)
// =============================================================================================
const API = "http://localhost:8000";
const ORG = "11111111-1111-1111-1111-111111111111";
const CONN = "22222222-2222-2222-2222-222222222222";
const PROJECT = "33333333-3333-3333-3333-333333333333";
const ALIAS = "llama-3-8b-instruct";
const PROJECTS_PATH = `/api/v1/organizations/${ORG}/projects`;
const ARTIFACTS_PATH = `/api/v1/organizations/${ORG}/artifacts`;
const CAP_PATH = `/api/v1/organizations/${ORG}/connections/litellm/${CONN}/models/${ALIAS}/capabilities`;
const SEARCH_PATH = `/api/v1/organizations/${ORG}/projects/${PROJECT}/costs/cost-per-success/search`;

type Locale = "en" | "ar";

describe("(E) the changed screens show a busy database in the shared words", () => {
  // ---------------------------------------------------------------------------------------- E1
  const SUITE = "44444444-4444-4444-4444-444444444444";
  const CASES_URL = `${API}/api/v1/organizations/${ORG}/projects/${PROJECT}/evaluation-suites/${SUITE}/cases`;
  function renderCaseEditor(locale: Locale) {
    render(
      createElement(EvaluationCaseEditorImport, {
        apiBaseUrl: API,
        organizationId: ORG,
        projectId: PROJECT,
        suiteId: SUITE,
        locale,
      }),
    );
  }
  // Revert evaluation_case_editor_import.tsx readFailure -> en shows the raw "database_busy" (and
  // the list recovery line), ar shows errGeneric: both red.
  test.each([
    ["en", EN_BUSY_FULL],
    ["ar", AR_BUSY_FULL],
  ] as const)(
    "E1 case editor: a busy list load is the shared busy text (%s), not an empty list",
    async (locale, want) => {
      stub([{ method: "GET", match: starts(CASES_URL), reply: BUSY }]);
      renderCaseEditor(locale);
      fireEvent.click(screen.getByTestId("load-cases-button"));
      await waitFor(() => expect(screen.getByTestId("list-error")).toBeTruthy());
      const alert = screen.getByTestId("list-error");
      expect(alert.getAttribute("role")).toBe("alert");
      expect(alert.textContent).toBe(want);
      expect(screen.queryByTestId("case-list")).toBeNull();
      expect(screen.queryByTestId("empty-state-import-action")).toBeNull();
      expectNoRawCode();
    },
  );

  // Revert evaluation_case_editor_import.tsx readFailure to the busy-only branch -> en shows the
  // raw code, ar errGeneric: both red.
  test.each([
    ["en", EN_SERVER_FULL],
    ["ar", AR_SERVER_FULL],
  ] as const)(
    "W2-E1 case editor: a 500 with an unmapped code is the shared server text (%s), not an empty list",
    async (locale, want) => {
      stub([{ method: "GET", match: starts(CASES_URL), reply: W2_500 }]);
      renderCaseEditor(locale);
      fireEvent.click(screen.getByTestId("load-cases-button"));
      await waitFor(() => expect(screen.getByTestId("list-error")).toBeTruthy());
      const alert = screen.getByTestId("list-error");
      expect(alert.getAttribute("role")).toBe("alert");
      expect(alert.textContent).toBe(want);
      expect(screen.queryByTestId("case-list")).toBeNull();
      expect(screen.queryByTestId("empty-state-import-action")).toBeNull();
      expectW2NoCodeNotBusy();
    },
  );

  // ---------------------------------------------------------------------------------------- E2
  function renderCatalog(locale: Locale) {
    render(
      createElement(ModelCatalogUI, {
        apiBaseUrl: API,
        organizationId: ORG,
        connectionId: CONN,
        locale,
      }),
    );
  }
  // Revert model_catalog_ui.tsx readErrorDetail -> uiError(body.detail): the raw code, en and ar.
  test.each([
    ["en", EN_BUSY, EN_BUSY_NEXT],
    ["ar", AR_BUSY, AR_BUSY_NEXT],
  ] as const)(
    "E2 model catalog: a busy project load is the shared busy text (%s), not 'No projects found'",
    async (locale, message, next) => {
      stub([{ method: "GET", match: pathEnds(PROJECTS_PATH), reply: BUSY }]);
      renderCatalog(locale);
      fireEvent.click(screen.getByTestId("load-projects-button"));
      await waitFor(() => expect(screen.getByTestId("projects-error")).toBeTruthy());
      expect(screen.getByTestId("projects-error").getAttribute("role")).toBe("alert");
      expect(screen.getByTestId("projects-error").textContent).toBe(message);
      expect(screen.getByTestId("projects-error-recovery").textContent).toBe(next);
      expect(screen.queryByTestId("projects-reload-button")).toBeNull();
      expect(screen.queryByText("No projects found")).toBeNull();
      expectNoRawCode();
    },
  );

  // Revert model_catalog_ui.tsx readErrorDetail to the busy-only branch -> the raw code, red.
  test.each([
    ["en", EN_SERVER(500), EN_SERVER_NEXT],
    ["ar", AR_SERVER(500), AR_SERVER_NEXT],
  ] as const)(
    "W2-E2 model catalog: a 500 project load with an unmapped code is the shared server text (%s), not 'No projects found'",
    async (locale, message, next) => {
      stub([{ method: "GET", match: pathEnds(PROJECTS_PATH), reply: W2_500 }]);
      renderCatalog(locale);
      fireEvent.click(screen.getByTestId("load-projects-button"));
      await waitFor(() => expect(screen.getByTestId("projects-error")).toBeTruthy());
      expect(screen.getByTestId("projects-error").getAttribute("role")).toBe("alert");
      expect(screen.getByTestId("projects-error").textContent).toBe(message);
      expect(screen.getByTestId("projects-error-recovery").textContent).toBe(next);
      expect(screen.queryByTestId("projects-reload-button")).toBeNull();
      expect(screen.queryByText("No projects found")).toBeNull();
      expectW2NoCodeNotBusy();
    },
  );

  // FTF-LOOP-2-T-W2 (Control plane, option A): a 500 with any other code is the shared server text
  // (not the busy text, not the raw code); a non-5xx keeps this screen's certified wording (the raw
  // code, as ftf_0214 pins). Narrowing the branch back to database_busy, or widening it past 5xx,
  // turns this red.
  test("E2b model catalog: a 500 with another code is the shared server text, not the busy text; a 4xx keeps the screen's own wording", async () => {
    stub([
      {
        method: "GET",
        match: pathEnds(PROJECTS_PATH),
        reply: ok({ detail: "internal_error" }, 500),
      },
    ]);
    renderCatalog("en");
    fireEvent.click(screen.getByTestId("load-projects-button"));
    await waitFor(() => expect(screen.getByTestId("projects-error")).toBeTruthy());
    expect(screen.getByTestId("projects-error").textContent).toBe(EN_SERVER(500));
    expect(screen.getByTestId("projects-error-recovery").textContent).toBe(EN_SERVER_NEXT);
    expect(document.body.textContent).not.toContain("internal_error");
    expect(document.body.textContent).not.toContain(EN_BUSY);
    cleanup();
    stub([
      {
        method: "GET",
        match: pathEnds(PROJECTS_PATH),
        reply: ok({ detail: "internal_error" }, 400),
      },
    ]);
    renderCatalog("en");
    fireEvent.click(screen.getByTestId("load-projects-button"));
    await waitFor(() => expect(screen.getByTestId("projects-error")).toBeTruthy());
    expect(screen.getByTestId("projects-error").textContent).toBe("internal_error");
    expect(document.body.textContent).not.toContain(EN_SERVER(400));
  });

  // ---------------------------------------------------------------------------------------- E3
  // Revert capability_compatibility_ui.tsx readErrorDetail -> the raw code is the alert text.
  test("E3 capability compatibility: a busy check is the shared busy text with its next step", async () => {
    stub([{ method: "GET", match: pathEnds(CAP_PATH), reply: BUSY }]);
    render(
      createElement(CapabilityCompatibilityUI, {
        apiBaseUrl: API,
        organizationId: ORG,
        connectionId: CONN,
        projectId: PROJECT,
        modelName: ALIAS,
        locale: "en",
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Check compatibility" }));
    await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
    expect(screen.getByRole("alert").textContent).toBe(EN_BUSY);
    expect(screen.getByTestId("compat-error-recovery").textContent).toBe(EN_BUSY_NEXT);
    expectNoRawCode();
  });

  // Revert capability_compatibility_ui.tsx readErrorDetail to the busy-only branch -> the raw code.
  test("W2-E3 capability compatibility: a 500 with an unmapped code is the shared server text with its next step", async () => {
    stub([{ method: "GET", match: pathEnds(CAP_PATH), reply: W2_500 }]);
    render(
      createElement(CapabilityCompatibilityUI, {
        apiBaseUrl: API,
        organizationId: ORG,
        connectionId: CONN,
        projectId: PROJECT,
        modelName: ALIAS,
        locale: "en",
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Check compatibility" }));
    await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
    expect(screen.getByRole("alert").textContent).toBe(EN_SERVER(500));
    expect(screen.getByTestId("compat-error-recovery").textContent).toBe(EN_SERVER_NEXT);
    expectW2NoCodeNotBusy();
  });

  // ---------------------------------------------------------------------------------------- E4
  // Revert model_to_artifact_mapping_ui.tsx readErrorDetail -> the raw code is the alert text.
  test("E4 model-to-artifact mapping: a busy artifact load is the shared busy text, not 'No trainable artifacts'", async () => {
    stub([{ method: "GET", match: pathEnds(ARTIFACTS_PATH), reply: BUSY }]);
    render(
      createElement(ModelToArtifactMappingUI, {
        apiBaseUrl: API,
        organizationId: ORG,
        connectionId: CONN,
        modelName: ALIAS,
        locale: "en",
      }),
    );
    fireEvent.click(screen.getByTestId("load-artifacts-button"));
    await waitFor(() => expect(screen.getByTestId("artifacts-error")).toBeTruthy());
    expect(screen.getByTestId("artifacts-error").getAttribute("role")).toBe("alert");
    expect(screen.getByTestId("artifacts-error").textContent).toBe(EN_BUSY);
    expect(screen.getByTestId("artifacts-error-recovery").textContent).toBe(EN_BUSY_NEXT);
    expect(screen.queryByTestId("artifacts-reload-button")).toBeNull();
    expect(screen.queryByText("No trainable artifacts")).toBeNull();
    expectNoRawCode();
  });

  // Revert model_to_artifact_mapping_ui.tsx readErrorDetail to the busy-only branch -> the raw code.
  test("W2-E4 model-to-artifact mapping: a 500 artifact load with an unmapped code is the shared server text, not 'No trainable artifacts'", async () => {
    stub([{ method: "GET", match: pathEnds(ARTIFACTS_PATH), reply: W2_500 }]);
    render(
      createElement(ModelToArtifactMappingUI, {
        apiBaseUrl: API,
        organizationId: ORG,
        connectionId: CONN,
        modelName: ALIAS,
        locale: "en",
      }),
    );
    fireEvent.click(screen.getByTestId("load-artifacts-button"));
    await waitFor(() => expect(screen.getByTestId("artifacts-error")).toBeTruthy());
    expect(screen.getByTestId("artifacts-error").getAttribute("role")).toBe("alert");
    expect(screen.getByTestId("artifacts-error").textContent).toBe(EN_SERVER(500));
    expect(screen.getByTestId("artifacts-error-recovery").textContent).toBe(EN_SERVER_NEXT);
    expect(screen.queryByTestId("artifacts-reload-button")).toBeNull();
    expect(screen.queryByText("No trainable artifacts")).toBeNull();
    expectW2NoCodeNotBusy();
  });

  // ---------------------------------------------------------------------------------------- E5
  // Revert costprofile_schema_ui.tsx readErrorDetail -> the raw code is the form error text.
  test("E5 cost profile search: a busy search is the shared busy text, not the empty result state", async () => {
    stub([{ method: "GET", match: pathEnds(SEARCH_PATH), reply: BUSY }]);
    render(
      createElement(CostProfileSearchPanel, {
        apiBaseUrl: API,
        organizationId: ORG,
        projectId: PROJECT,
        locale: "en",
      }),
    );
    await waitFor(() => expect(screen.getByTestId("cost-profile-form-error")).toBeTruthy());
    expect(screen.getByTestId("cost-profile-form-error").getAttribute("role")).toBe("alert");
    expect(screen.getByTestId("cost-profile-form-error").textContent).toBe(EN_BUSY);
    expect(screen.getByTestId("cost-profile-form-error-recovery").textContent).toBe(EN_BUSY_NEXT);
    expect(screen.queryByTestId("cost-profile-reload-button")).toBeNull();
    expectNoRawCode();
  });

  // Revert costprofile_schema_ui.tsx readErrorDetail to the busy-only branch -> the raw code.
  test("W2-E5 cost profile search: a 500 search with an unmapped code is the shared server text, not the empty result state", async () => {
    stub([{ method: "GET", match: pathEnds(SEARCH_PATH), reply: W2_500 }]);
    render(
      createElement(CostProfileSearchPanel, {
        apiBaseUrl: API,
        organizationId: ORG,
        projectId: PROJECT,
        locale: "en",
      }),
    );
    await waitFor(() => expect(screen.getByTestId("cost-profile-form-error")).toBeTruthy());
    expect(screen.getByTestId("cost-profile-form-error").getAttribute("role")).toBe("alert");
    expect(screen.getByTestId("cost-profile-form-error").textContent).toBe(EN_SERVER(500));
    expect(screen.getByTestId("cost-profile-form-error-recovery").textContent).toBe(EN_SERVER_NEXT);
    expect(screen.queryByTestId("cost-profile-reload-button")).toBeNull();
    expectW2NoCodeNotBusy();
  });

  // ---------------------------------------------------------------------------------------- E6
  const SRC_ORG = "11111111-1111-1111-1111-111111111111";
  const SRC_PROJECT = "22222222-2222-2222-2222-222222222222";
  const CONNECTIONS_URL = datasetSourceConnectionsUrl(API, SRC_ORG, SRC_PROJECT);
  function renderSelector(locale: Locale) {
    render(
      createElement(DatasetSourceSelectorPurposeAuthorizationUi, {
        apiBaseUrl: API,
        organizationId: SRC_ORG,
        projectId: SRC_PROJECT,
        locale,
      }),
    );
  }
  // Revert the 5xx branch of the selector's readErrorDetail -> en shows "database_busy", ar its
  // translateServerDetailToArabic fallback: both red.
  test.each([
    ["en", EN_BUSY_FULL],
    ["ar", AR_BUSY_FULL],
  ] as const)(
    "E6 source selector: a busy list load is the shared busy text (%s), announced, not the empty state",
    async (locale, want) => {
      stub([{ method: "GET", match: eq(CONNECTIONS_URL), reply: BUSY }]);
      renderSelector(locale);
      const alert = await screen.findByRole("alert");
      expect(alert.textContent).toBe(want);
      expect(screen.queryByTestId("dataset-source-empty-state")).toBeNull();
      expectNoRawCode();
    },
  );

  // Revert the selector's readErrorDetail to the busy-only branch -> en the raw code, ar its
  // translateServerDetailToArabic fallback: both red.
  test.each([
    ["en", EN_SERVER_FULL],
    ["ar", AR_SERVER_FULL],
  ] as const)(
    "W2-E6 source selector: a 500 list load with an unmapped code is the shared server text (%s), announced, not the empty state",
    async (locale, want) => {
      stub([{ method: "GET", match: eq(CONNECTIONS_URL), reply: W2_500 }]);
      renderSelector(locale);
      const alert = await screen.findByRole("alert");
      expect(alert.textContent).toBe(want);
      expect(screen.queryByTestId("dataset-source-empty-state")).toBeNull();
      expectW2NoCodeNotBusy();
    },
  );

  // FTF-LOOP-2-T-W2: a 500 with another detail is the shared server text (en and ar); a non-5xx
  // keeps the certified wording (ftf_0500a: the detail as given, in English).
  test("E6b source selector: a 500 with another detail is the shared server text; a 4xx keeps the screen's own wording", async () => {
    for (const [locale, want] of [
      ["en", `${EN_SERVER(500)} ${EN_SERVER_NEXT}`],
      ["ar", `${AR_SERVER(500)} ${AR_SERVER_NEXT}`],
    ] as const) {
      stub([
        { method: "GET", match: eq(CONNECTIONS_URL), reply: ok({ detail: "internal error" }, 500) },
      ]);
      renderSelector(locale);
      const alert = await screen.findByRole("alert");
      expect(alert.textContent).toBe(want);
      expect(document.body.textContent).not.toContain("internal error");
      expect(document.body.textContent).not.toContain(EN_BUSY);
      expect(screen.queryByTestId("dataset-source-empty-state")).toBeNull();
      cleanup();
    }
    stub([
      { method: "GET", match: eq(CONNECTIONS_URL), reply: ok({ detail: "internal error" }, 422) },
    ]);
    renderSelector("en");
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toBe("internal error");
  });

  // ---------------------------------------------------------------------------------------- E7
  const DS = "33333333-3333-3333-3333-333333333333";
  const ISSUE_BASE = `${API}/api/v1/organizations/${ORG}/projects/${PROJECT}/datasets/${DS}`;
  function renderIssues() {
    render(
      createElement(DatasetIssueResolutionUI, {
        locale: "en",
        apiBaseUrl: API,
        organizationId: ORG,
        projectId: PROJECT,
        datasetId: DS,
      }),
    );
    fireEvent.click(screen.getByRole("button", { name: /Load quality report/ }));
  }
  // Revert dataset_issue_resolution_ui.tsx (status kept on ErrorView + renderError branch) ->
  // "The server gave an answer this screen does not recognise (database_busy)."
  test("E7 issue resolution: a busy report load is the shared busy text in the announced alert", async () => {
    stub([
      { method: "GET", match: starts(`${ISSUE_BASE}/quality-report`), reply: BUSY },
      { method: "GET", match: starts(`${ISSUE_BASE}/issues`), reply: BUSY },
      { method: "GET", match: starts(`${ISSUE_BASE}/issue-resolutions`), reply: BUSY },
    ]);
    renderIssues();
    await waitFor(() => expect(screen.getByTestId("issues-error")).toBeTruthy());
    const alert = screen.getByTestId("issues-error");
    expect(alert.getAttribute("role")).toBe("alert");
    expect(alert.textContent).toContain(EN_BUSY_FULL);
    expect(alert.textContent).not.toContain("does not recognise");
    expectNoRawCode();
  });

  // Revert dataset_issue_resolution_ui.tsx readErrorDetail to the busy-only status -> "The server
  // gave an answer this screen does not recognise (w2_unmapped_code)."
  test("W2-E7 issue resolution: a 500 report load with an unmapped code is the shared server text in the announced alert", async () => {
    stub([
      { method: "GET", match: starts(`${ISSUE_BASE}/quality-report`), reply: W2_500 },
      { method: "GET", match: starts(`${ISSUE_BASE}/issues`), reply: W2_500 },
      { method: "GET", match: starts(`${ISSUE_BASE}/issue-resolutions`), reply: W2_500 },
    ]);
    renderIssues();
    await waitFor(() => expect(screen.getByTestId("issues-error")).toBeTruthy());
    const alert = screen.getByTestId("issues-error");
    expect(alert.getAttribute("role")).toBe("alert");
    expect(alert.textContent).toContain(EN_SERVER_FULL);
    expect(alert.textContent).not.toContain("does not recognise");
    expect(screen.queryByTestId("report")).toBeNull();
    expectW2NoCodeNotBusy();
  });

  // FTF-LOOP-2-T-W2: the screen's own codes are mapped first, even on a 5xx: a 500 carrying a code
  // this screen knows (quality_report_not_found) keeps its own sentence, never the shared text.
  // Moving the 5xx shortcut ahead of the known-code lookup turns this red.
  test("W2-E7c issue resolution: a 5xx carrying a code the screen maps keeps the screen's own sentence", async () => {
    stub([
      {
        method: "GET",
        match: starts(`${ISSUE_BASE}/quality-report`),
        reply: ok({ detail: "quality_report_not_found" }, 500),
      },
    ]);
    renderIssues();
    await waitFor(() => expect(screen.getByTestId("issues-error")).toBeTruthy());
    const text = screen.getByTestId("issues-error").textContent ?? "";
    expect(text).toContain("No quality report has been recorded for this dataset yet.");
    expect(text).not.toContain(EN_SERVER(500));
  });

  // FTF-LOOP-2-T-W2: a 500 with another code is the shared server text (no code); a non-5xx keeps
  // the certified "does not recognise (code)" wording (ftf_0516_f1 AR-4).
  test("E7b issue resolution: a 500 with another code is the shared server text; a 4xx keeps the screen's own wording", async () => {
    stub([
      {
        method: "GET",
        match: starts(`${ISSUE_BASE}/quality-report`),
        reply: ok({ detail: "down" }, 500),
      },
    ]);
    renderIssues();
    await waitFor(() => expect(screen.getByTestId("issues-error")).toBeTruthy());
    const text = screen.getByTestId("issues-error").textContent ?? "";
    expect(screen.getByTestId("issues-error").getAttribute("role")).toBe("alert");
    expect(text).toBe(`${EN_SERVER(500)} ${EN_SERVER_NEXT}`);
    expect(text).not.toContain("(down)");
    expect(text).not.toContain(EN_BUSY);
    cleanup();
    stub([
      {
        method: "GET",
        match: starts(`${ISSUE_BASE}/quality-report`),
        reply: ok({ detail: "down" }, 409),
      },
    ]);
    renderIssues();
    await waitFor(() => expect(screen.getByTestId("issues-error")).toBeTruthy());
    expect(screen.getByTestId("issues-error").textContent).toContain("(down)");
  });

  // ---------------------------------------------------------------------------------------- E8
  const at = (p: string) => `${API_0520}${p}`;
  function table(t: RouteTable): Route[] {
    return Object.entries(t).map(([path, [status, body]]) => ({
      method: "GET",
      match: eq(at(path)),
      reply:
        status === 503 && (body as { detail?: string })?.detail === "database_busy"
          ? BUSY
          : ok(body, status),
    }));
  }
  function mountReview(locale: Locale = "en") {
    render(
      createElement(DatasetReview, {
        apiBaseUrl: API_0520,
        organizationId: ORG_0520,
        projectId: PROJECT_0520,
        datasetId: DATASET_0520,
        locale,
      }),
    );
  }
  const QUEUES: RouteTable = {
    [URLS.queues]: [200, { items: [queue(QUEUE, DATASET_0520)], next_after: null }],
  };
  // Revert dataset_review_ui.tsx blockedOrError -> "... unexpected answer (database_busy)" with the
  // code on the reference line.
  test("E8 review: a busy record load is an announced error with the busy text, never 'No records'", async () => {
    stub(table({ ...QUEUES, [ITEMS(QUEUE)]: [503, { detail: "database_busy" }] }));
    mountReview();
    await waitFor(() => expect(screen.getByTestId("items-refused")).toBeTruthy());
    const box = screen.getByTestId("items-refused");
    expect(box.getAttribute("data-kind")).toBe("error");
    expect(within(box).getByRole("alert").textContent).toContain(EN_BUSY);
    expect(box.textContent).toContain(EN_BUSY_NEXT);
    expect(screen.queryByTestId("items-none")).toBeNull();
    expectNoRawCode();
  });

  // Revert dataset_review_ui.tsx blockedOrError to the busy-only branch -> "... unexpected answer"
  // with the code on the reference line.
  test("W2-E8 review: a 500 record load with an unmapped code is an announced error with the shared server text, never 'No records'", async () => {
    stub(table({ ...QUEUES, [ITEMS(QUEUE)]: [500, { detail: W2_CODE }] }));
    mountReview();
    await waitFor(() => expect(screen.getByTestId("items-refused")).toBeTruthy());
    const box = screen.getByTestId("items-refused");
    expect(box.getAttribute("data-kind")).toBe("error");
    expect(within(box).getByRole("alert").textContent).toContain(EN_SERVER(500));
    expect(box.textContent).toContain(EN_SERVER_NEXT);
    expect(screen.queryByTestId("items-none")).toBeNull();
    expectW2NoCodeNotBusy();
  });

  // Revert the respond-alert branch in dataset_review_ui.tsx -> "... (database_busy)" in the alert.
  test("E8b review: a busy decision is announced with the busy text and its next step, no code", async () => {
    stub([
      ...table({
        ...QUEUES,
        [ITEMS(QUEUE)]: [200, { items: [item(ITEM_A, 0)], next_after_position: null }],
      }),
      { method: "POST", match: eq(at(RESPONSES(QUEUE))), reply: BUSY },
    ]);
    mountReview();
    await waitFor(() => expect(screen.getByTestId(`item-accept-${ITEM_A}`)).toBeTruthy());
    fireEvent.click(screen.getByTestId(`item-accept-${ITEM_A}`));
    fireEvent.click(screen.getByTestId(`item-submit-${ITEM_A}`));
    await waitFor(() => expect(screen.getByTestId(`item-alert-${ITEM_A}`)).toBeTruthy());
    const box = screen.getByTestId(`item-alert-${ITEM_A}`);
    expect(box.textContent).toContain(EN_BUSY);
    expect(box.textContent).toContain(EN_BUSY_NEXT);
    expect(within(box).getAllByRole("alert").length).toBeGreaterThan(0);
    expectNoRawCode();
  });

  // Revert the respond-alert branch in dataset_review_ui.tsx to busy-only -> "... unexpected
  // answer" and the code reference, red.
  test("W2-E8b review: a 500 decision with an unmapped code is announced with the shared server text and its next step, no code", async () => {
    stub([
      ...table({
        ...QUEUES,
        [ITEMS(QUEUE)]: [200, { items: [item(ITEM_A, 0)], next_after_position: null }],
      }),
      { method: "POST", match: eq(at(RESPONSES(QUEUE))), reply: W2_500 },
    ]);
    mountReview();
    await waitFor(() => expect(screen.getByTestId(`item-accept-${ITEM_A}`)).toBeTruthy());
    fireEvent.click(screen.getByTestId(`item-accept-${ITEM_A}`));
    fireEvent.click(screen.getByTestId(`item-submit-${ITEM_A}`));
    await waitFor(() => expect(screen.getByTestId(`item-alert-${ITEM_A}`)).toBeTruthy());
    const box = screen.getByTestId(`item-alert-${ITEM_A}`);
    expect(box.textContent).toContain(EN_SERVER(500));
    expect(box.textContent).toContain(EN_SERVER_NEXT);
    expect(within(box).getAllByRole("alert").length).toBeGreaterThan(0);
    expect(screen.queryByTestId(`item-ref-${ITEM_A}`)).toBeNull();
    expectW2NoCodeNotBusy();
  });

  // ---------------------------------------------------------------------------------------- E9
  // Revert dataset_report_ui.tsx replyError -> "... not recognised ... (database_busy)".
  test("E9 report: a busy quality read is an announced alert with the busy text", async () => {
    stub(table({ ...fullRoutes(), [URLS.quality]: [503, { detail: "database_busy" }] }));
    render(
      createElement(DatasetReport, {
        apiBaseUrl: API_0520,
        organizationId: ORG_0520,
        projectId: PROJECT_0520,
        datasetId: DATASET_0520,
        locale: "en",
      }),
    );
    await waitFor(() => expect(screen.getByTestId("quality-error")).toBeTruthy());
    const alert = screen.getByTestId("quality-error");
    expect(alert.getAttribute("role")).toBe("alert");
    expect(alert.textContent).toContain(EN_BUSY);
    expect(document.body.textContent).toContain(EN_BUSY_NEXT);
    expectNoRawCode();
  });

  // Revert dataset_report_ui.tsx replyError to the busy-only branch -> "... not recognised" with
  // the code as a reference.
  test("W2-E9 report: a 500 quality read with an unmapped code is an announced alert with the shared server text", async () => {
    stub(table({ ...fullRoutes(), [URLS.quality]: [500, { detail: W2_CODE }] }));
    render(
      createElement(DatasetReport, {
        apiBaseUrl: API_0520,
        organizationId: ORG_0520,
        projectId: PROJECT_0520,
        datasetId: DATASET_0520,
        locale: "en",
      }),
    );
    await waitFor(() => expect(screen.getByTestId("quality-error")).toBeTruthy());
    const alert = screen.getByTestId("quality-error");
    expect(alert.getAttribute("role")).toBe("alert");
    expect(alert.textContent).toContain(EN_SERVER(500));
    expect(screen.getByTestId("quality-error-recovery").textContent).toBe(EN_SERVER_NEXT);
    expect(screen.queryByTestId("quality-error-ref")).toBeNull();
    expectW2NoCodeNotBusy();
  });

  // --------------------------------------------------------------------------------------- E10
  // Revert model_version_panel_ui.tsx replyError -> "... not recognised (database_busy)".
  test("E10 model version panel: a busy roles read is announced with the busy text, never 'No roles yet'", async () => {
    const ITEM = `${API}/api/v1/organizations/${ORG}/projects/${PROJECT}/model-versions/${VERSION}`;
    stub([
      { method: "GET", match: eq(ITEM), reply: ok(weightsItem()) },
      { method: "GET", match: eq(`${ITEM}/roles`), reply: BUSY },
      { method: "GET", match: eq(`${ITEM}/actions`), reply: ok(decisions()) },
    ]);
    mountPanel();
    await waitFor(() => expect(screen.getByTestId("roles-error")).toBeTruthy());
    expect(screen.getByTestId("roles-error").getAttribute("role")).toBe("alert");
    expect(screen.getByTestId("roles-error").textContent).toContain(EN_BUSY);
    expect(screen.getByTestId("roles-error-recovery").textContent).toBe(EN_BUSY_NEXT);
    expect(screen.queryByText("No roles yet")).toBeNull();
    expectNoRawCode();
  });

  // Revert model_version_panel_ui.tsx replyError to the busy-only branch -> "... not recognised"
  // with the raw code.
  test("W2-E10 model version panel: a 500 roles read with an unmapped code is announced with the shared server text, never 'No roles yet'", async () => {
    stub([
      { method: "GET", match: eq(MV_ITEM), reply: ok(weightsItem()) },
      { method: "GET", match: eq(MV_ROLES), reply: W2_500 },
      { method: "GET", match: eq(MV_ACTIONS), reply: ok(decisions()) },
    ]);
    mountPanel();
    await waitFor(() => expect(screen.getByTestId("roles-error")).toBeTruthy());
    expect(screen.getByTestId("roles-error").getAttribute("role")).toBe("alert");
    expect(screen.getByTestId("roles-error").textContent).toContain(EN_SERVER(500));
    expect(screen.getByTestId("roles-error-recovery").textContent).toBe(EN_SERVER_NEXT);
    expect(screen.queryByText("No roles yet")).toBeNull();
    expectW2NoCodeNotBusy();
  });

  // --------------------------------------------------------------------------------------- E11
  const W_API = "http://api.h011.test:8011";
  const W_ORG = "aaaaaaaa-0000-4000-8000-0000000000a1";
  const W_PRJ = "bbbbbbbb-0000-4000-8000-0000000000b2";
  const W_DS = "dddddddd-0000-4000-8000-0000000000d4";
  // Revert the 5xx branch of the wizard's replyError -> "request failed (503) (code: database_busy)".
  test("E11 mapping wizard: replyError of a busy reply is the shared busy error; the version list shows it, not 'no mapping yet'", async () => {
    const r = wizardReplyError(
      { status: 503, ok: false, body: { detail: "database_busy" }, unreadable: false },
      "en",
      false,
    );
    expect(r.error).toEqual({ message: EN_BUSY, kind: "retry", recoveryText: EN_BUSY_NEXT });
    expect(r.code).toBe("database_busy");
    // FTF-LOOP-2-T-W2: a 500 with no code is the generic shared server text, not the busy text.
    expect(
      wizardReplyError({ status: 500, ok: false, body: {}, unreadable: false }, "ar", true).error
        .message,
    ).not.toBe(AR_BUSY);
    expect(
      wizardReplyError({ status: 500, ok: false, body: {}, unreadable: false }, "ar", true).error,
    ).toEqual({ message: AR_SERVER(500), kind: "retry", recoveryText: AR_SERVER_NEXT });

    stub([{ method: "GET", match: (u) => new URL(u).pathname.endsWith("/mappings"), reply: BUSY }]);
    render(
      createElement(DatasetMappingWizard, {
        apiBaseUrl: W_API,
        organizationId: W_ORG,
        projectId: W_PRJ,
        datasetId: W_DS,
        locale: "en",
      }),
    );
    await waitFor(() => expect(screen.getByTestId("mapping-versions-alert")).toBeTruthy());
    expect(screen.getByTestId("mapping-versions-alert").getAttribute("role")).toBe("alert");
    expect(screen.getByTestId("mapping-versions-alert").textContent).toBe(EN_BUSY);
    expect(screen.getByTestId("mapping-versions-alert-recovery").textContent).toBe(EN_BUSY_NEXT);
    expect(screen.queryByTestId("mapping-versions-empty")).toBeNull();
    expectNoRawCode();
  });

  // Revert the wizard's replyError to the busy-only branch -> "request failed (500) (code: ...)".
  test("W2-E11 mapping wizard: replyError of a 500 with an unmapped code is the shared server error; the version list shows it, not 'no mapping yet'", async () => {
    const r = wizardReplyError(
      { status: 500, ok: false, body: { detail: W2_CODE }, unreadable: false },
      "en",
      false,
    );
    expect(r.error).toEqual({
      message: EN_SERVER(500),
      kind: "retry",
      recoveryText: EN_SERVER_NEXT,
    });
    expect(r.code).toBe(W2_CODE);

    stub([
      { method: "GET", match: (u) => new URL(u).pathname.endsWith("/mappings"), reply: W2_500 },
    ]);
    render(
      createElement(DatasetMappingWizard, {
        apiBaseUrl: W_API,
        organizationId: W_ORG,
        projectId: W_PRJ,
        datasetId: W_DS,
        locale: "en",
      }),
    );
    await waitFor(() => expect(screen.getByTestId("mapping-versions-alert")).toBeTruthy());
    expect(screen.getByTestId("mapping-versions-alert").getAttribute("role")).toBe("alert");
    expect(screen.getByTestId("mapping-versions-alert").textContent).toBe(EN_SERVER(500));
    expect(screen.getByTestId("mapping-versions-alert-recovery").textContent).toBe(EN_SERVER_NEXT);
    expect(screen.queryByTestId("mapping-versions-empty")).toBeNull();
    expectW2NoCodeNotBusy();
  });

  // --------------------------------------------------------------------------------------- E12
  // Revert suite_validation_locking.tsx readFailure -> errGeneric with "check your connection".
  test("E12 suite locking: a busy suite read is the shared busy text in the focusable alert", async () => {
    const SUITE_URL = `${API}/api/v1/organizations/${ORG}/projects/${PROJECT}/evaluation-suites/${SUITE}`;
    stub([{ method: "GET", match: starts(SUITE_URL), reply: BUSY }]);
    render(
      createElement(SuiteValidationLocking, {
        apiBaseUrl: API,
        organizationId: ORG,
        projectId: PROJECT,
        suiteId: SUITE,
        locale: "en",
      }),
    );
    fireEvent.click(screen.getByTestId("suite-lock-load-button"));
    await waitFor(() => expect(screen.getByTestId("suite-lock-error")).toBeTruthy());
    expect(screen.getByTestId("suite-lock-error").getAttribute("role")).toBe("alert");
    expect(screen.getByTestId("suite-lock-error").textContent).toBe(EN_BUSY);
    expect(screen.getByTestId("suite-lock-error-recovery").textContent).toBe(EN_BUSY_NEXT);
    expect(screen.queryByTestId("suite-lock-summary")).toBeNull();
    expectNoRawCode();
  });

  // Revert suite_validation_locking.tsx readFailure to the busy-only branch -> errGeneric with
  // "check your connection".
  test("W2-E12 suite locking: a 500 suite read with an unmapped code is the shared server text in the focusable alert", async () => {
    const SUITE_URL = `${API}/api/v1/organizations/${ORG}/projects/${PROJECT}/evaluation-suites/${SUITE}`;
    stub([{ method: "GET", match: starts(SUITE_URL), reply: W2_500 }]);
    render(
      createElement(SuiteValidationLocking, {
        apiBaseUrl: API,
        organizationId: ORG,
        projectId: PROJECT,
        suiteId: SUITE,
        locale: "en",
      }),
    );
    fireEvent.click(screen.getByTestId("suite-lock-load-button"));
    await waitFor(() => expect(screen.getByTestId("suite-lock-error")).toBeTruthy());
    expect(screen.getByTestId("suite-lock-error").getAttribute("role")).toBe("alert");
    expect(screen.getByTestId("suite-lock-error").textContent).toBe(EN_SERVER(500));
    expect(screen.getByTestId("suite-lock-error-recovery").textContent).toBe(EN_SERVER_NEXT);
    expect(screen.queryByTestId("suite-lock-summary")).toBeNull();
    expectW2NoCodeNotBusy();
  });

  // --------------------------------------------------------------------------------------- E13
  async function busyExportList() {
    stub(table({ ...exportBase(), [EXPORTS_URL]: [503, { detail: "database_busy" }] }));
    mountReview();
    await waitFor(() => expect(screen.getByTestId("exports-error")).toBeTruthy());
    return screen.getByTestId("exports-error");
  }
  // Revert dataset_review_export_ui.tsx reasonOf -> "... unexpected answer" with the code on a
  // reference line: no busy text, red.
  test("E13 review export: a busy export list is an announced error with the busy text, never 'No exports'", async () => {
    const box = await busyExportList();
    expect(within(box).getByRole("alert").textContent).toContain(EN_BUSY);
    expect(box.textContent).not.toContain("unexpected");
    expect(screen.queryByTestId("exports-none")).toBeNull();
  });

  // Revert the list's server branch (dataset_review_export_ui.tsx listView `r?.server`): the alert
  // appends " (database_busy)" again, red.
  test("E13b review export list: the raw code is not shown", async () => {
    await busyExportList();
    expectNoRawCode();
  });
  // Same revert: the list's AlertMessage falls back to the generic retry recovery ("Check your
  // connection ...") instead of the busy next step, red.
  test("E13c review export list: the recovery line is the busy next step", async () => {
    const box = await busyExportList();
    expect(box.textContent).toContain(EN_BUSY_NEXT);
  });

  // Revert dataset_review_export_ui.tsx reasonOf to the busy-only branch -> "... unexpected
  // answer" with the code on a reference line and "check your connection": red.
  test("W2-E13 review export: a 500 export list with an unmapped code is an announced error with the shared server text, never 'No exports'", async () => {
    stub(table({ ...exportBase(), [EXPORTS_URL]: [500, { detail: W2_CODE }] }));
    mountReview();
    await waitFor(() => expect(screen.getByTestId("exports-error")).toBeTruthy());
    const box = screen.getByTestId("exports-error");
    expect(within(box).getByRole("alert").textContent).toContain(EN_SERVER(500));
    expect(box.textContent).toContain(EN_SERVER_NEXT);
    expect(box.textContent).not.toContain("unexpected");
    expect(box.textContent).not.toContain("Check your connection");
    expect(screen.queryByTestId("exports-error-ref")).toBeNull();
    expect(screen.queryByTestId("exports-none")).toBeNull();
    expectW2NoCodeNotBusy();
  });

  // Revert the refused render's server branch (dataset_review_export_ui.tsx) -> the alert appends
  // "(w2_unmapped_code)" and adds "Check your connection ...": red.
  test("W2-E14 review export: a 500 create refusal with an unmapped code is the shared server text with one next step, no code, never a started export", async () => {
    stub([
      ...Object.entries(exportBase()).map(([path, [status, body]]) => ({
        method: "GET",
        match: eq(`${API_0520}${path}`),
        reply: ok(body, status),
      })),
      { method: "POST", match: eq(`${API_0520}${CREATE}`), reply: W2_500 },
    ]);
    mountReview();
    await waitFor(() => expect(screen.getByTestId("export-form")).toBeTruthy());
    fireEvent.change(screen.getByTestId("export-purpose"), { target: { value: "training" } });
    fireEvent.change(screen.getByTestId("export-name"), { target: { value: "support-reviewed" } });
    fireEvent.click(screen.getByTestId("export-open"));
    await waitFor(() => expect(screen.getByTestId("export-confirm")).toBeTruthy());
    fireEvent.click(screen.getByTestId("export-confirm"));
    await waitFor(() => expect(screen.getByTestId("export-refused")).toBeTruthy());
    const box = screen.getByTestId("export-refused");
    expect(within(box).getByRole("alert").textContent).toBe(
      `The export was not started. ${EN_SERVER(500)}`,
    );
    expect(box.textContent?.split(EN_SERVER_NEXT).length).toBe(2);
    expect(box.textContent).not.toContain("Check your connection");
    expect(screen.queryByTestId("export-refused-next")).toBeNull();
    expect(screen.queryByTestId("export-done")).toBeNull();
    expect(screen.queryByTestId("export-resumable")).toBeNull();
    expectW2NoCodeNotBusy();
  });
});

// =============================================================================================
// Model version panel fixtures (as in ftf_h010_p6.spec.ts)
// =============================================================================================
const VERSION = "55555555-5555-5555-5555-555555555555";
const MV_ITEM = `${API}/api/v1/organizations/${ORG}/projects/${PROJECT}/model-versions/${VERSION}`;
const MV_ROLES = `${MV_ITEM}/roles`;
const MV_ACTIONS = `${MV_ITEM}/actions`;

function weightsItem() {
  return {
    id: VERSION,
    organization_id: ORG,
    project_id: PROJECT,
    version_number: 7,
    import_kind: "full_weight",
    trainable_artifact_id: null,
    weights_digest: `sha256:${"a".repeat(64)}`,
    endpoint_reference: null,
    base_model_revision: null,
    origin: "imported_weights",
    lineage_completeness: "partial",
    adapter_only: false,
    parent_model_version_id: null,
    external_provider_model_ref: null,
    observed_deployment_fingerprint: null,
    created_by: "seed",
    created_at: "2026-11-01T00:00:00+00:00",
  };
}
function mvRole(r: string, extra: Record<string, unknown> = {}) {
  return {
    id: `role-${r}`,
    organization_id: ORG,
    project_id: PROJECT,
    model_version_id: VERSION,
    role: r,
    assigned_by: "user-admin",
    assigned_at: "2026-11-02T00:00:00+00:00",
    idempotency_key: "k",
    revoked_at: null,
    revoked_by: null,
    revoke_reason_code: null,
    ...extra,
  };
}
function decisions() {
  const actions: Record<string, unknown> = {};
  for (const a of MODEL_ACTIONS)
    actions[a] = { allowed: false, code: "prerequisite_not_available", plan: null };
  return {
    model_version_id: VERSION,
    origin: "imported_weights",
    validated: true,
    roles: [],
    actions,
  };
}
function mountPanel() {
  render(
    createElement(ModelVersionPanel, {
      apiBaseUrl: API,
      organizationId: ORG,
      projectId: PROJECT,
      modelVersionId: VERSION,
      locale: "en",
    }),
  );
}

// Review export fixtures (as in ftf_0520_p3.spec.ts)
const EXPORTS_URL = `${URLS.exports(QUEUE)}`;
const CREATE = `/api/v1/organizations/${ORG_0520}/projects/${PROJECT_0520}/reviews/${QUEUE}/exports`;
function exportBase(): RouteTable {
  return {
    [URLS.queues]: [200, { items: [queue(QUEUE, DATASET_0520)], next_after: null }],
    [ITEMS(QUEUE)]: [200, { items: [item(ITEM_A, 0)], next_after_position: null }],
    [MY_ROLE]: [200, { role: "workspace_admin" }],
    [EXPORTS_URL]: [200, { items: [], next_after: null }],
  };
}

// =============================================================================================
// (B) behaviour fixes
// =============================================================================================
describe("(B) a busy database keeps the work going", () => {
  // Revert the database_busy branch of the ingestion run loop -> the panel shows
  // INGESTION_CODES.database_busy (or the raw code) and stops driving: no second step, never
  // Completed, and not the busyRetrying text.
  test("B1 ingestion panel: a busy step says it will try again, and does: a second step completes the import", async () => {
    const IORG = "11111111-1111-1111-1111-111111111111";
    const IPROJ = "22222222-2222-2222-2222-222222222222";
    const ICONN = "33333333-3333-3333-3333-333333333333";
    const ING = "44444444-4444-4444-4444-444444444444";
    const IAPI = "https://api.example";
    const BASE = ingestionsUrl(IAPI, IORG, IPROJ, ICONN);
    const view = (over: Record<string, unknown> = {}) => ({
      id: ING,
      dataset_source_connection_id: ICONN,
      source_type: "s3",
      purpose: "training",
      dataset_name: "tickets",
      status: "capturing",
      failure_code: null,
      last_error: null,
      snapshot_object_count: 3,
      snapshot_source_bytes: 1200,
      parts_stored: 0,
      extract_bytes_written: 0,
      stalled_steps: 0,
      not_before: null,
      cancel_requested: false,
      duplicates_dropped: 0,
      dataset_id: null,
      dataset_version: null,
      created_at: "2026-12-09T10:00:00+00:00",
      completed_at: null,
      ...over,
    });
    stub([
      { method: "GET", match: eq(`${BASE}?limit=50`), reply: ok({ items: [] }) },
      { method: "POST", match: eq(BASE), reply: ok(view(), 201) },
      { method: "GET", match: eq(`${BASE}/${ING}`), reply: ok(view({ parts_stored: 1 })) },
      {
        method: "POST",
        match: eq(`${BASE}/${ING}/run`),
        reply: (n) =>
          n === 0 ? BUSY : ok(view({ status: "completed", dataset_id: "d", dataset_version: 1 })),
      },
    ]);
    render(
      createElement(DatasetSourceIngestionPanel, {
        apiBaseUrl: IAPI,
        organizationId: IORG,
        projectId: IPROJ,
        connectionId: ICONN,
        allowedPurposes: ["training"],
        locale: "en",
        stepGapMs: 300,
        pollMs: 20,
      }),
    );
    await waitFor(() => expect(screen.getByTestId("ingestion-list-empty")).toBeTruthy());
    fireEvent.change(screen.getByTestId("ingestion-dataset-name"), {
      target: { value: "tickets" },
    });
    fireEvent.click(screen.getByTestId("ingestion-start"));
    await waitFor(() =>
      expect(screen.getByTestId("ingestion-message").textContent).toBe(
        "The service is busy right now; this page will try the step again in a few seconds.",
      ),
    );
    expect(screen.getByTestId("ingestion-message").getAttribute("role")).toBe("alert");
    expectNoRawCode();
    await waitFor(
      () => expect(screen.getByTestId("ingestion-state").textContent).toBe("Completed"),
      { timeout: 3000 },
    );
    expect(calls.filter((c) => c.url.endsWith("/run"))).toHaveLength(2);
    // Drop the busy branch's re-read -> no GET of the ingestion between the two steps, red.
    const runs = calls
      .map((c, i) => ({ c, i }))
      .filter(({ c }) => c.url.endsWith("/run"))
      .map(({ i }) => i);
    expect(
      calls
        .slice(runs[0]! + 1, runs[1])
        .some((c) => c.method === "GET" && c.url.endsWith(`/${ING}`)),
    ).toBe(true);
    expect(screen.queryByTestId("ingestion-message")).toBeNull();
  });

  // Change the Arabic busyRetrying copy -> red (B1 pins the English only).
  test("B1b ingestion panel: the busy-retrying message in Arabic", () => {
    expect(t6("busyRetrying", "ar")).toBe(
      "الخدمة مشغولة الآن؛ ستعيد هذه الصفحة محاولة الخطوة خلال بضع ثوانٍ.",
    );
  });

  // Remove INGESTION_CODES.database_busy -> codeText returns the raw "database_busy" (shown on the
  // blocked state and on a busy start / cancel / list read), red. Its next step is neutral: the
  // same code answers a start, a cancel and a list read (pre-review r1 finding 3).
  test("B4 ingestion panel: database_busy is worded, in both languages, with a neutral next step", () => {
    expect(codeText("database_busy", "en")).toBe(
      "The service is busy right now and could not finish this. Wait a few seconds, then try again.",
    );
    expect(codeText("database_busy", "ar")).toBe(
      "الخدمة مشغولة الآن ولم تتمكن من إكمال هذا. انتظر بضع ثوانٍ ثم حاول مرة أخرى.",
    );
  });

  // Revert the stateWaitingBusy branch -> a busy step's wait says "the source asked to slow down"
  // (a false cause), red; remove the code's wording -> the blocked state shows the raw code, red.
  test("B5 ingestion panel: a step blocked by a busy database waits for its own reason, then names it", () => {
    const now = new Date("2026-12-17T12:00:00Z");
    const blocked = {
      id: "i",
      dataset_source_connection_id: "c",
      source_type: "s3",
      purpose: "training",
      dataset_name: "tickets",
      status: "blocked",
      failure_code: null,
      last_error: "database_busy",
      snapshot_object_count: null,
      snapshot_source_bytes: null,
      parts_stored: 0,
      extract_bytes_written: 0,
      stalled_steps: 0,
      not_before: "2026-12-17T12:00:05Z",
      cancel_requested: false,
      duplicates_dropped: 0,
      dataset_id: null,
      dataset_version: null,
      created_at: "2026-12-17T11:00:00+00:00",
      completed_at: null,
    };
    for (const locale of ["en", "ar"] as const) {
      const waiting = stateText(blocked, false, locale, now);
      expect(waiting).toContain(locale === "ar" ? "كانت الخدمة مشغولة" : "the service was busy");
      expect(waiting).not.toContain(locale === "ar" ? "طلب المصدر الإبطاء" : "the source asked");
      const after = stateText(
        { ...blocked, not_before: "2026-12-17T11:59:00Z" },
        false,
        locale,
        now,
      );
      expect(after).toContain(codeText("database_busy", locale));
      expect(after).not.toContain("database_busy");
    }
    // Another code's wait is still the source's back-off (unchanged).
    expect(
      stateText({ ...blocked, last_error: "source_rate_limited" }, false, "en", now),
    ).toContain("the source asked to slow down");
  });

  // Revert the 503 database_busy branch of ExportSection.run -> the reply falls to the refused
  // outcome, the attempt and its key are dropped: no export-resumable, no Resume, red.
  test("B2 review export: a busy create is resumable with the busy text; Resume re-sends the SAME Idempotency-Key", async () => {
    const created = { ...exportRow(EXPORT_DONE, "completed"), replayed: false };
    stub([
      ...Object.entries(exportBase()).map(([path, [status, body]]) => ({
        method: "GET",
        match: eq(`${API_0520}${path}`),
        reply: ok(body, status),
      })),
      {
        method: "POST",
        match: eq(`${API_0520}${CREATE}`),
        reply: (n: number) => (n === 0 ? BUSY : ok(created, 200)),
      },
    ]);
    render(
      createElement(DatasetReview, {
        apiBaseUrl: API_0520,
        organizationId: ORG_0520,
        projectId: PROJECT_0520,
        datasetId: DATASET_0520,
        locale: "en",
      }),
    );
    await waitFor(() => expect(screen.getByTestId("export-form")).toBeTruthy());
    fireEvent.change(screen.getByTestId("export-purpose"), { target: { value: "training" } });
    fireEvent.change(screen.getByTestId("export-name"), { target: { value: "support-reviewed" } });
    fireEvent.click(screen.getByTestId("export-open"));
    await waitFor(() => expect(screen.getByTestId("export-confirm")).toBeTruthy());
    fireEvent.click(screen.getByTestId("export-confirm"));
    await waitFor(() => expect(screen.getByTestId("export-resumable")).toBeTruthy());
    const box = screen.getByTestId("export-resumable");
    expect(box.getAttribute("data-lost")).toBe("false");
    expect(within(box).getByRole("alert").textContent).toBe(EN_BUSY_FULL);
    expectNoRawCode();
    fireEvent.click(screen.getByTestId("export-resume"));
    await waitFor(() => expect(screen.getByTestId("export-done")).toBeTruthy());
    const posts = calls.filter((c) => c.method === "POST" && c.url === `${API_0520}${CREATE}`);
    expect(posts).toHaveLength(2);
    const [first, second] = posts.map((c) => c.headers.get("Idempotency-Key"));
    expect(first).toMatch(/^ftf0520-[0-9a-f]{32}$/);
    expect(second).toBe(first);
    expect(posts[1]!.body).toEqual(posts[0]!.body);
  });

  async function openDialog(kind: "assign" | "revoke") {
    if (kind === "assign") {
      await waitFor(() => screen.getByTestId("assign-open"));
      fireEvent.change(screen.getByLabelText("Role to assign"), { target: { value: "candidate" } });
      fireEvent.click(screen.getByTestId("assign-open"));
    } else {
      await waitFor(() => screen.getByTestId("revoke-candidate"));
      fireEvent.click(screen.getByTestId("revoke-candidate"));
    }
    await waitFor(() => screen.getByTestId("role-dialog"));
    fireEvent.click(screen.getByTestId("dialog-confirm"));
  }

  // Revert the isServerFailure branch of the role write -> retry: false and the attempt (key)
  // cleared: no role-retry control, red.
  test("B3 model version panel: a busy assign offers retry, and the retried assign carries the SAME key", async () => {
    stub([
      { method: "GET", match: eq(MV_ITEM), reply: ok(weightsItem()) },
      { method: "GET", match: eq(MV_ROLES), reply: ok([]) },
      { method: "GET", match: eq(MV_ACTIONS), reply: ok(decisions()) },
      {
        method: "POST",
        match: eq(MV_ROLES),
        reply: (n, init) => {
          if (n === 0) return BUSY;
          const sent = JSON.parse(String(init.body)) as { role: string; idempotency_key: string };
          return ok(mvRole(sent.role, { idempotency_key: sent.idempotency_key }), 200);
        },
      },
    ]);
    mountPanel();
    await openDialog("assign");
    await waitFor(() => screen.getByTestId("role-retry"));
    expect(screen.getByTestId("role-error").getAttribute("role")).toBe("alert");
    expect(screen.getByTestId("role-error").textContent).toBe(
      `The role was not assigned. ${EN_BUSY}`,
    );
    expect(screen.getByTestId("role-error-recovery").textContent).toBe(EN_BUSY_NEXT);
    expectNoRawCode();
    fireEvent.click(screen.getByTestId("role-retry"));
    await waitFor(() => screen.getByTestId("role-notice"));
    expect(screen.getByTestId("role-notice").textContent).toBe("Role assigned: Candidate");
    const keys = calls
      .filter((c) => c.method === "POST" && c.url === MV_ROLES)
      .map((c) => (c.body as { idempotency_key: string }).idempotency_key);
    expect(keys).toHaveLength(2);
    expect(keys[1]).toBe(keys[0]);
  });

  // Same revert -> a busy revoke has no role-retry control, red.
  test("B3b model version panel: a busy revoke offers retry; the retried revoke goes through", async () => {
    let revoked = false;
    stub([
      { method: "GET", match: eq(MV_ITEM), reply: ok(weightsItem()) },
      {
        method: "GET",
        match: eq(MV_ROLES),
        reply: () =>
          ok([mvRole("candidate", revoked ? { revoked_at: "2026-11-05T00:00:00+00:00" } : {})]),
      },
      { method: "GET", match: eq(MV_ACTIONS), reply: ok(decisions()) },
      {
        method: "POST",
        match: eq(`${MV_ROLES}/candidate/revoke`),
        reply: (n) => {
          if (n === 0) return BUSY;
          revoked = true;
          return ok(mvRole("candidate", { revoked_at: "2026-11-05T00:00:00+00:00" }), 200);
        },
      },
    ]);
    mountPanel();
    await openDialog("revoke");
    await waitFor(() => screen.getByTestId("role-retry"));
    expect(screen.getByTestId("role-error").textContent).toContain(EN_BUSY);
    expectNoRawCode();
    fireEvent.click(screen.getByTestId("role-retry"));
    await waitFor(() => screen.getByTestId("role-notice"));
    expect(screen.getByTestId("role-notice").textContent).toBe("Role revoked: Candidate");
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(2);
  });
});

// =============================================================================================
// (W2) the follow-up screens: a 5xx with no readable code, the ingestion panel, the shared
// target-application texts and the upload screen
// =============================================================================================
const EN_UNAVAILABLE = "The service cannot reach its database right now.";
const AR_UNAVAILABLE = "لا تستطيع الخدمة الوصول إلى قاعدة بياناتها الآن.";
const HTML_502: Rep = { status: 502, raw: "<html><body>Bad Gateway</body></html>" };
const CHECK_CONNECTION = "Check your connection";

describe("(W2) a 5xx with no readable code, and the follow-up screens", () => {
  /** Never the old fallthrough: "request failed (N)" with "Check your connection ...". */
  function expectNoRequestFailed() {
    const text = document.body.textContent ?? "";
    expect(text).not.toContain("request failed");
    expect(text).not.toContain(CHECK_CONNECTION);
    expect(text).not.toContain("Bad Gateway");
  }

  // Revert the no-code 5xx branch of model_catalog_ui.tsx readErrorDetail -> "request failed (502)".
  test("W2-E15a model catalog: a 502 with an HTML body is the shared server text", async () => {
    stub([{ method: "GET", match: pathEnds(PROJECTS_PATH), reply: HTML_502 }]);
    render(
      createElement(ModelCatalogUI, {
        apiBaseUrl: API,
        organizationId: ORG,
        connectionId: CONN,
        locale: "en",
      }),
    );
    fireEvent.click(screen.getByTestId("load-projects-button"));
    await waitFor(() => expect(screen.getByTestId("projects-error")).toBeTruthy());
    expect(screen.getByTestId("projects-error").getAttribute("role")).toBe("alert");
    expect(screen.getByTestId("projects-error").textContent).toBe(EN_SERVER(502));
    expect(screen.getByTestId("projects-error-recovery").textContent).toBe(EN_SERVER_NEXT);
    expect(screen.queryByText("No projects found")).toBeNull();
    expectNoRequestFailed();
  });

  // Revert the no-code 5xx branch of costprofile_schema_ui.tsx readErrorDetail.
  test("W2-E15b cost profile search: a 502 with an HTML body is the shared server text", async () => {
    stub([{ method: "GET", match: pathEnds(SEARCH_PATH), reply: HTML_502 }]);
    render(
      createElement(CostProfileSearchPanel, {
        apiBaseUrl: API,
        organizationId: ORG,
        projectId: PROJECT,
        locale: "en",
      }),
    );
    await waitFor(() => expect(screen.getByTestId("cost-profile-form-error")).toBeTruthy());
    expect(screen.getByTestId("cost-profile-form-error").getAttribute("role")).toBe("alert");
    expect(screen.getByTestId("cost-profile-form-error").textContent).toBe(EN_SERVER(502));
    expect(screen.getByTestId("cost-profile-form-error-recovery").textContent).toBe(EN_SERVER_NEXT);
    expectNoRequestFailed();
  });

  // Revert the no-code 5xx branch of model_to_artifact_mapping_ui.tsx readErrorDetail.
  test("W2-E15c model-to-artifact mapping: a 502 with an HTML body is the shared server text", async () => {
    stub([{ method: "GET", match: pathEnds(ARTIFACTS_PATH), reply: HTML_502 }]);
    render(
      createElement(ModelToArtifactMappingUI, {
        apiBaseUrl: API,
        organizationId: ORG,
        connectionId: CONN,
        modelName: ALIAS,
        locale: "en",
      }),
    );
    fireEvent.click(screen.getByTestId("load-artifacts-button"));
    await waitFor(() => expect(screen.getByTestId("artifacts-error")).toBeTruthy());
    expect(screen.getByTestId("artifacts-error").getAttribute("role")).toBe("alert");
    expect(screen.getByTestId("artifacts-error").textContent).toBe(EN_SERVER(502));
    expect(screen.getByTestId("artifacts-error-recovery").textContent).toBe(EN_SERVER_NEXT);
    expect(screen.queryByText("No trainable artifacts")).toBeNull();
    expectNoRequestFailed();
  });

  // Revert the no-code 5xx branch of capability_compatibility_ui.tsx readErrorDetail -> red; move
  // it before the 503 gateway mapping -> the 503 half is red.
  test("W2-E15d capability compatibility: a 502 with an HTML body is the shared server text; a 503 one keeps the gateway text", async () => {
    stub([{ method: "GET", match: pathEnds(CAP_PATH), reply: HTML_502 }]);
    const mountCompat = () =>
      render(
        createElement(CapabilityCompatibilityUI, {
          apiBaseUrl: API,
          organizationId: ORG,
          connectionId: CONN,
          projectId: PROJECT,
          modelName: ALIAS,
          locale: "en",
        }),
      );
    mountCompat();
    fireEvent.click(screen.getByRole("button", { name: "Check compatibility" }));
    await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
    expect(screen.getByRole("alert").textContent).toBe(EN_SERVER(502));
    expect(screen.getByTestId("compat-error-recovery").textContent).toBe(EN_SERVER_NEXT);
    expectNoRequestFailed();
    cleanup();
    stub([
      {
        method: "GET",
        match: pathEnds(CAP_PATH),
        reply: { status: 503, raw: "<html>Service Unavailable</html>" },
      },
    ]);
    mountCompat();
    fireEvent.click(screen.getByRole("button", { name: "Check compatibility" }));
    await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
    expect(screen.getByRole("alert").textContent).toBe(
      "The gateway could not be reached, so compatibility could not be determined. No recommendation is made.",
    );
    expect(document.body.textContent).not.toContain(EN_SERVER(503));
  });

  // ------------------------------------------------------------------------- ingestion panel
  const IORG = "11111111-1111-1111-1111-111111111111";
  const IPROJ = "22222222-2222-2222-2222-222222222222";
  const ICONN = "33333333-3333-3333-3333-333333333333";
  const ING = "44444444-4444-4444-4444-444444444444";
  const IAPI = "https://api.example";
  const IBASE = ingestionsUrl(IAPI, IORG, IPROJ, ICONN);
  const iview = () => ({
    id: ING,
    dataset_source_connection_id: ICONN,
    source_type: "s3",
    purpose: "training",
    dataset_name: "tickets",
    status: "capturing",
    failure_code: null,
    last_error: null,
    snapshot_object_count: 3,
    snapshot_source_bytes: 1200,
    parts_stored: 0,
    extract_bytes_written: 0,
    stalled_steps: 0,
    not_before: null,
    cancel_requested: false,
    duplicates_dropped: 0,
    dataset_id: null,
    dataset_version: null,
    created_at: "2026-12-09T10:00:00+00:00",
    completed_at: null,
  });
  function mountIngestion(locale: Locale) {
    render(
      createElement(DatasetSourceIngestionPanel, {
        apiBaseUrl: IAPI,
        organizationId: IORG,
        projectId: IPROJ,
        connectionId: ICONN,
        allowedPurposes: ["training"],
        locale,
        stepGapMs: 300,
        pollMs: 20,
      }),
    );
  }

  // Revert detailText in dataset_source_ingestion_panel_ui.tsx refusalText -> the raw code.
  test.each([
    ["en", `${EN_UNAVAILABLE} ${EN_SERVER_NEXT}`],
    ["ar", `${AR_UNAVAILABLE} ${AR_SERVER_NEXT}`],
  ] as const)(
    "W2-E16a ingestion panel: a 503 database_unavailable list load is the shared unavailable text (%s), never the code or an empty list",
    async (locale, want) => {
      stub([
        {
          method: "GET",
          match: eq(`${IBASE}?limit=50`),
          reply: { status: 503, body: { detail: "database_unavailable" } },
        },
      ]);
      mountIngestion(locale);
      await waitFor(() => expect(screen.getByTestId("ingestion-list-error")).toBeTruthy());
      expect(screen.getByTestId("ingestion-list-error").getAttribute("role")).toBe("alert");
      expect(screen.getByTestId("ingestion-list-error").textContent).toBe(want);
      expect(screen.queryByTestId("ingestion-list-empty")).toBeNull();
      expect(document.body.textContent).not.toContain("database_unavailable");
    },
  );

  // Same revert -> the raw code is the list error.
  test("W2-E16b ingestion panel: a 500 list load with an unmapped code is the generic shared server text", async () => {
    stub([{ method: "GET", match: eq(`${IBASE}?limit=50`), reply: W2_500 }]);
    mountIngestion("en");
    await waitFor(() => expect(screen.getByTestId("ingestion-list-error")).toBeTruthy());
    expect(screen.getByTestId("ingestion-list-error").textContent).toBe(EN_SERVER_FULL);
    expect(screen.queryByTestId("ingestion-list-empty")).toBeNull();
    expectW2NoCodeNotBusy();
  });

  // Revert detailText in the step path -> the raw code is the step message.
  test("W2-E16c ingestion panel: a 500 step with an unmapped code is the generic shared server text, never Completed", async () => {
    stub([
      { method: "GET", match: eq(`${IBASE}?limit=50`), reply: ok({ items: [] }) },
      { method: "POST", match: eq(IBASE), reply: ok(iview(), 201) },
      { method: "GET", match: eq(`${IBASE}/${ING}`), reply: ok(iview()) },
      { method: "POST", match: eq(`${IBASE}/${ING}/run`), reply: W2_500 },
    ]);
    mountIngestion("en");
    await waitFor(() => expect(screen.getByTestId("ingestion-list-empty")).toBeTruthy());
    fireEvent.change(screen.getByTestId("ingestion-dataset-name"), {
      target: { value: "tickets" },
    });
    fireEvent.click(screen.getByTestId("ingestion-start"));
    await waitFor(
      () => expect(screen.getByTestId("ingestion-message").textContent).toBe(EN_SERVER_FULL),
      { timeout: 3000 },
    );
    expect(screen.getByTestId("ingestion-message").getAttribute("role")).toBe("alert");
    expect(screen.getByTestId("ingestion-state").textContent).not.toBe("Completed");
    expectW2NoCodeNotBusy();
  });

  // Revert the panel's no-detail branch (noDetailText) -> "Something went wrong loading this. You
  // can retry." for an HTML 502, on the list and on a step: red.
  test("W2-E16d ingestion panel: an HTML 502 list load is the shared server text, not the panel's own retry sentence", async () => {
    stub([{ method: "GET", match: eq(`${IBASE}?limit=50`), reply: HTML_502 }]);
    mountIngestion("en");
    await waitFor(() => expect(screen.getByTestId("ingestion-list-error")).toBeTruthy());
    expect(screen.getByTestId("ingestion-list-error").textContent).toBe(
      `${EN_SERVER(502)} ${EN_SERVER_NEXT}`,
    );
    expect(document.body.textContent).not.toContain("Something went wrong loading this");
  });

  test("W2-E16e ingestion panel: an HTML 502 step is the shared server text, never Completed", async () => {
    stub([
      { method: "GET", match: eq(`${IBASE}?limit=50`), reply: ok({ items: [] }) },
      { method: "POST", match: eq(IBASE), reply: ok(iview(), 201) },
      { method: "GET", match: eq(`${IBASE}/${ING}`), reply: ok(iview()) },
      { method: "POST", match: eq(`${IBASE}/${ING}/run`), reply: HTML_502 },
    ]);
    mountIngestion("en");
    await waitFor(() => expect(screen.getByTestId("ingestion-list-empty")).toBeTruthy());
    fireEvent.change(screen.getByTestId("ingestion-dataset-name"), {
      target: { value: "tickets" },
    });
    fireEvent.click(screen.getByTestId("ingestion-start"));
    await waitFor(
      () =>
        expect(screen.getByTestId("ingestion-message").textContent).toBe(
          `${EN_SERVER(502)} ${EN_SERVER_NEXT}`,
        ),
      { timeout: 3000 },
    );
    expect(screen.getByTestId("ingestion-state").textContent).not.toBe("Completed");
    expect(document.body.textContent).not.toContain("Something went wrong loading this");
  });

  // ------------------------------------------------------------- target-application/common.ts
  // Revert failureMessage to the busy-only branch (or safeFailureMessage to `detail: null`) ->
  // "The service had a problem (503)." instead of the unavailable text, red.
  test.each([
    ["en", `${EN_UNAVAILABLE} ${EN_SERVER_NEXT}`],
    ["ar", `${AR_UNAVAILABLE} ${AR_SERVER_NEXT}`],
  ] as const)(
    "W2-S4 failureMessage / safeFailureMessage: 503 database_unavailable is the shared unavailable text (%s)",
    (locale, want) => {
      const down = { kind: "http", status: 503, detail: "database_unavailable" } as const;
      expect(failureMessage(down, locale)).toBe(want);
      expect(safeFailureMessage(down, locale)).toBe(want);
      expect(failureMessage(down, locale)).not.toContain("database_unavailable");
    },
  );

  // ------------------------------------------------------------------------- upload screen
  // Revert the 5xx branch of resumable_dataset_upload_ui.tsx describeText -> en "request failed
  // (503) ...", ar the unexpected-answer sentence with the raw code: red. The kind is unchanged.
  test("W2-E17a upload screen: a 503 database_unavailable is the shared unavailable text in en and ar, still retryable", () => {
    const f = classifyFailure(503, "database_unavailable");
    expect(f.kind).toBe("retryable");
    expect(f.text.en).toBe(`${EN_UNAVAILABLE} ${EN_SERVER_NEXT}`);
    expect(f.text.ar).toBe(`${AR_UNAVAILABLE} ${AR_SERVER_NEXT}`);
  });
  test("W2-E17b upload screen: a 500 with an unmapped code is the generic shared server text, no code, still retryable", () => {
    const f = classifyFailure(500, W2_CODE);
    expect(f.kind).toBe("retryable");
    expect(f.text.en).toBe(EN_SERVER_FULL);
    expect(f.text.ar).toBe(AR_SERVER_FULL);
    // A code the screen maps keeps its own words, and its kind (storage_unavailable, 503).
    const storage = classifyFailure(503, "storage_unavailable");
    expect(storage.kind).toBe("storage_unavailable");
    expect(storage.text.en).not.toBe(`${EN_SERVER(503)} ${EN_SERVER_NEXT}`);
  });

  test("W2-E17c upload screen: a 5xx with no code is the generic shared server text, still retryable; a 4xx with none keeps 'request failed'", () => {
    const f = classifyFailure(502, null);
    expect(f.kind).toBe("retryable");
    expect(f.text.en).toBe(`${EN_SERVER(502)} ${EN_SERVER_NEXT}`);
    expect(f.text.ar).toBe(`${AR_SERVER(502)} ${AR_SERVER_NEXT}`);
    expect(String(classifyFailure(400, null).text.en)).toContain("(400)");
    expect(String(classifyFailure(400, null).text.en)).not.toContain(EN_SERVER_NEXT);
  });
});
