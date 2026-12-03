// FTF-0516-F1: dataset issue resolution fixtures for the real-build stub API (the same shapes as
// ftf_0516_f1.spec.ts, keyed by path). Evidence digests are full unbroken 64-character sha256
// strings, which is what made the loaded screen scroll sideways at 320 px.
import type { IncomingMessage, ServerResponse } from "node:http";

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

// ---- FTF-0516-F2: a live flow for the real build (busy buttons, focus, announcements) ----------

export const DATASET_F2 = "15151515-1515-4151-8151-151515151515";
const BASE_F2 = `/api/v1/organizations/${ORG}/projects/${PROJECT}/datasets/${DATASET_F2}`;
/** Longer than BUSY_AFTER_MS (1 s), so the "working" announcement is due while it runs. */
export const SLOW_MS = 1300;
export const ISSUE_A = sha("a");
export const ISSUE_B = sha("b");
const PAGE_2 = sha("7");

const recorded: ReturnType<typeof resolution>[] = [];
let version = 3;

const sendJson = (res: ServerResponse, status: number, body: unknown) =>
  res.writeHead(status, { "content-type": "application/json" }).end(JSON.stringify(body));
const later = (ms: number) => new Promise((ok) => setTimeout(ok, ms));

function readJson(req: IncomingMessage): Promise<Record<string, unknown>> {
  return new Promise((ok) => {
    const chunks: Buffer[] = [];
    req.on("data", (c: Buffer) => chunks.push(c));
    req.on("end", () => ok(JSON.parse(Buffer.concat(chunks).toString() || "{}")));
  });
}

/** Answers the FTF-0516-F2 dataset's requests; returns false for anything else. */
export async function handleIssuesFlow(
  req: IncomingMessage,
  res: ServerResponse,
): Promise<boolean> {
  const url = req.url ?? "";
  if (!url.startsWith(BASE_F2)) return false;
  const rest = url.slice(BASE_F2.length);
  if (req.method === "GET" && rest === "/quality-report") {
    await later(SLOW_MS);
    sendJson(res, 200, { ...report, dataset_id: DATASET_F2, resolution_version: version });
    return true;
  }
  if (req.method === "GET" && rest === "/issues?limit=50") {
    sendJson(res, 200, { items: [issue(ISSUE_A)], next_after: PAGE_2 });
    return true;
  }
  if (req.method === "GET" && rest === `/issues?limit=50&after=${PAGE_2}`) {
    await later(SLOW_MS);
    sendJson(res, 200, { items: [issue(ISSUE_B, { severity: "warning" })], next_after: null });
    return true;
  }
  if (req.method === "GET" && rest === "/issue-resolutions?limit=50") {
    sendJson(res, 200, { items: recorded });
    return true;
  }
  if (req.method === "POST" && rest === "/resolve-issue") {
    const body = await readJson(req);
    await later(SLOW_MS);
    const item = (body.resolutions as Record<string, unknown>[])[0]!;
    // A rationale of "refuse" scripts a refusal (a known code).
    if (item.reason === "refuse") {
      sendJson(res, 409, { detail: "stale_resolution_version" });
      return true;
    }
    version += 1;
    const decision = {
      ...resolution(String(item.issue_id)),
      action: item.action,
      engine_decision: item.action === "waive" ? "waived" : "resolved",
      excluded_batch_positions: (item.excluded_batch_positions as number[] | undefined) ?? [],
      successor_dataset_id: (item.successor_dataset_id as string | undefined) ?? null,
      before_evidence_sha256: item.expected_before_evidence_sha256,
      after_evidence_sha256: item.action === "waive" ? null : AFTER,
      reason: item.reason,
      resolution_version_after: version,
    };
    recorded.unshift(decision as ReturnType<typeof resolution>);
    sendJson(res, 201, {
      quality_report_id: REPORT,
      resolution_version: version,
      replayed: false,
      items: [decision],
    });
    return true;
  }
  return false;
}
