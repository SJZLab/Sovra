// @vitest-environment jsdom
//
// FTF-0520-P1 -- Dataset report (component/DOM level). Renders the real `DatasetReport` against a
// route-table `fetch` whose bodies are shaped as the live routes serialize them
// (tests/support/ftf_0520_fixtures.ts). Real-router coverage is the real-API job
// (tests/integration/test_ftf_0520_ui_real_api.py); real-Chromium coverage is
// ftf_0520_browser.spec.ts; the "/" path is ftf_wire_pages.spec.ts.
//
// Clause map (each test names the acceptance clause it proves):
//   AC1  actual counts, hashes, lineage, quality findings, purpose grants and split statistics
//   AC3  Argilla-backed review / provenance / export and canonical validation, in this one UI
//   NEG1 no hardcoded Ready / count / 0-leakage badge; incomplete validation stays pending after reload
//   NEG2 no direct vendor-UI bypass (no link to or frame of Argilla)
//   STATES loading / empty / blocked / error / success per section
import { createElement } from "react";

import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import {
  DatasetReport,
  grantFor,
  parseDataset,
  parseExportPage,
  parseManifest,
  parseQueuePage,
  EXPORT_SCAN_PAGES,
  QUEUE_SCAN_PAGES,
  SPLIT_SCAN_PAGES,
} from "../components/dataset-factory/dataset_report_ui";
import { M0520, REPORT_ERRORS } from "../components/dataset-factory/strings_0520";
import { serverError } from "../components/ui/errors";
import { PHRASES } from "../components/ui/phrases";
import {
  API,
  DATASET,
  EXPORT_DONE,
  EXPORT_FAILED,
  EXPORT_PENDING,
  MANIFEST,
  ORG,
  OTHER_DATASET,
  OTHER_MANIFEST,
  OTHER_QUEUE,
  PROJECT,
  QUEUE,
  RESULT_DATASET,
  URLS,
  dataset,
  exportRow,
  fullRoutes,
  manifestDetail,
  mapping,
  manifestSummary,
  pendingRoutes,
  queue,
  quality,
  sha,
  source,
  type RouteTable,
} from "./support/ftf_0520_fixtures";

let routes: RouteTable = {};
const calls: string[] = [];

