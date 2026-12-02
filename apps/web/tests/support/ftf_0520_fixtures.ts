// FTF-0520 test fixtures: response bodies shaped exactly as the live routes serialize them
// (dataset_routes, direct_object_storage_upload_routes, dataset_source_connection_routes,
// dataset_quality_routes, dataset_mapping_routes, dataset_split_manifest_routes,
// review_queue_routes, review_export_routes). Shared by the jsdom spec and the Chromium spec.

export const API = "http://localhost:8000";
export const ORG = "11111111-1111-4111-8111-111111111111";
export const PROJECT = "22222222-2222-4222-8222-222222222222";
export const DATASET = "33333333-3333-4333-8333-333333333333";
export const UPLOAD = "44444444-4444-4444-8444-444444444444";
export const SOURCE = "55555555-5555-4555-8555-555555555555";
export const OTHER_DATASET = "66666666-6666-4666-8666-666666666666";
export const MANIFEST = "77777777-7777-4777-8777-777777777777";
export const OTHER_MANIFEST = "88888888-8888-4888-8888-888888888888";
export const QUEUE = "99999999-9999-4999-8999-999999999999";
export const OTHER_QUEUE = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
export const EXPORT_DONE = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
export const EXPORT_FAILED = "cccccccc-cccc-4ccc-8ccc-cccccccccccc";
export const EXPORT_PENDING = "dddddddd-dddd-4ddd-8ddd-dddddddddddd";
export const RESULT_DATASET = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee";

export const P = `/api/v1/organizations/${ORG}/projects/${PROJECT}`;
export const URLS = {
  dataset: `${P}/datasets/${DATASET}`,
  upload: `${P}/upload-sessions/${UPLOAD}`,
  source: `${P}/dataset-sources/${SOURCE}`,
  quality: `${P}/datasets/${DATASET}/quality-report`,
  mappings: `${P}/datasets/${DATASET}/mappings?limit=200`,
  splits: `${P}/dataset-splits?limit=50`,
  split: (id: string) => `${P}/dataset-splits/${id}`,
  queues: `${P}/reviews?limit=200`,
  exports: (q: string) => `${P}/reviews/${q}/exports?limit=200`,
};

export const sha = (c: string) => c.repeat(64);

export function dataset(over: Record<string, unknown> = {}) {
  return {
    id: DATASET,
    organization_id: ORG,
    project_id: PROJECT,
    name: "support-conversations",
    version: 3,
    purpose: "training",
    upload_session_id: UPLOAD,
    verified_sha256: sha("1"),
    verified_size_bytes: 1048576,
    created_by: "user-ml",
    created_at: "2026-11-20T10:00:00+00:00",
    ...over,
  };
}

export function upload(over: Record<string, unknown> = {}) {
  return {
    id: UPLOAD,
    project_id: PROJECT,
    dataset_source_connection_id: SOURCE,
    purpose: "training",
    status: "verified",
    declared_size_bytes: 1048576,
    declared_sha256: sha("1"),
    declared_content_type: "application/jsonl",
    declared_encoding: "utf-8",
    rejection_reason: null,
    created_at: "2026-11-20T09:00:00+00:00",
    expires_at: "2026-11-21T09:00:00+00:00",
    finalized_at: "2026-11-20T10:00:00+00:00",
    ...over,
  };
}

export function source(over: Record<string, unknown> = {}) {
  return {
    id: SOURCE,
    organization_id: ORG,
    project_id: PROJECT,
    source_type: "upload",
    display_name: "Support uploads",
    has_credential: false,
    has_connection_config: false,
    allowed_purposes: ["training", "validation"],
    security_classification: "internal",
    connection_status: "active",
    last_validated_at: null,
    created_by: "user-admin",
    created_at: "2026-11-01T00:00:00+00:00",
    updated_at: "2026-11-01T00:00:00+00:00",
    revoked_at: null,
    ...over,
  };
}

export function quality(over: Record<string, unknown> = {}) {
  return {
    id: "f0f0f0f0-f0f0-4f0f-8f0f-f0f0f0f0f0f0",
    dataset_id: DATASET,
    dataset_version: 3,
    dataset_sha256: sha("1"),
    report_seq: 2,
    report_sha256: sha("2"),
    detector_versions: { exact_duplicate: "1", pii_secret: "1" },
    detectors_reported: ["exact_duplicate", "pii_secret"],
    issue_count: 7,
    blocking_count: 2,
    warning_count: 5,
    resolution_version: 1,
    is_clean: false,
    blocks_split: true,
    blocks_training: true,
    residual_risk_disclosure: "Detectors can miss issues; review samples before training.",
    created_at: "2026-11-20T11:00:00+00:00",
    updated_at: "2026-11-20T11:00:00+00:00",
    ...over,
  };
}

