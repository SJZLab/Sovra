// FTF-UX07: one stub for the real-build action pins. Every screen's routes answer in three ways,
// chosen by the test before it presses the action: a fast success (~300 ms), a delayed success
// (1.5 s, past the announcer's 1 s start delay) and a refusal (a 4xx with a code the screen knows).
// The routes live under their own organization so they never collide with the other fixtures.
import type { IncomingMessage, ServerResponse } from "node:http";

export type Ux07Mode = "fast" | "slow" | "refuse";
export const UX07_MODES: readonly Ux07Mode[] = ["fast", "slow", "refuse"];
export const ux07 = { mode: "fast" as Ux07Mode };
const DELAY: Record<Ux07Mode, number> = { fast: 300, slow: 1500, refuse: 300 };

export const ORG_UX = "70000000-0000-4000-8000-000000000001";
export const PROJECT_UX = "70000000-0000-4000-8000-000000000002";
export const CONNECTION_UX = "70000000-0000-4000-8000-000000000003";
export const SNAPSHOT_UX = "70000000-0000-4000-8000-000000000004";
export const SNAPSHOT_EMPTY = "70000000-0000-4000-8000-000000000005";
export const CANDIDATE = "70000000-0000-4000-8000-000000000006";
const PROJECT_PATH = `/api/v1/organizations/${ORG_UX}/projects/${PROJECT_UX}`;

type Reply = [number, unknown];
interface Route {
  method: "GET" | "POST";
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
        200,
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
  if (!url.pathname.startsWith(PROJECT_PATH)) return false;
  const route = routes.find((r) => r.method === req.method && r.path.test(url.pathname));
  const body = req.method === "POST" ? await readJson(req) : {};
  const mode = ux07.mode;
  await new Promise((ok) => setTimeout(ok, DELAY[mode]));
  const [status, reply]: Reply = !route
    ? [404, { detail: "not_found" }]
    : mode === "refuse"
      ? route.refuse
      : route.ok(url, body);
  res.writeHead(status, { "content-type": "application/json" }).end(JSON.stringify(reply));
  return true;
}