function install(table: RouteTable) {
  routes = table;
  calls.length = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const path = String(url).slice(API.length);
      calls.push(path);
      const hit = routes[path];
      if (hit === undefined)
        return new Response(JSON.stringify({ detail: "not_found" }), { status: 404 });
      if (hit[0] === -1) throw new TypeError("Failed to fetch");
      return new Response(JSON.stringify(hit[1]), {
        status: hit[0],
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
}

function mount(locale: "en" | "ar" = "en", datasetId = DATASET) {
  return render(
    createElement(DatasetReport, {
      apiBaseUrl: API,
      organizationId: ORG,
      projectId: PROJECT,
      datasetId,
      locale,
    }),
  );
}

const text = (id: string) => screen.getByTestId(id).textContent;
const sectionEl = (key: string) => screen.getByTestId(`section-${key}`);
const settled = async () =>
  waitFor(() => {
    for (const id of [
      "dataset-loading",
      "lineage-loading",
      "quality-loading",
      "mapping-loading",
      "splits-loading",
      "review-loading",
    ])
      expect(screen.queryByTestId(id)).toBeNull();
  });

beforeEach(() => install(fullRoutes()));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

test("AC1 dataset facts: name, version, purpose, content hash and size are the server's", async () => {
  mount();
  await settled();
  expect(screen.getByTestId("dataset-name").textContent).toBe("support-conversations");
  expect(screen.getByTestId("dataset-version").textContent).toBe("3");
  expect(screen.getByTestId("dataset-purpose").textContent).toBe("training");
  expect(screen.getByTestId("dataset-sha").textContent).toBe(sha("1"));
  expect(screen.getByTestId("dataset-size").textContent).toBe("1,048,576");
  expect(screen.getByTestId("dataset-created-by").textContent).toBe("user-ml");
  expect(screen.getByTestId("report-dataset-label").textContent).toBe("support-conversations v3");
});

test("AC1 lineage: the upload session is read from the dataset, the source from the session", async () => {
  mount();
  await settled();
  expect(calls).toContain(URLS.upload);
  expect(calls).toContain(URLS.source);
  expect(calls.indexOf(URLS.upload)).toBeGreaterThan(calls.indexOf(URLS.dataset));
  expect(calls.indexOf(URLS.source)).toBeGreaterThan(calls.indexOf(URLS.upload));
  expect(screen.getByTestId("lineage-source").textContent).toBe("Support uploads");
  expect(screen.getByTestId("lineage-upload").textContent).toBe(
    "44444444-4444-4444-8444-444444444444",
  );
  expect(screen.getByTestId("lineage-declared-sha").textContent).toBe(sha("1"));
  expect(screen.getByTestId("lineage-purposes").textContent).toBe("training, validation");
  expect(screen.getByTestId("grant-state").textContent).toContain("Granted");
  expect(screen.getByTestId("grant-state").textContent).toContain("training");
});

test("AC1 purpose grant: a revoked source or a purpose no longer granted reads Blocked with the reason", async () => {
  install({
    ...fullRoutes(),
    [URLS.source]: [
      200,
      source({ connection_status: "revoked", revoked_at: "2026-11-25T00:00:00+00:00" }),
    ],
  });
  mount();
  await settled();
  const blocked = within(screen.getByTestId("grant-state")).getByText(/Blocked/);
  expect(blocked.closest("[data-status]")?.getAttribute("data-status")).toBe("blocked");
  expect(screen.getByTestId("grant-state").textContent).toContain(
    "the source connection is revoked",
  );
  cleanup();

  install({ ...fullRoutes(), [URLS.source]: [200, source({ allowed_purposes: ["validation"] })] });
  mount();
  await settled();
  expect(screen.getByTestId("grant-state").textContent).toContain(
    "this purpose is no longer granted on the source",
  );
  expect(screen.getByTestId("grant-state").textContent).not.toContain("Granted");
});

test("AC1 grantFor is the server's facts only: active + not revoked + purpose listed", () => {
  const d = parseDataset(dataset(), DATASET, PROJECT)!;
  const s = (over: Record<string, unknown>) => ({
    id: "x",
    display_name: "x",
    source_type: "upload",
    allowed_purposes: ["training"],
    connection_status: "active",
    revoked_at: null,
    ...over,
  });
  expect(grantFor(d, s({}))).toEqual({ granted: true });
  expect(grantFor(d, s({ connection_status: "revoked" }))).toEqual({
    granted: false,
    reason: "grantRevoked",
  });
  expect(grantFor(d, s({ revoked_at: "2026-01-01T00:00:00Z" }))).toEqual({
    granted: false,
    reason: "grantRevoked",
  });
  expect(grantFor(d, s({ allowed_purposes: [] }))).toEqual({
    granted: false,
    reason: "grantMissing",
  });
});

test("AC1 quality findings: counts, report hash, flags and residual risk are the server's; blocking reads Blocked", async () => {
  mount();
  await settled();
  expect(screen.getByTestId("quality-issues").textContent).toBe("7");
  expect(screen.getByTestId("quality-blocking").textContent).toBe("2");
  expect(screen.getByTestId("quality-warning").textContent).toBe("5");
  expect(screen.getByTestId("quality-sha").textContent).toBe(sha("2"));
  expect(screen.getByTestId("quality-seq").textContent).toBe("#2");
  expect(screen.getByTestId("quality-blocks-training").textContent).toBe("Yes");
  expect(screen.getByTestId("quality-detectors").textContent).toBe("exact_duplicate, pii_secret");
  expect(screen.getByTestId("quality-residual").textContent).toContain("Detectors can miss issues");
  const state = screen.getByTestId("quality-state");
  expect(state.textContent).toContain("Blocked — 2 blocking quality issues are open");
  const link = screen.getByTestId("link-issues") as HTMLAnchorElement;
  expect(link.getAttribute("href")).toBe(
    `/dataset-issues?organizationId=${ORG}&projectId=${PROJECT}&datasetId=${DATASET}`,
  );
});

test("AC1 quality: a clear report reads the plain clear sentence, never a Ready / Qualified badge", async () => {
  install({
    ...fullRoutes(),
    [URLS.quality]: [
      200,
      quality({
        issue_count: 0,
        blocking_count: 0,
        warning_count: 0,
        is_clean: true,
        blocks_split: false,
        blocks_training: false,
      }),
    ],
  });
  mount();
  await settled();
  const state = screen.getByTestId("quality-state");
  expect(state.textContent).toBe("No open issue blocks splitting or training.");
  expect(state.querySelector('[data-status="qualified"]')).toBeNull();
  expect(screen.getByTestId("quality-issues").textContent).toBe("0");
});

test("AC3 canonical validation: the NEWEST mapping version is shown with its hash and counts", async () => {
  mount();
  await settled();
  expect(screen.getByTestId("mapping-version").textContent).toBe("2");
  expect(screen.getByTestId("mapping-sha").textContent).toBe(sha("3"));
  expect(screen.getByTestId("mapping-counts").textContent).toBe("accepted: 41, rejected: 2");
  expect(
    screen.getByTestId("mapping-state").querySelector('[data-status="approved"]'),
  ).not.toBeNull();
  expect(screen.getByTestId("mapping-approved-by").textContent).toBe("user-admin");
});

test("AC3 canonical validation pages the mapping list to its end (after = last mapping_version)", async () => {
  const page2 = `${URLS.mappings}&after=1`;
  const base = fullRoutes();
  install({
    ...base,
    [URLS.mappings]: [
      200,
      { items: [(base[URLS.mappings]![1] as { items: unknown[] }).items[0]], next_after: 1 },
    ],
    [page2]: [
      200,
      { items: [(base[URLS.mappings]![1] as { items: unknown[] }).items[1]], next_after: null },
    ],
  });
  mount();
  await settled();
  expect(calls).toContain(page2);
  expect(screen.getByTestId("mapping-version").textContent).toBe("2");
});

test("AC1 split statistics: only manifests whose sources name THIS dataset; counts and hashes are the server's", async () => {
  mount();
  await settled();
  expect(calls).toContain(URLS.split(MANIFEST));
  expect(calls).toContain(URLS.split(OTHER_MANIFEST));
  expect(screen.getByTestId(`manifest-${MANIFEST}`)).toBeTruthy();
  expect(screen.queryByTestId(`manifest-${OTHER_MANIFEST}`)).toBeNull();
  expect(screen.getByTestId(`records-${MANIFEST}-train`).textContent).toBe("800");
  expect(screen.getByTestId(`records-${MANIFEST}-final_qualification`).textContent).toBe("50");
  expect(screen.getByTestId(`groups-${MANIFEST}-validation`).textContent).toBe("10");
  expect(screen.getByTestId(`manifest-sha-${MANIFEST}`).textContent).toBe(sha("7"));
  expect(screen.getByTestId(`manifest-frozen-${MANIFEST}`).textContent).toBe(sha("9"));
  expect(screen.getByTestId(`manifest-findings-${MANIFEST}`).textContent).toBe(
    "exact_hash/train_vs_final: 0, near_duplicate/train_vs_final: 1",
  );
  expect(screen.getByTestId(`manifest-not-run-${MANIFEST}`).textContent).toBe("semantic");
  expect(screen.getByTestId("splits-checked").textContent).toBe("Split manifests checked: 2");
});

test("AC1 split statistics: a held-out group count withheld from ml_engineer reads 'Hidden for your role', never 0", async () => {
  install({
    ...fullRoutes(),
    [URLS.split(MANIFEST)]: [200, manifestDetail(MANIFEST, DATASET, {}, false)],
  });
  mount();
  await settled();
  expect(screen.getByTestId(`groups-${MANIFEST}-final_qualification`).textContent).toBe(
    "Hidden for your role",
  );
});

test("NEG1 a proposed split reads Validation required; a rejected one Rejected; only locked reads Approved", async () => {
  install({
    ...fullRoutes(),
    [URLS.split(MANIFEST)]: [
      200,
      manifestDetail(MANIFEST, DATASET, {
        status: "proposed",
        frozen_manifest_sha256: null,
        locked_at: null,
      }),
    ],
  });
  mount();
  await settled();
  const st = screen.getByTestId(`manifest-state-${MANIFEST}`);
  expect(st.querySelector('[data-status="validation_required"]')).not.toBeNull();
  expect(st.querySelector('[data-status="approved"]')).toBeNull();
  expect(st.textContent).toContain("split proposed, not locked");
  expect(screen.getByTestId(`manifest-frozen-${MANIFEST}`).textContent).toBe("Not recorded");
});

test("AC3 review + export: this dataset's queue, its exports and their provenance are the server's", async () => {
  mount();
  await settled();
  expect(calls).toContain(URLS.exports(QUEUE));
  expect(calls).not.toContain(URLS.exports(OTHER_QUEUE));
  expect(screen.getByTestId("queue-status").textContent).toBe("Ready for review");
  expect(screen.getByTestId("queue-records").textContent).toBe("43");
  expect(screen.getByTestId("queue-snapshot").textContent).toBe(sha("c"));
  expect(screen.getByTestId(`export-status-${EXPORT_DONE}`).textContent).toContain("Completed");
  expect(screen.getByTestId(`export-status-${EXPORT_FAILED}`).textContent).toContain("Failed");
  expect(screen.getByTestId(`export-status-${EXPORT_FAILED}`).textContent).toContain(
    "no_approved_records",
  );
  expect(screen.getByTestId(`export-status-${EXPORT_PENDING}`).textContent).toContain("Queued");
  // source changed since export -> Validation required, never silently fine
  expect(
    screen
      .getByTestId(`export-changed-${EXPORT_DONE}`)
      .querySelector('[data-status="validation_required"]'),
  ).not.toBeNull();
  expect(screen.getByTestId(`export-changed-${EXPORT_FAILED}`).textContent).toBe("Not applicable");
  const result = screen.getByTestId(`export-result-${EXPORT_DONE}`) as HTMLAnchorElement;
  expect(result.getAttribute("href")).toBe(
    `/dataset-report?organizationId=${ORG}&projectId=${PROJECT}&datasetId=${RESULT_DATASET}`,
  );
  expect(result.textContent).toBe("Open its report (version 1)");
});

test("NEG2 the report never links to, frames or embeds the Argilla UI", async () => {
  mount();
  await settled();
  const root = screen.getByTestId("dataset-report");
  expect(root.querySelector("iframe, frame, object, embed")).toBeNull();
  for (const a of Array.from(root.querySelectorAll("a"))) {
    const href = a.getAttribute("href") ?? "";
    expect(href.startsWith("/"), `in-app link only: ${href}`).toBe(true);
    expect(href.toLowerCase()).not.toContain("argilla");
  }
});

test("NEG1 nothing recorded yet: every later step is pending / empty, and still pending after a reload", async () => {
  install(pendingRoutes());
  mount();
  await settled();
  const check = () => {
    expect(
      screen.getByTestId("quality-none").querySelector('[data-status="validation_required"]'),
    ).not.toBeNull();
    expect(
      screen.getByTestId("mapping-none").querySelector('[data-status="validation_required"]'),
    ).not.toBeNull();
    expect(screen.getByTestId("splits-none").textContent).toContain("Not split yet");
    expect(screen.getByTestId("review-none").textContent).toContain("Not queued for review");
    const root = screen.getByTestId("dataset-report");
    expect(
      root.querySelector(
        '[data-status="approved"], [data-status="qualified"], [data-status="production"]',
      ),
    ).toBeNull();
    expect(root.textContent).not.toMatch(/\bReady\b/);
  };
  check();
  const before = calls.length;
  fireEvent.click(screen.getByTestId("reload-all"));
  await waitFor(() => expect(calls.length).toBeGreaterThan(before));
  await settled();
  check();
});

test("STATES loading: every section shows its own busy text before the server answers", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(() => new Promise(() => {})),
  );
  mount();
  for (const id of [
    "dataset-loading",
    "lineage-loading",
    "quality-loading",
    "mapping-loading",
    "splits-loading",
    "review-loading",
  ]) {
    const el = screen.getByTestId(id);
    expect(el.getAttribute("role")).toBe("status");
    expect(el.getAttribute("aria-busy")).toBe("true");
  }
});