export function mapping(over: Record<string, unknown> = {}) {
  return {
    id: "e1e1e1e1-e1e1-4e1e-8e1e-e1e1e1e1e1e1",
    dataset_id: DATASET,
    dataset_name: "support-conversations",
    dataset_purpose: "training",
    dataset_version: 3,
    dataset_sha256: sha("1"),
    mapping_version: 2,
    parent_mapping_version: 1,
    mapping_sha256: sha("3"),
    importer: "jsonl",
    importer_version: "1",
    transform_version: "1",
    source_schema_sha256: null,
    tool_definitions_sha256: sha("4"),
    preview_sha256: sha("5"),
    preview_counts: { accepted: 41, rejected: 2 },
    status: "approved",
    allowed_purposes_snapshot: ["training"],
    approved_purpose: "training",
    approved_by: "user-admin",
    approver_role: "workspace_admin",
    approved_at: "2026-11-20T12:00:00+00:00",
    created_by: "user-ml",
    created_at: "2026-11-20T11:30:00+00:00",
    updated_at: "2026-11-20T12:00:00+00:00",
    masked: false,
    mapping_document: null,
    decision: null,
    ...over,
  };
}

const leakage = (over: Record<string, unknown> = {}) => ({
  status: "clear",
  finding_counts: { exact_hash: { train_vs_final: 0 }, near_duplicate: { train_vs_final: 1 } },
  methods_run: ["exact_hash", "near_duplicate"],
  methods_not_run: ["semantic"],
  review_count: 1,
  leakage_report_sha256: sha("6"),
  reviewed_leakage_report_sha256: sha("6"),
  ...over,
});

export function manifestSummary(id: string, over: Record<string, unknown> = {}) {
  return {
    id,
    organization_id: ORG,
    project_id: PROJECT,
    name: "support-split",
    version: 1,
    parent_version: null,
    strategy: "group_hash",
    seed: "seed-1",
    ratios: [80, 10, 5, 5],
    cutoff: null,
    normalization_version: "1",
    tokenizer_identity: null,
    split_manifest_sha256: sha("7"),
    proposal_sha256: sha("8"),
    leakage_report_sha256: sha("6"),
    leakage_status: "clear",
    reviewed_leakage_report_sha256: sha("6"),
    migrated_from_legacy_sha256: null,
    status: "locked",
    frozen_manifest_sha256: sha("9"),
    approved_by: "user-admin",
    locked_at: "2026-11-21T00:00:00+00:00",
    created_by: "user-admin",
    created_at: "2026-11-20T13:00:00+00:00",
    updated_at: "2026-11-21T00:00:00+00:00",
    leakage_summary: leakage(),
    ...over,
  };
}

export function role(r: string, records: number, groups: number | undefined) {
  const row: Record<string, unknown> = {
    role: r,
    purpose: r === "final_qualification" ? "held_out_evaluation" : "training",
    record_count: records,
    role_sha256: sha("a"),
  };
  if (groups !== undefined) row.group_count = groups;
  return row;
}

export function manifestDetail(
  id: string,
  datasetId: string,
  over: Record<string, unknown> = {},
  admin = true,
) {
  return {
    ...manifestSummary(id),
    roles: [
      role("train", 800, 80),
      role("validation", 100, 10),
      role("development_eval", 50, 5),
      role("final_qualification", 50, admin ? 5 : undefined),
    ],
    sources: [
      {
        dataset_id: datasetId,
        dataset_name: "support-conversations",
        dataset_purpose: "training",
        dataset_version: 3,
        dataset_sha256: sha("1"),
        dataset_source_connection_id: SOURCE,
        allowed_purposes_snapshot: ["training"],
        quality_report_id: "f0f0f0f0-f0f0-4f0f-8f0f-f0f0f0f0f0f0",
        quality_report_sha256: sha("2"),
        excluded_positions_sha256: sha("b"),
      },
    ],
    ...over,
  };
}

export function queue(id: string, datasetId: string, over: Record<string, unknown> = {}) {
  return {
    id,
    project_id: PROJECT,
    dataset_id: datasetId,
    dataset_name: "support-conversations",
    dataset_purpose: "training",
    dataset_version: 3,
    scope_id: "f1f1f1f1-f1f1-4f1f-8f1f-f1f1f1f1f1f1",
    record_count: 43,
    schema_version: "1.0",
    status: "ready",
    queue_snapshot_sha256: sha("c"),
    quality_report_id: "f0f0f0f0-f0f0-4f0f-8f0f-f0f0f0f0f0f0",
    quality_report_sha256: sha("2"),
    created_by: "user-ml",
    created_at: "2026-11-22T00:00:00+00:00",
    updated_at: "2026-11-22T00:05:00+00:00",
    ...over,
  };
}

