// FTF-UX07: one stub for the real-build action pins. Every screen's routes answer in three ways,
// chosen by the test before it presses the action: a fast success (~300 ms), a delayed success
// (1.5 s, past the announcer's 1 s start delay) and a refusal (a 4xx with a code the screen knows).
// The routes live under their own organization so they never collide with the other fixtures.
import type { IncomingMessage, ServerResponse } from "node:http";

import { JSON_FIELDS } from "../../components/target-application/manifest_review_edit_ui_with_per_field_evidence";

// "rbac" (FTF-UX07 PR B sweep): every route under the organization refuses with 403
// role_not_authorized. Under the other modes a route this stub does not script answers 404
// not_found after the mode's delay (the sweep's "slow, then refused" case).
export type Ux07Mode = "fast" | "slow" | "refuse" | "rbac" | "slowrefuse";
export const UX07_MODES: readonly Ux07Mode[] = ["fast", "slow", "refuse"];
export const ux07 = {
  mode: "fast" as Ux07Mode,
  rbacCode: "role_not_authorized",
  /** FTF-04A22 pin only: serve the project's requirements list (the requirements journey's sweep
   * entry needs it unserved, so its Retry is on screen). */
  requirements: false,
};
const DELAY: Record<Ux07Mode, number> = {
  fast: 300,
  slow: 1500,
  refuse: 300,
  rbac: 300,
  // FTF-UX07 PR B: a refusal slow enough for the user to move elsewhere first.
  slowrefuse: 1500,
};
const ORG_PATH_PREFIX = () => `/api/v1/organizations/${ORG_UX}`;

export const ORG_UX = "70000000-0000-4000-8000-000000000001";
export const PROJECT_UX = "70000000-0000-4000-8000-000000000002";
export const CONNECTION_UX = "70000000-0000-4000-8000-000000000003";
export const SNAPSHOT_UX = "70000000-0000-4000-8000-000000000004";
export const SNAPSHOT_EMPTY = "70000000-0000-4000-8000-000000000005";
export const CANDIDATE = "70000000-0000-4000-8000-000000000006";
const PROJECT_PATH = `/api/v1/organizations/${ORG_UX}/projects/${PROJECT_UX}`;
export const MANIFEST_UX = "70000000-0000-4000-8000-000000000007";
export const SUITE_UX = "70000000-0000-4000-8000-000000000009";
export const CASE_UX = (n: number) =>
  `70000000-0000-4000-8000-0000000001${String(n).padStart(2, "0")}`;