test("STATES error: a 403 on the dataset is a permission error with its code; other sections still load", async () => {
  install({ ...fullRoutes(), [URLS.dataset]: [403, { detail: "role_not_authorized" }] });
  mount();
  await settled();
  const alert = screen.getByTestId("dataset-error");
  expect(alert.getAttribute("role")).toBe("alert");
  expect(alert.textContent).toBe(
    // FTF-UX07 (N1): the shared access reason (was this screen's own wording).
    // FTF-UX07 B1 (Control plane 11:18Z): the raw code is no longer repeated after the shared text.
    "Could not load the dataset. You do not have permission for this action.",
  );
  expect(screen.getByTestId("dataset-error-recovery").textContent).toBeTruthy();
  expect(screen.getByTestId("lineage-waiting")).toBeTruthy();
  expect(calls).not.toContain(URLS.upload);
  expect(screen.getByTestId("quality-issues").textContent).toBe("7");
});

test("STATES error recovery: a 5xx then Reload shows the server's values (H9)", async () => {
  install({ ...fullRoutes(), [URLS.quality]: [500, { detail: "internal_error" }] });
  mount();
  await settled();
  expect(screen.getByTestId("quality-error").textContent).toContain("(internal_error)");
  routes[URLS.quality] = [200, quality()];
  fireEvent.click(screen.getByTestId("quality-error-reload"));
  await waitFor(() => expect(screen.getByTestId("quality-issues").textContent).toBe("7"));
});

