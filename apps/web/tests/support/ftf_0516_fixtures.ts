// FTF-0516-F1: dataset issue resolution fixtures for the real-build stub API (the same shapes as
// ftf_0516_f1.spec.ts, keyed by path). Evidence digests are full unbroken 64-character sha256
// strings, which is what made the loaded screen scroll sideways at 320 px.
import { DATASET, ORG, PROJECT } from "./ftf_0520_fixtures";

const REPORT = "44444444-4444-4444-4444-444444444444";
const sha = (c: string) => c.repeat(64);
const EVIDENCE = sha("e");
const AFTER = sha("f");

const report = {
  id: REPORT,
  dataset_id: DATASET,
  dataset_version: 2,
  dataset_sha256: sha("1"),
  report_seq: 1,
  report_sha256: sha("2"),
  detector_versions: { pii: "1" },
  detectors_reported: ["pii"],
  issue_count: 4,
  blocking_count: 2,
  warning_count: 2,
  resolution_version: 3,
  is_clean: false,
  blocks_split: true,
  blocks_training: true,
  residual_risk_disclosure: "A clean report is not proof the data has no personal data.",
  created_at: "2026-10-09T08:00:00+00:00",
  updated_at: "2026-10-09T08:00:00+00:00",
};

const resolution = (issueId: string) => ({
  id: "66666666-6666-6666-6666-666666666666",
  quality_report_id: REPORT,
  issue_id: issueId,
  action: "exclude",
  engine_decision: "resolved",
  excluded_batch_positions: [1],
  successor_dataset_id: null,
  before_evidence_sha256: EVIDENCE,
  after_evidence_sha256: AFTER,
  reason: "removed the leaked row",
  actor_id: "user-1",
  actor_role: "ml_engineer",
  resolution_version_after: 3,
  created_at: "2026-10-09T09:00:00+00:00",
});

const issue = (id: string, extra: Record<string, unknown> = {}) => ({
  issue_id: id,
  report_id: REPORT,
  detector: "pii",
  category: "personal_data",
  severity: "blocking",
  reason_code: "pii_detected",
  message_sha256: sha("9"),
  batch_positions: [0, 2, 5],
  record_indices: [10, null, 12],
  evidence_digest: null,
  is_detector_failure: false,
  evidence_sha256: EVIDENCE,
  state: "open",
  resolution: null,
  ...extra,
});

const BASE = `/api/v1/organizations/${ORG}/projects/${PROJECT}/datasets/${DATASET}`;

/** Path (no host) -> [status, body] for a loaded issues screen. */
export function issuesRoutes(): Record<string, [number, unknown]> {
  return {
    [`${BASE}/quality-report`]: [200, report],
    [`${BASE}/issues?limit=50`]: [
      200,
      {
        items: [
          issue(sha("a")),
          issue(sha("b"), { severity: "warning" }),
          issue(sha("c"), { is_detector_failure: true }),
          issue(sha("d"), { state: "resolved", resolution: resolution(sha("d")) }),
          issue(sha("8"), { severity: "warning" }),
        ],
        next_after: null,
      },
    ],
    [`${BASE}/issue-resolutions?limit=50`]: [200, { items: [resolution(sha("d"))] }],
  };
}