function evalCase(n: number, extra: Record<string, unknown> = {}) {
  return {
    id: CASE_UX(n),
    case_key: `case-${n}`,
    category: "refunds",
    severity: "high",
    critical: false,
    language: "en",
    group_key: `group-${n}`,
    input_json: { prompt: "p" },
    expected_json: { state: "refunded" },
    grader_type: "exact_match",
    grader_config_json: {},
    weight: 1,
    ...extra,
  };
}
export const SUITE_LOCK = "70000000-0000-4000-8000-000000000010";
function suite(status: "draft" | "locked") {
  return {
    id: SUITE_LOCK,
    agent_manifest_id: MANIFEST_UX,
    version: 1,
    status,
    purpose: "development",
    name: "support-suite",
    grading_logic_version: 1,
    reviewer_id: null,
    locked_at: status === "locked" ? "2026-12-01T10:00:00+00:00" : null,
  };
}
export const DATASET_MAP = "70000000-0000-4000-8000-000000000011";
// FTF-UX07 PR B1: the H011 step 5 (approve / reject) needs a saved version. The stub keeps the
// document the wizard saved and lists it as version 1; `resetUx07Mappings` clears it.
const MAPPING_UX = "70000000-0000-4000-8000-000000000012";
let savedMapping: unknown = null;
export function resetUx07Mappings(): void {
  savedMapping = null;
}
function mappingRow(extra: Record<string, unknown> = {}) {
  return {
    id: MAPPING_UX,
    dataset_id: DATASET_MAP,
    dataset_name: "sweep-chats",
    dataset_purpose: "training",
    dataset_version: 1,
    dataset_sha256: "a".repeat(64),
    mapping_version: 1,
    parent_mapping_version: null,
    mapping_sha256: "b".repeat(64),
    importer: "jsonl",
    importer_version: "1",
    transform_version: "1",
    source_schema_sha256: null,
    tool_definitions_sha256: "c".repeat(64),
    preview_sha256: "d".repeat(64),
    preview_counts: { seen: 2, accepted: 2, rejected: 0 },
    status: "proposed",
    allowed_purposes_snapshot: ["training"],
    approved_purpose: null,
    approved_by: null,
    approver_role: null,
    approved_at: null,
    created_by: "user-1",
    created_at: "2026-12-01T10:00:00+00:00",
    updated_at: "2026-12-01T10:00:00+00:00",
    masked: false,
    mapping_document: savedMapping,
    decision: null,
    ...extra,
  };
}
const RAW = (i: number) => ({
  conversation: [
    { role: "human", content: `hello ${i}` },
    { role: "bot", content: `hi ${i}` },
  ],
});
const PROBE = {
  state: "completed",
  failure_code: null,
  complete: true,
  masked: false,
  headers: null,
  rows: [RAW(1), RAW(2)],
};
const PREVIEW = {
  state: "completed",
  failure_code: null,
  complete: true,
  masked: false,
  counts: { seen: 2, accepted: 2, rejected: 0 },
  source_schema_sha256: null,
  tool_definitions_sha256: "c".repeat(64),
  preview_sha256: "d".repeat(64),
  observed_role_values: ["human", "bot"],
  rows: [1, 2].map((i) => ({
    locator: `line:${i}`,
    outcome: "accepted",
    code: null,
    slot: null,
    raw_row: RAW(i),
    not_mapped: [],
    candidate: {
      messages: [
        { role: "user", content: `hello ${i}` },
        { role: "assistant", content: `hi ${i}` },
      ],
    },
    comparison: [{ slot: "content", raw_type: "str", canonical_type: "str", identical: true }],
  })),
};
const SNAPSHOT_SOURCE = "70000000-0000-4000-8000-000000000008";
const MANIFEST_FIELDS = [
  "agent_entrypoint_json",
  "current_model_binding_json",
  "runtime_dependencies_json",
];
function manifest(status: string, extra: Record<string, unknown> = {}) {
  return {
    id: MANIFEST_UX,
    organization_id: ORG_UX,
    project_id: PROJECT_UX,
    target_source_snapshot_id: SNAPSHOT_SOURCE,
    version: 1,
    status,
    agent_name: "support-agent",
    manifest_sha256: status === "locked" ? "c".repeat(64) : null,
    created_by: "user-1",
    approved_by: null,
    approved_at: null,
    created_at: "2026-10-07T00:00:00+00:00",
    ...Object.fromEntries(JSON_FIELDS.map((field) => [field, null])),
    agent_entrypoint_json: { path: "agent/main.py", symbol: "run" },
    current_model_binding_json: {
      resolved: true,
      model_alias: "gpt-prod",
      role: "current_production",
    },
    runtime_dependencies_json: { python: ">=3.11" },
    ...extra,
  };
}

type Reply = [number, unknown];
interface Route {
  method: "GET" | "POST" | "PATCH";
  path: RegExp;
  ok: (url: URL, body: Record<string, unknown>) => Reply;
  refuse: Reply;
}