test("STATES error: a network failure and an unknown code are shown, never an empty success", async () => {
  install({
    ...fullRoutes(),
    [URLS.splits]: [-1, null],
    [URLS.queues]: [409, { detail: "brand_new_code" }],
  });
  mount();
  await settled();
  expect(screen.getByTestId("splits-error").textContent).toMatch(/network/i);
  expect(screen.queryByTestId("splits-none")).toBeNull();
  expect(screen.getByTestId("review-error").textContent).toBe(
    "Could not load the review queue. The server gave an answer this screen does not recognise.",
  );
  expect(screen.getByTestId("review-error-ref").querySelector("bdi")?.textContent).toBe(
    "brand_new_code",
  );
  expect(screen.queryByTestId("review-none")).toBeNull();
});

test("STATES malformed / mismatched: a reply for another dataset or a bad hash is refused, nothing shown", async () => {
  install({
    ...fullRoutes(),
    [URLS.dataset]: [200, dataset({ id: OTHER_DATASET })],
    [URLS.quality]: [200, quality({ report_sha256: "not-a-hash" })],
  });
  mount();
  await settled();
  expect(screen.getByTestId("dataset-error").textContent).toContain("could not be read");
  expect(screen.queryByTestId("dataset-name")).toBeNull();
  expect(screen.getByTestId("quality-error")).toBeTruthy();
  expect(screen.queryByTestId("quality-issues")).toBeNull();
  expect(screen.getByTestId("splits-waiting")).toBeTruthy();
  cleanup();
  // a split detail answering for another manifest id is refused
  install({
    ...fullRoutes(),
    [URLS.split(MANIFEST)]: [200, manifestDetail(MANIFEST, DATASET, { id: OTHER_MANIFEST })],
  });
  mount();
  await settled();
  expect(screen.getByTestId("splits-error")).toBeTruthy();
  expect(screen.queryByTestId("splits-none")).toBeNull();
});

test("STATES lineage: an upload session of another project is refused as a lineage mismatch", async () => {
  install({
    ...fullRoutes(),
    [URLS.upload]: [
      200,
      { ...(fullRoutes()[URLS.upload]![1] as object), project_id: OTHER_DATASET },
    ],
  });
  mount();
  await settled();
  expect(screen.getByTestId("lineage-error").textContent).toContain(
    "does not belong to this dataset",
  );
  expect(calls).not.toContain(URLS.source);
});

test("parsers reject the shapes they must: queue of another project, export of another queue, bad role row", () => {
  expect(
    parseQueuePage(
      { items: [queue(QUEUE, DATASET, { project_id: ORG })], next_after: null },
      PROJECT,
    ),
  ).toBeNull();
  expect(
    parseQueuePage({ items: [queue(QUEUE, DATASET)], next_after: null }, PROJECT),
  ).not.toBeNull();
  expect(
    parseExportPage(
      { items: [exportRow(EXPORT_DONE, "completed", { queue_id: OTHER_QUEUE })] },
      QUEUE,
    ),
  ).toBeNull();
  expect(
    parseExportPage(
      { items: [exportRow(EXPORT_DONE, "completed", { record_count: -1 })], next_after: null },
      QUEUE,
    ),
  ).toBeNull();
  const bad = manifestDetail(MANIFEST, DATASET);
  (bad.roles[0] as Record<string, unknown>).record_count = "800";
  expect(parseManifest(bad, MANIFEST)).toBeNull();
  expect(parseManifest(manifestDetail(MANIFEST, DATASET), MANIFEST)).not.toBeNull();
});

test("identity: a late reply for the previous dataset never lands on the new one", async () => {
  let release: (() => void) | null = null;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const path = String(url).slice(API.length);
      if (path === URLS.dataset) {
        await new Promise<void>((r) => (release = r));
        return new Response(JSON.stringify(dataset()), { status: 200 });
      }
      return new Promise(() => {});
    }),
  );
  const view = mount();
  view.rerender(
    createElement(DatasetReport, {
      apiBaseUrl: API,
      organizationId: ORG,
      projectId: PROJECT,
      datasetId: OTHER_DATASET,
    }),
  );
  release!();
  await new Promise((r) => setTimeout(r, 20));
  expect(screen.queryByTestId("dataset-name")).toBeNull();
  expect(screen.getByTestId("dataset-loading")).toBeTruthy();
});

test("ar locale: rtl root, Arabic headings and state words, numbers localised", async () => {
  mount("ar");
  await settled();
  const root = screen.getByTestId("dataset-report");
  expect(root.getAttribute("dir")).toBe("rtl");
  expect(root.getAttribute("lang")).toBe("ar");
  expect(within(sectionEl("quality")).getByRole("heading", { level: 2 }).textContent).toBe(
    M0520.qualityHeading.ar,
  );
  expect(screen.getByTestId("quality-state").textContent).toContain("محظور");
  expect(screen.getByTestId("quality-issues").textContent).toBe(
    new Intl.NumberFormat("ar").format(7),
  );
});

test("every string and every error code has both en and ar text", () => {
  for (const [k, m] of Object.entries(M0520)) {
    expect(m.en.trim(), k).not.toBe("");
    expect(m.ar.trim(), k).not.toBe("");
    expect(m.ar, k).not.toBe(m.en);
  }
  for (const [k, m] of Object.entries(REPORT_ERRORS)) {
    expect(m.en.trim(), k).not.toBe("");
    expect(m.ar.trim(), k).not.toBe("");
  }
});

test("NEG1 only the route's own 'quality_report_not_found' means pending; a plain 404 is an error", async () => {
  install({ ...fullRoutes(), [URLS.quality]: [404, { detail: "not_found" }] });
  mount();
  await settled();
  expect(screen.queryByTestId("quality-none")).toBeNull();
  expect(screen.getByTestId("quality-error").textContent).toContain("(not_found)");
});