export function exportRow(id: string, status: string, over: Record<string, unknown> = {}) {
  const done = status === "completed";
  return {
    id,
    queue_id: QUEUE,
    project_id: PROJECT,
    idempotency_key: `key-${id.slice(0, 8)}`,
    target_purpose: "training",
    target_dataset_name: "support-reviewed",
    status,
    failure_code: status === "failed" ? "no_approved_records" : null,
    last_error: null,
    read_sha256: done ? sha("d") : null,
    content_sha256: done ? sha("e") : null,
    record_count: done ? 39 : null,
    dataset_id: done ? RESULT_DATASET : null,
    dataset_version: done ? 1 : null,
    export_mapping_sha256: sha("f"),
    created_by: "user-admin",
    created_at: "2026-11-23T00:00:00+00:00",
    updated_at: "2026-11-23T00:01:00+00:00",
    completed_at: done ? "2026-11-23T00:01:00+00:00" : null,
    source_changed_since_export: done ? true : null,
    source_change_reasons: done ? ["approvals_changed"] : null,
    ...over,
  };
}

/** Path (no host) -> [status, body]. */
export type RouteTable = Record<string, [number, unknown]>;

export function fullRoutes(): RouteTable {
  return {
    [URLS.dataset]: [200, dataset()],
    [URLS.upload]: [200, upload()],
    [URLS.source]: [200, source()],
    [URLS.quality]: [200, quality()],
    [URLS.mappings]: [
      200,
      { items: [mapping({ mapping_version: 1, status: "rejected" }), mapping()], next_after: null },
    ],
    [URLS.splits]: [
      200,
      { items: [manifestSummary(MANIFEST), manifestSummary(OTHER_MANIFEST)], next_after: null },
    ],
    [URLS.split(MANIFEST)]: [200, manifestDetail(MANIFEST, DATASET)],
    [URLS.split(OTHER_MANIFEST)]: [200, manifestDetail(OTHER_MANIFEST, OTHER_DATASET)],
    [URLS.queues]: [
      200,
      { items: [queue(OTHER_QUEUE, OTHER_DATASET), queue(QUEUE, DATASET)], next_after: null },
    ],
    [URLS.exports(QUEUE)]: [
      200,
      {
        items: [
          exportRow(EXPORT_DONE, "completed"),
          exportRow(EXPORT_FAILED, "failed"),
          exportRow(EXPORT_PENDING, "pending"),
        ],
        next_after: null,
      },
    ],
  };
}

/** Nothing recorded yet beyond the dataset itself: every later step is pending. */
export function pendingRoutes(): RouteTable {
  return {
    [URLS.dataset]: [200, dataset()],
    [URLS.upload]: [200, upload()],
    [URLS.source]: [200, source()],
    [URLS.quality]: [404, { detail: "quality_report_not_found" }],
    [URLS.mappings]: [200, { items: [], next_after: null }],
    [URLS.splits]: [200, { items: [], next_after: null }],
    [URLS.queues]: [200, { items: [], next_after: null }],
  };
}

// ---- FTF-0520-P2: review items and responses (review_queue_routes.list_items / respond) ----
export const ITEM_A = "a1a1a1a1-0000-4000-8000-00000000000a";
export const ITEM_B = "b2b2b2b2-0000-4000-8000-00000000000b";
export const ITEM_C = "c3c3c3c3-0000-4000-8000-00000000000c";
export const REVIEWS = `${P}/reviews`;
export const ITEMS = (q: string, after: number | null = null) =>
  `${P}/reviews/${q}/items?limit=50${after === null ? "" : `&after_position=${after}`}`;
export const RESPONSES = (q: string) => `${P}/reviews/${q}/responses`;

export function item(id: string, position: number, over: Record<string, unknown> = {}) {
  return {
    id,
    record_id: `rec-${position}`,
    batch_position: position,
    status: "pending",
    drift_reason: null,
    record_sha256: sha("f"),
    text: `user: where is my order ${position}?\nassistant: it shipped.`,
    my_response: null,
    ...over,
  };
}

export function responseRow(
  recordId: string,
  decision: string,
  rationale: string,
  rowVersion: number,
  itemId = ITEM_A,
) {
  return {
    id: "d4d4d4d4-0000-4000-8000-00000000000d",
    queue_id: QUEUE,
    item_id: itemId,
    record_id: recordId,
    decision,
    rationale,
    response_sha256: sha("9"),
    row_version: rowVersion,
  };
}

// ---- FTF-0520-P2a/P2 admin: my-role, reconcile, reviewer sync ----
export const MY_ROLE = `${P}/my-role`;
export const RECONCILE = (q: string) => `${P}/reviews/${q}/reconcile`;
export const SYNC = `${P}/reviews/reviewers/sync`;