const routes: Route[] = [
  // FTF-04A03: list repositories; page 1 has a next page, page 2 does not.
  {
    method: "POST",
    path: new RegExp(`^${PROJECT_PATH}/target-connections/github-repositories$`),
    ok: (_url, body) => {
      const page = Number(body.page ?? 1);
      return [
        200,
        {
          repositories: [
            { repository_identity: `acme/repo-${page}`, private: false, default_branch: "main" },
          ],
          page,
          per_page: 1,
          has_next_page: page === 1,
        },
      ];
    },
    refuse: [401, { detail: "github_credential_rejected" }],
  },
  // FTF-04A04: list branches (page 1 has a next page) and resolve a ref to an exact commit.
  {
    method: "POST",
    path: new RegExp(`^${PROJECT_PATH}/target-connections/github-branches$`),
    ok: (_url, body) => {
      const page = Number(body.page ?? 1);
      return [
        200,
        {
          branches: [{ name: `branch-${page}`, list_time_commit_sha: "a".repeat(40) }],
          page,
          per_page: 1,
          has_next_page: page === 1,
        },
      ];
    },
    refuse: [401, { detail: "github_credential_rejected" }],
  },
  {
    method: "POST",
    path: new RegExp(`^${PROJECT_PATH}/target-connections/github-resolve-ref$`),
    ok: (_url, body) => [200, { ref: body.ref, resolved_commit_sha: "b".repeat(40) }],
    refuse: [404, { detail: "ref_not_found" }],
  },
  // FTF-04A18: list a snapshot's candidates (none for SNAPSHOT_EMPTY) and record a selection.
  {
    method: "GET",
    path: new RegExp(`^${PROJECT_PATH}/target-connections/[^/]+/snapshots/[^/]+/candidates$`),
    ok: (url) => {
      const snapshot = url.pathname.split("/snapshots/")[1]!.split("/")[0]!;
      const items =
        snapshot === SNAPSHOT_EMPTY
          ? []
          : [
              {
                id: CANDIDATE,
                organization_id: ORG_UX,
                target_source_snapshot_id: snapshot,
                display_name: "support-agent",
                framework_or_runtime: "python",
                confidence_score: 0.9,
                discovery_status: "candidate",
              },
            ];
      return [200, { items, limit: 50, offset: 0, total: items.length }];
    },
    refuse: [404, { detail: "snapshot_not_found" }],
  },
  {
    method: "POST",
    path: new RegExp(
      `^${PROJECT_PATH}/target-connections/[^/]+/snapshots/[^/]+/candidates/[^/]+/select$`,
    ),
    ok: (url) => {
      const [, snapshot, candidate] = /\/snapshots\/([^/]+)\/candidates\/([^/]+)\/select$/.exec(
        url.pathname,
      )!;
      return [
        201,
        {
          candidate_id: candidate,
          target_source_snapshot_id: snapshot,
          selected_by: "reviewer@example.test",
          selected_at: "2026-12-01T10:00:00+00:00",
        },
      ];
    },
    refuse: [409, { detail: "stale_snapshot" }],
  },
  // FTF-04A21: the manifest and its evidence, a draft save, submit for review and lock.
  {
    method: "GET",
    path: new RegExp(`^${PROJECT_PATH}/manifests/${MANIFEST_UX}$`),
    ok: () => [200, manifest("draft")],
    refuse: [404, { detail: "manifest_not_found" }],
  },
  {
    method: "GET",
    path: new RegExp(`^${PROJECT_PATH}/manifests/${MANIFEST_UX}/evidence$`),
    ok: () => [
      200,
      MANIFEST_FIELDS.map((field, i) => ({
        id: `ev-${i}`,
        organization_id: ORG_UX,
        agent_manifest_id: MANIFEST_UX,
        field_path: field,
        evidence_type: "repo_symbol",
        repository_commit_sha: "abcdef0123456789abcdef0123456789abcdef01",
        file_path: "agent/main.py",
        line_start: 10,
        line_end: 24,
        symbol: "run",
        content_hash: "sha256:feed",
        confidence_score: 0.9,
      })),
    ],
    refuse: [404, { detail: "manifest_not_found" }],
  },
  {
    method: "PATCH",
    path: new RegExp(`^${PROJECT_PATH}/manifests/${MANIFEST_UX}$`),
    ok: (_url, body) => [200, manifest("draft", body)],
    refuse: [409, { detail: "manifest_not_editable" }],
  },
  {
    method: "POST",
    path: new RegExp(`^${PROJECT_PATH}/manifests/${MANIFEST_UX}/submit-for-review$`),
    ok: () => [200, manifest("review_required")],
    refuse: [409, { detail: "manifest_not_draft" }],
  },
  {
    method: "POST",
    path: new RegExp(`^${PROJECT_PATH}/manifests/${MANIFEST_UX}/lock$`),
    ok: () => [200, manifest("locked")],
    refuse: [409, { detail: "manifest_missing_required_fields" }],
  },
  // FTF-04A22: the mandate editor reads the project's critical-behavior requirements.
  {
    method: "GET",
    path: new RegExp(`^${PROJECT_PATH}/requirements$`),
    ok: () => (ux07.requirements ? [200, []] : [404, { detail: "not_found" }]),
    refuse: [404, { detail: "project_not_found" }],
  },
  // FTF-H011: the mapping wizard reads a sample of the file, then previews the mapping.
  {
    method: "GET",
    path: new RegExp(`^${PROJECT_PATH}/datasets/${DATASET_MAP}/mappings$`),
    ok: () => [200, { items: savedMapping ? [mappingRow()] : [], next_after: null }],
    refuse: [404, { detail: "dataset_not_found" }],
  },
  {
    method: "POST",
    path: new RegExp(`^${PROJECT_PATH}/datasets/${DATASET_MAP}/mappings$`),
    ok: (_url, body) => {
      savedMapping = body.mapping ?? null;
      return [201, { ...mappingRow(), created: true }];
    },
    refuse: [404, { detail: "dataset_not_found" }],
  },
  {
    method: "POST",
    path: new RegExp(`^${PROJECT_PATH}/datasets/${DATASET_MAP}/mappings/${MAPPING_UX}/approve$`),
    ok: (_url, body) => [
      200,
      mappingRow({
        status: "approved",
        approved_purpose: "training",
        approved_by: "user-admin",
        approver_role: "workspace_admin",
        approved_at: "2026-12-01T11:00:00+00:00",
        decision: {
          action: "approve",
          rationale: body.rationale ?? null,
          decided_by: "user-admin",
        },
      }),
    ],
    refuse: [409, { detail: "preview_stale" }],
  },
  {
    method: "POST",
    path: new RegExp(`^${PROJECT_PATH}/datasets/${DATASET_MAP}/mappings/${MAPPING_UX}/reject$`),
    ok: (_url, body) => [
      200,
      mappingRow({
        status: "rejected",
        decision: { action: "reject", rationale: body.rationale ?? null, decided_by: "user-admin" },
      }),
    ],
    refuse: [409, { detail: "mapping_already_decided" }],
  },
  {
    method: "POST",
    path: new RegExp(`^${PROJECT_PATH}/datasets/${DATASET_MAP}/mapping-worksheets$`),
    ok: () => [
      200,
      {
        state: "completed",
        failure_code: null,
        masked: false,
        sheets: [{ name: "Sheet1", state: "visible", hidden: false }],
      },
    ],
    refuse: [404, { detail: "dataset_not_found" }],
  },
  {
    method: "POST",
    path: new RegExp(`^${PROJECT_PATH}/datasets/${DATASET_MAP}/mapping-probe$`),
    ok: () => [200, PROBE],
    refuse: [404, { detail: "dataset_not_found" }],
  },
  {
    method: "POST",
    path: new RegExp(`^${PROJECT_PATH}/datasets/${DATASET_MAP}/mapping-preview$`),
    ok: () => [200, PREVIEW],
    refuse: [404, { detail: "dataset_not_found" }],
  },
  // FTF-0603: a draft suite with one case, then locked.
  {
    method: "GET",
    path: new RegExp(`^${PROJECT_PATH}/evaluation-suites/${SUITE_LOCK}$`),
    ok: () => [200, suite("draft")],
    refuse: [404, { detail: "suite_not_found" }],
  },
  {
    method: "GET",
    path: new RegExp(`^${PROJECT_PATH}/evaluation-suites/${SUITE_LOCK}/cases$`),
    // A critical "refunds" case: with "refunds" as the plan's category the suite validates.
    ok: () => [200, { items: [evalCase(1, { critical: true })], next_after: null }],
    refuse: [404, { detail: "suite_not_found" }],
  },
  {
    method: "POST",
    path: new RegExp(`^${PROJECT_PATH}/evaluation-suites/${SUITE_LOCK}/lock$`),
    ok: () => [200, suite("locked")],
    refuse: [409, { detail: "suite_not_draft" }],
  },
  // FTF-0602: list a suite's cases (two pages), import cases, save one case.
  {
    method: "GET",
    path: new RegExp(`^${PROJECT_PATH}/evaluation-suites/${SUITE_UX}/cases$`),
    ok: (url) =>
      url.searchParams.get("after")
        ? [200, { items: [evalCase(2)], next_after: null }]
        : [200, { items: [evalCase(1)], next_after: "page-2" }],
    refuse: [404, { detail: "suite_not_found" }],
  },
  {
    method: "POST",
    path: new RegExp(`^${PROJECT_PATH}/evaluation-suites/${SUITE_UX}/cases$`),
    ok: (_url, body) => [
      201,
      {
        items: ((body.cases as Record<string, unknown>[] | undefined) ?? []).map((row, i) =>
          evalCase(50 + i, row),
        ),
      },
    ],
    refuse: [409, { detail: "suite_locked" }],
  },
  {
    method: "PATCH",
    path: new RegExp(`^${PROJECT_PATH}/evaluation-suites/${SUITE_UX}/cases/[^/]+$`),
    ok: (url, body) => [200, { ...evalCase(Number(url.pathname.slice(-2))), ...body }],
    refuse: [409, { detail: "suite_locked" }],
  },
];