test("identity: within one dataset, an older reply that settles after a reload never overwrites it", async () => {
  const pending: Array<(r: Response) => void> = [];
  let datasetCalls = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const path = String(url).slice(API.length);
      if (path === URLS.dataset) {
        datasetCalls += 1;
        return new Promise<Response>((r) => pending.push(r));
      }
      return new Promise(() => {});
    }),
  );
  mount();
  await waitFor(() => expect(datasetCalls).toBe(1));
  fireEvent.click(screen.getByTestId("reload-all"));
  await waitFor(() => expect(datasetCalls).toBe(2));
  // the NEWER request answers first with the dataset, then the OLDER one with a failure
  pending[1]!(new Response(JSON.stringify(dataset()), { status: 200 }));
  await waitFor(() => expect(screen.getByTestId("dataset-name")).toBeTruthy());
  pending[0]!(new Response(JSON.stringify({ detail: "internal_error" }), { status: 500 }));
  await new Promise((r) => setTimeout(r, 20));
  expect(screen.queryByTestId("dataset-error")).toBeNull();
  expect(screen.getByTestId("dataset-name").textContent).toBe("support-conversations");
});

test("MALFORMED-200: a non-JSON 200, a {} 200 and a list with a null item are each one announced error", async () => {
  const base = fullRoutes();
  install(base);
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const path = String(url).slice(API.length);
      if (path === URLS.dataset) return new Response("<html>gateway</html>", { status: 200 });
      if (path === URLS.quality) return new Response("{}", { status: 200 });
      const hit = base[path];
      return new Response(JSON.stringify(hit ? hit[1] : { detail: "not_found" }), {
        status: hit ? hit[0] : 404,
      });
    }),
  );
  mount("ar");
  await settled();
  for (const id of ["dataset-error", "quality-error"]) {
    const el = screen.getByTestId(id);
    expect(el.getAttribute("role"), id).toBe("alert");
    expect(el.textContent, id).not.toMatch(/[A-Za-z]{3,}/);
    expect(screen.getByTestId(`${id}-recovery`).textContent, id).toBeTruthy();
  }
  expect(screen.queryByTestId("quality-none")).toBeNull();
  expect(screen.queryByTestId("review-none")).toBeNull();
  expect(screen.getByTestId("dataset-report")).toBeTruthy();
});

// ---- Control-plane ruling (2026-12-02): scans are complete or honest, never silently partial ----
const mid = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;

/** A split list of `pages` pages, one manifest each; the LAST page holds this dataset's manifest. */
function splitPages(pages: number, failAt: number | null = null): RouteTable {
  const t: RouteTable = { ...fullRoutes() };
  for (let i = 0; i < pages; i++) {
    const url = i === 0 ? URLS.splits : `${URLS.splits}&after=${mid(i - 1)}`;
    const id = i === pages - 1 ? MANIFEST : mid(i);
    t[url] =
      i === failAt
        ? [500, { detail: "internal_error" }]
        : [
            200,
            {
              items: [manifestSummary(id)],
              next_after: i === pages - 1 ? null : id === MANIFEST ? null : mid(i),
            },
          ];
    t[URLS.split(id)] = [200, manifestDetail(id, i === pages - 1 ? DATASET : OTHER_DATASET)];
  }
  return t;
}

test("SCAN splits exhausted: the report follows every page itself and finds the match on the last one", async () => {
  install(splitPages(SPLIT_SCAN_PAGES));
  mount();
  await settled();
  expect(screen.getByTestId(`manifest-${MANIFEST}`)).toBeTruthy();
  expect(text("splits-checked")).toBe(`Split manifests checked: ${SPLIT_SCAN_PAGES}`);
  expect(screen.queryByTestId("splits-partial")).toBeNull();
  expect(screen.queryByTestId("splits-more")).toBeNull();
});

test("SCAN splits capped: the cap reached reads Partial (first N scanned, more exist), never 'Not split yet'", async () => {
  install(splitPages(SPLIT_SCAN_PAGES + 1));
  mount();
  await settled();
  expect(screen.queryByTestId("splits-none")).toBeNull();
  expect(screen.queryByTestId(`manifest-${MANIFEST}`)).toBeNull();
  const partial = screen.getByTestId("splits-partial");
  expect(partial.textContent).toContain(
    `Partial: the first ${SPLIT_SCAN_PAGES} split manifests were scanned and more exist`,
  );
  expect(partial.querySelector('[data-status="validation_required"]')).not.toBeNull();
  // continuing scans the rest and the honest result replaces the partial state
  fireEvent.click(screen.getByTestId("splits-more"));
  await waitFor(() => expect(screen.getByTestId(`manifest-${MANIFEST}`)).toBeTruthy());
  expect(screen.queryByTestId("splits-partial")).toBeNull();
  expect(text("splits-checked")).toBe(`Split manifests checked: ${SPLIT_SCAN_PAGES + 1}`);
});

test("SCAN splits mid-scan failure: a failing page puts the section in error, never a shorter list", async () => {
  install(splitPages(3, 1));
  mount();
  await settled();
  expect(screen.getByTestId("splits-error").textContent).toContain("(internal_error)");
  expect(screen.queryByTestId("splits-none")).toBeNull();
  expect(screen.queryByTestId("splits-checked")).toBeNull();
  expect(screen.queryByTestId(`manifest-${mid(0)}`)).toBeNull();
});

/** A queue list of `pages` pages; the last page holds this dataset's queue. */
function queuePages(pages: number, failAt: number | null = null): RouteTable {
  const t: RouteTable = { ...fullRoutes() };
  for (let i = 0; i < pages; i++) {
    const url = i === 0 ? URLS.queues : `${URLS.queues}&after=${mid(i - 1)}`;
    const last = i === pages - 1;
    t[url] =
      i === failAt
        ? [503, { detail: "internal_error" }]
        : [
            200,
            {
              items: [last ? queue(QUEUE, DATASET) : queue(mid(i), OTHER_DATASET)],
              next_after: last ? null : mid(i),
            },
          ];
  }
  return t;
}

test("SCAN queues exhausted: the queue on the last page is found without any click", async () => {
  install(queuePages(QUEUE_SCAN_PAGES));
  mount();
  await settled();
  expect(text("queue-records")).toBe("43");
  expect(screen.queryByTestId("queues-partial")).toBeNull();
});

test("SCAN queues capped: Partial with the count scanned, never 'Not queued'", async () => {
  install(queuePages(QUEUE_SCAN_PAGES + 1));
  mount();
  await settled();
  expect(screen.queryByTestId("review-none")).toBeNull();
  expect(text("queues-partial")).toContain(
    `Partial: the first ${QUEUE_SCAN_PAGES} review queues were scanned without finding this dataset, and more exist`,
  );
  fireEvent.click(screen.getByTestId("queues-more"));
  await waitFor(() => expect(text("queue-records")).toBe("43"));
});

test("SCAN queues mid-scan failure: section error, never 'Not queued'", async () => {
  install(queuePages(3, 1));
  mount();
  await settled();
  expect(screen.getByTestId("review-error")).toBeTruthy();
  expect(screen.queryByTestId("review-none")).toBeNull();
});

test("SCAN exports: every export page is followed; a failing page is a section error", async () => {
  const page2 = `${URLS.exports(QUEUE)}&after=${EXPORT_DONE}`;
  install({
    ...fullRoutes(),
    [URLS.exports(QUEUE)]: [
      200,
      { items: [exportRow(EXPORT_DONE, "completed")], next_after: EXPORT_DONE },
    ],
    [page2]: [200, { items: [exportRow(EXPORT_FAILED, "failed")], next_after: null }],
  });
  mount();
  await settled();
  expect(screen.getByTestId(`export-status-${EXPORT_FAILED}`)).toBeTruthy();
  expect(screen.queryByTestId("exports-partial")).toBeNull();
  cleanup();
  install({
    ...fullRoutes(),
    [URLS.exports(QUEUE)]: [
      200,
      { items: [exportRow(EXPORT_DONE, "completed")], next_after: EXPORT_DONE },
    ],
    [page2]: [500, { detail: "internal_error" }],
  });
  mount();
  await settled();
  expect(screen.getByTestId("review-error")).toBeTruthy();
  expect(screen.queryByTestId(`export-status-${EXPORT_DONE}`)).toBeNull();
});

test("BLOCKED states name the next step (UX_STANDARD error rule)", async () => {
  install({
    ...fullRoutes(),
    [URLS.source]: [
      200,
      source({ connection_status: "revoked", revoked_at: "2026-11-25T00:00:00+00:00" }),
    ],
    [URLS.split(MANIFEST)]: [200, manifestDetail(MANIFEST, DATASET, { status: "proposed" })],
  });
  mount();
  await settled();
  expect(text("grant-next")).toContain("Ask an administrator to restore the source connection");
  expect(text("quality-next")).toBe(
    "Resolve or exclude the blocking issues, then reload this report.",
  );
  expect(text(`manifest-next-${MANIFEST}`)).toContain("locks or rejects the split");
  expect(text("exports-next")).toContain("export again");
  cleanup();
  install({ ...fullRoutes(), [URLS.source]: [200, source({ allowed_purposes: ["validation"] })] });
  mount();
  await settled();
  expect(text("grant-next")).toContain("Ask an administrator to grant this purpose");
});

test("SCAN exports capped: more export pages than the cap read Partial with the count shown", async () => {
  const t: RouteTable = { ...fullRoutes() };
  for (let i = 0; i <= EXPORT_SCAN_PAGES; i++) {
    const url = i === 0 ? URLS.exports(QUEUE) : `${URLS.exports(QUEUE)}&after=${mid(i - 1)}`;
    t[url] = [200, { items: [exportRow(mid(i), "pending")], next_after: mid(i) }];
  }
  install(t);
  mount();
  await settled();
  expect(text("exports-partial")).toContain(
    `Partial: the first ${EXPORT_SCAN_PAGES} exports are shown and more exist`,
  );
  expect(screen.getByTestId(`export-status-${mid(EXPORT_SCAN_PAGES - 1)}`)).toBeTruthy();
});

// ---- pre-review round 1 fixes ---------------------------------------------------------------

test("FIX1 no split or review verdict while the dataset itself is unreadable (404, held-out for this role)", async () => {
  for (const [status, detail] of [
    [404, "not_found"],
    [403, "role_not_authorized"],
  ] as const) {
    install({ ...fullRoutes(), [URLS.dataset]: [status, { detail }] });
    mount();
    await settled();
    expect(screen.getByTestId("splits-waiting").textContent).toBe(
      "Shown once the dataset has loaded.",
    );
    expect(screen.getByTestId("review-waiting").textContent).toBe(
      "Shown once the dataset has loaded.",
    );
    expect(screen.queryByTestId("splits-none")).toBeNull();
    expect(screen.queryByTestId("review-none")).toBeNull();
    expect(calls).not.toContain(URLS.splits);
    expect(calls).not.toContain(URLS.queues);
    cleanup();
  }
});

test("FIX1 a dataset that loads after a failed first read then gets its scans", async () => {
  install({ ...fullRoutes(), [URLS.dataset]: [500, { detail: "internal_error" }] });
  mount();
  await settled();
  expect(screen.getByTestId("splits-waiting")).toBeTruthy();
  routes[URLS.dataset] = [200, dataset()];
  fireEvent.click(screen.getByTestId("dataset-error-reload"));
  await waitFor(() => expect(screen.getByTestId(`manifest-${MANIFEST}`)).toBeTruthy());
  expect(text("queue-records")).toBe("43");
});