async function readJson(req: IncomingMessage): Promise<Record<string, unknown>> {
  const chunks: Buffer[] = [];
  for await (const chunk of req) chunks.push(chunk as Buffer);
  if (chunks.length === 0) return {};
  try {
    const value: unknown = JSON.parse(Buffer.concat(chunks).toString("utf8"));
    return value && typeof value === "object" ? (value as Record<string, unknown>) : {};
  } catch {
    return {};
  }
}

export async function handleUx07(req: IncomingMessage, res: ServerResponse): Promise<boolean> {
  const url = new URL(req.url ?? "/", "http://stub");
  if (!url.pathname.startsWith(ORG_PATH_PREFIX())) return false;
  const route = routes.find((r) => r.method === req.method && r.path.test(url.pathname));
  const body = req.method === "GET" ? {} : await readJson(req);
  const mode = ux07.mode;
  await new Promise((ok) => setTimeout(ok, DELAY[mode]));
  const [status, reply]: Reply =
    mode === "rbac"
      ? [ux07.rbacCode === "not_authenticated" ? 401 : 403, { detail: ux07.rbacCode }]
      : !route
        ? [404, { detail: "not_found" }]
        : mode === "refuse" || mode === "slowrefuse"
          ? route.refuse
          : route.ok(url, body);
  res.writeHead(status, { "content-type": "application/json" }).end(JSON.stringify(reply));
  return true;
}