test("FIX2 a proposed mapping reads Validation required and still does after a reload; a rejected one reads Rejected", async () => {
  install({
    ...fullRoutes(),
    [URLS.mappings]: [
      200,
      {
        items: [
          mapping({
            status: "proposed",
            approved_by: null,
            approved_at: null,
            approved_purpose: null,
          }),
        ],
        next_after: null,
      },
    ],
  });
  mount();
  await settled();
  const pending = () => {
    const st = screen.getByTestId("mapping-state");
    expect(st.querySelector('[data-status="validation_required"]')).not.toBeNull();
    expect(st.querySelector('[data-status="approved"]')).toBeNull();
    expect(st.textContent).toContain("mapping not approved");
  };
  pending();
  fireEvent.click(screen.getByTestId("reload-all"));
  await settled();
  pending();
  cleanup();
  install({
    ...fullRoutes(),
    [URLS.mappings]: [200, { items: [mapping({ status: "rejected" })], next_after: null }],
  });
  mount();
  await settled();
  const st = screen.getByTestId("mapping-state");
  expect(st.querySelector('[data-status="rejected"]')).not.toBeNull();
  expect(st.querySelector('[data-status="approved"]')).toBeNull();
});

test("FIX2 a rejected split manifest reads Rejected, never Approved", async () => {
  install({
    ...fullRoutes(),
    [URLS.split(MANIFEST)]: [
      200,
      manifestDetail(MANIFEST, DATASET, {
        status: "rejected",
        frozen_manifest_sha256: null,
        locked_at: null,
      }),
    ],
  });
  mount();
  await settled();
  const st = screen.getByTestId(`manifest-state-${MANIFEST}`);
  expect(st.querySelector('[data-status="rejected"]')).not.toBeNull();
  expect(st.querySelector('[data-status="approved"]')).toBeNull();
});

test("FIX3 an export page with a null item or {} is one announced error, never 'No export yet'", async () => {
  for (const body of [{ items: [null], next_after: null }, {}]) {
    install({ ...fullRoutes(), [URLS.exports(QUEUE)]: [200, body] });
    mount();
    await settled();
    expect(screen.getByTestId("review-error").getAttribute("role")).toBe("alert");
    expect(screen.queryByTestId("exports-none")).toBeNull();
    expect(screen.queryByTestId("queue-facts")).toBeNull();
    cleanup();
  }
});

test("FIX3 an exports read that fails (403, network) is one announced error, never 'No export yet'", async () => {
  for (const reply of [
    [403, { detail: "role_not_authorized" }],
    [-1, null],
  ] as Array<[number, unknown]>) {
    install({ ...fullRoutes(), [URLS.exports(QUEUE)]: reply });
    mount();
    await settled();
    expect(screen.getByTestId("review-error").getAttribute("role")).toBe("alert");
    expect(screen.queryByTestId("exports-none")).toBeNull();
    cleanup();
  }
});

test("FIX3 a null item in the split list or the queue list is a section error, never skipped", async () => {
  install({
    ...fullRoutes(),
    [URLS.splits]: [200, { items: [manifestSummary(MANIFEST), null], next_after: null }],
    [URLS.queues]: [200, { items: [null, queue(QUEUE, DATASET)], next_after: null }],
  });
  mount();
  await settled();
  expect(screen.getByTestId("splits-error").getAttribute("role")).toBe("alert");
  expect(screen.queryByTestId(`manifest-${MANIFEST}`)).toBeNull();
  expect(screen.getByTestId("review-error").getAttribute("role")).toBe("alert");
  expect(screen.queryByTestId("queue-facts")).toBeNull();
});

test("H3 focus: Check more and a section Reload move focus to the section heading, not <body>", async () => {
  install({ ...fullRoutes(), [URLS.quality]: [500, { detail: "internal_error" }] });
  mount();
  await settled();
  fireEvent.click(screen.getByTestId("quality-error-reload"));
  expect(document.activeElement?.tagName).toBe("H2");
  expect(document.activeElement?.textContent).toBe("Quality findings");
});

// ---- pre-review round 2 fixes ---------------------------------------------------------------

test("FIX1 reload: scans still in flight when the dataset becomes unreadable never land a verdict", async () => {
  const held: Array<() => void> = [];
  let datasetReads = 0;
  const base = fullRoutes();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      const path = String(url).slice(API.length);
      calls.push(path);
      if (path === URLS.dataset) {
        datasetReads += 1;
        return datasetReads === 1
          ? new Response(JSON.stringify(dataset()), { status: 200 })
          : new Response(JSON.stringify({ detail: "not_found" }), { status: 404 });
      }
      if (path === URLS.splits || path === URLS.queues) {
        // hold the first scan page open until the dataset has been reloaded
        await new Promise<void>((r) => held.push(r));
        return new Response(JSON.stringify({ items: [], next_after: null }), { status: 200 });
      }
      const hit = base[path];
      return new Response(JSON.stringify(hit ? hit[1] : { detail: "not_found" }), {
        status: hit ? hit[0] : 404,
      });
    }),
  );
  mount();
  await waitFor(() => expect(held.length).toBe(2));
  fireEvent.click(screen.getByTestId("reload-all"));
  await waitFor(() => expect(screen.getByTestId("dataset-error")).toBeTruthy());
  for (const release of held) release();
  await new Promise((r) => setTimeout(r, 30));
  expect(screen.getByTestId("splits-waiting")).toBeTruthy();
  expect(screen.getByTestId("review-waiting")).toBeTruthy();
  expect(screen.queryByTestId("splits-none")).toBeNull();
  expect(screen.queryByTestId("review-none")).toBeNull();
});

test("FIX1 a dataset read that fails at the network starts no scan and gives no verdict", async () => {
  install({ ...fullRoutes(), [URLS.dataset]: [-1, null] });
  mount();
  await settled();
  expect(screen.getByTestId("dataset-error")).toBeTruthy();
  expect(screen.getByTestId("splits-waiting")).toBeTruthy();
  expect(screen.getByTestId("review-waiting")).toBeTruthy();
  expect(calls).not.toContain(URLS.splits);
  expect(calls).not.toContain(URLS.queues);
});

test("stated caps: 4 split pages, 5 queue pages, 5 export pages per pass", () => {
  expect([SPLIT_SCAN_PAGES, QUEUE_SCAN_PAGES, EXPORT_SCAN_PAGES]).toEqual([4, 5, 5]);
});

test("H3 focus: Check more moves focus to the section heading, not <body>", async () => {
  install(splitPages(SPLIT_SCAN_PAGES + 1));
  mount();
  await settled();
  fireEvent.click(screen.getByTestId("splits-more"));
  expect(document.activeElement?.tagName).toBe("H2");
  expect(document.activeElement?.textContent).toBe("Split statistics");
});

test("H7 the review section links to the review screen for this dataset (queued or not)", async () => {
  for (const table of [fullRoutes(), pendingRoutes()]) {
    install(table);
    mount();
    await settled();
    expect(screen.getByTestId("link-review").getAttribute("href")).toBe(
      `/dataset-review?organizationId=${ORG}&projectId=${PROJECT}&datasetId=${DATASET}`,
    );
    cleanup();
  }
});

// ---- FTF-0520-P4 (certifier severity-2 findings and pins) --------------------------------------
test("P4-R10 the mapping scan that reaches its page cap is an error, never the newest-so-far", async () => {
  const cap = 50;
  const t = fullRoutes();
  t[URLS.mappings] = [200, { items: [mapping({ mapping_version: 1 })], next_after: 1 }];
  for (let n = 1; n <= cap; n++)
    t[`${URLS.mappings}&after=${n}`] = [
      200,
      { items: [mapping({ mapping_version: n + 1 })], next_after: n + 1 },
    ];
  install(t);
  mount();
  await settled();
  expect(screen.getByTestId("mapping-error")).toBeTruthy();
  expect(screen.queryByTestId("mapping-version")).toBeNull();
  expect(text("mapping-error")).toContain("more mapping versions than this report reads");
});

test("P4-F4 an unknown error code reads as a localized unexpected answer; the code once, in its own <bdi>; a fitting recovery", async () => {
  // FTF-LOOP-2-T-W2: the unknown-code wording is pinned on a non-5xx answer (422); a 5xx with an
  // unknown code is the shared server text with its own next step, and the code is not shown.
  for (const locale of ["en", "ar"] as const) {
    install({ ...fullRoutes(), [URLS.quality]: [422, { detail: "brand_new_failure" }] });
    mount(locale);
    await settled();
    const box = screen.getByTestId("quality-error");
    const all = box.parentElement?.textContent ?? "";
    expect(box.textContent, locale).toContain(M0520.unexpectedAnswer[locale]);
    expect(all.split("brand_new_failure").length - 1, locale).toBe(1);
    expect(screen.getByTestId("quality-error-ref").querySelector("bdi")?.textContent).toBe(
      "brand_new_failure",
    );
    // the server did answer: never the "check your connection" recovery
    expect(all, locale).not.toContain(PHRASES.errorRecoveryStep[locale]);
    expect(all, locale).toContain(PHRASES.recoveryRejected[locale]);
    cleanup();

    install({ ...fullRoutes(), [URLS.quality]: [500, { detail: "brand_new_failure" }] });
    mount(locale);
    await settled();
    const server = serverError(500, "brand_new_failure", locale);
    const box5 = screen.getByTestId("quality-error");
    const all5 = box5.parentElement?.textContent ?? "";
    expect(box5.getAttribute("role"), locale).toBe("alert");
    expect(box5.textContent, locale).toBe(`${M0520.failedQuality[locale]} ${server.message}`);
    expect(screen.getByTestId("quality-error-recovery").textContent, locale).toBe(
      server.recoveryText,
    );
    expect(all5, locale).not.toContain("brand_new_failure");
    expect(screen.queryByTestId("quality-error-ref")).toBeNull();
    expect(all5, locale).not.toContain(PHRASES.errorRecoveryStep[locale]);
    cleanup();
  }
});

// ---- FTF-H029-P0-F1 N1: a link to another journey keeps the language ---------------------------
test("N1 under ar every link from the report to another journey carries lang=ar; under en none does", async () => {
  const q = (dataset: string) => `organizationId=${ORG}&projectId=${PROJECT}&datasetId=${dataset}`;
  for (const locale of ["ar", "en"] as const) {
    install(fullRoutes());
    mount(locale);
    await settled();
    const tail = locale === "ar" ? "&lang=ar" : "";
    const href = (id: string) => screen.getByTestId(id).getAttribute("href");
    expect(href("link-issues"), locale).toBe(`/dataset-issues?${q(DATASET)}${tail}`);
    expect(href("link-mapping"), locale).toBe(`/dataset-mapping?${q(DATASET)}${tail}`);
    expect(href("link-review"), locale).toBe(`/dataset-review?${q(DATASET)}${tail}`);
    expect(href(`export-result-${EXPORT_DONE}`), locale).toBe(
      `/dataset-report?${q(RESULT_DATASET)}${tail}`,
    );
    cleanup();
  }
});

test("(7) under ar the dataset and manifest versions read as a word, not a Latin v; English keeps v3", async () => {
  for (const locale of ["ar", "en"] as const) {
    cleanup();
    routes = fullRoutes();
    mount(locale);
    await waitFor(() => expect(screen.getByTestId(`manifest-${MANIFEST}`)).toBeTruthy());
    const heading = screen.getByTestId(`manifest-${MANIFEST}`).querySelector("h3")!.textContent!;
    const label = screen.getByTestId("report-dataset-label").textContent!;
    if (locale === "ar") {
      expect(heading).not.toMatch(/\bv\d|v[٠-٩]/);
      expect(heading).toContain("الإصدار");
      const name = screen.getByTestId(`manifest-${MANIFEST}`).getAttribute("aria-label")!;
      expect(name).toContain("الإصدار");
      expect(name).not.toMatch(/ v\d/);
      expect(label).toContain("الإصدار");
      expect(label).not.toMatch(/ v/);
    } else {
      expect(heading).toMatch(/ v\d/);
      expect(label).toMatch(/ v\d+$/);
    }
  }
});
