// @vitest-environment jsdom
//
// FTF-0520-P3 -- export of approved records (the review screen's export section) against a
// route-table `fetch` shaped as review_export_routes serializes. Real-Argilla coverage is the
// P3 phase of tests/integration/test_ftf_0520_p2_ui_real_api.py; real Chromium is
// ftf_0520_p2_browser.spec.ts.
//
//   AC3  Argilla-backed export / provenance in the unified UI
//   IDEM one Idempotency-Key per confirmed attempt; pending / lost reply resumes with the SAME key
//   L17  pending, failed and refused are never shown as success; a 2xx must be THIS export
import { createElement } from "react";

import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import {
  DATASET_NAME_MAX,
  EXPORT_SCAN_PAGES,
} from "../components/dataset-factory/dataset_review_export_ui";
import { DatasetReview } from "../components/dataset-factory/dataset_review_ui";
import {
  API,
  DATASET,
  EXPORT_DONE,
  EXPORT_FAILED,
  ITEM_A,
  ITEMS,
  MY_ROLE,
  ORG,
  OTHER_QUEUE,
  PROJECT,
  QUEUE,
  RESULT_DATASET,
  URLS,
  exportRow,
  item,
  queue,
  type RouteTable,
} from "./support/ftf_0520_fixtures";

const EXPORTS = (after: string | null = null) =>
  `${URLS.exports(QUEUE)}${after ? `&after=${after}` : ""}`;
const CREATE = `/api/v1/organizations/${ORG}/projects/${PROJECT}/reviews/${QUEUE}/exports`;

interface Call {
  method: string;
  path: string;
  body: unknown;
  key: string | null;
}
let routes: RouteTable = {};
let postReplies: Array<[number, unknown]> = [];
const calls: Call[] = [];

function install(table: RouteTable, replies: Array<[number, unknown]> = []) {
  routes = table;
  postReplies = replies;
  calls.length = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit = {}) => {
      const path = String(url).slice(API.length);
      const method = init.method ?? "GET";
      const headers = new Headers(init.headers);
      calls.push({
        method,
        path,
        body: init.body ? JSON.parse(String(init.body)) : undefined,
        key: headers.get("Idempotency-Key"),
      });
      const hit = method === "POST" && path === CREATE ? postReplies.shift() : routes[path];
      if (hit === undefined)
        return new Response(JSON.stringify({ detail: "not_found" }), { status: 404 });
      if (hit[0] === -1) throw new TypeError("Failed to fetch");
      return new Response(JSON.stringify(hit[1]), { status: hit[0] });
    }),
  );
}
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function base(role = "workspace_admin", exports: unknown[] = []): RouteTable {
  return {
    [URLS.queues]: [200, { items: [queue(QUEUE, DATASET)], next_after: null }],
    [ITEMS(QUEUE)]: [200, { items: [item(ITEM_A, 0)], next_after_position: null }],
    [MY_ROLE]: [200, { role }],
    [EXPORTS()]: [200, { items: exports, next_after: null }],
  };
}
function mount(locale: "en" | "ar" = "en") {
  render(
    createElement(DatasetReview, {
      apiBaseUrl: API,
      organizationId: ORG,
      projectId: PROJECT,
      datasetId: DATASET,
      locale,
    }),
  );
}
const text = (id: string) => screen.getByTestId(id).textContent;
const posts = () => calls.filter((c) => c.method === "POST" && c.path === CREATE);
const gets = (p: string) => calls.filter((c) => c.method === "GET" && c.path === p).length;
async function settled() {
  await waitFor(() => {
    for (const id of ["queue-loading", "items-loading", "exports-loading", "export-pending"])
      expect(screen.queryByTestId(id)).toBeNull();
  });
}
async function startExport(name = "support-reviewed", purpose = "training") {
  await waitFor(() => expect(screen.getByTestId("export-form")).toBeTruthy());
  fireEvent.change(screen.getByTestId("export-purpose"), { target: { value: purpose } });
  fireEvent.change(screen.getByTestId("export-name"), { target: { value: name } });
  fireEvent.click(screen.getByTestId("export-open"));
  await waitFor(() => expect(screen.getByTestId("export-confirm")).toBeTruthy());
  fireEvent.click(screen.getByTestId("export-confirm"));
}

test("AC3 the queue's exports are listed with the server's status, counts, hashes and provenance", async () => {
  install(
    base("ml_engineer", [exportRow(EXPORT_DONE, "completed"), exportRow(EXPORT_FAILED, "failed")]),
  );
  mount();
  await settled();
  expect(text(`export-status-${EXPORT_DONE}`)).toContain("Completed");
  expect(text(`export-status-${EXPORT_FAILED}`)).toContain("no_approved_records");
  expect(
    screen
      .getByTestId(`export-changed-${EXPORT_DONE}`)
      .querySelector('[data-status="validation_required"]'),
  ).not.toBeNull();
  expect(screen.getByTestId(`export-result-${EXPORT_DONE}`).getAttribute("href")).toBe(
    `/dataset-report?organizationId=${ORG}&projectId=${PROJECT}&datasetId=${RESULT_DATASET}`,
  );
  // ml_engineer may read exports but never sees the export form (the route would refuse it)
  expect(screen.queryByTestId("export-form")).toBeNull();
});

test("AC3 an admin exports: confirm names the dataset and purpose; one key; exact body; success bound and the list re-read", async () => {
  install(base(), [
    [
      201,
      { ...exportRow(EXPORT_DONE, "completed", { target_purpose: "validation" }), replayed: false },
    ],
  ]);
  mount();
  await settled();
  await waitFor(() => expect(screen.getByTestId("export-form")).toBeTruthy());
  fireEvent.change(screen.getByTestId("export-purpose"), { target: { value: "validation" } });
  fireEvent.change(screen.getByTestId("export-name"), {
    target: { value: "  support-reviewed  " },
  });
  fireEvent.click(screen.getByTestId("export-open"));
  await waitFor(() => expect(screen.getByTestId("export-confirm")).toBeTruthy());
  expect(text("dialog-name")).toBe("support-reviewed");
  expect(text("dialog-purpose")).toBe("validation");
  fireEvent.click(screen.getByTestId("export-confirm"));
  await waitFor(() => expect(screen.getByTestId("export-done")).toBeTruthy());
  expect(posts().map((c) => c.body)).toEqual([
    { target_purpose: "validation", dataset_name: "support-reviewed" },
  ]);
  expect(posts()[0]!.key).toMatch(/^ftf0520-[0-9a-f]{32}$/);
  expect(text("export-done")).toContain("Export completed: 39 records in support-reviewed");
  expect(screen.getByTestId("export-done-link").getAttribute("href")).toContain(
    `datasetId=${RESULT_DATASET}`,
  );
  await waitFor(() => expect(gets(EXPORTS())).toBe(2));
});

test("IDEM a pending export (503 with the row) resumes with the SAME key and body; then completes", async () => {
  install(base(), [
    [503, { detail: "argilla_unavailable", export: exportRow(EXPORT_DONE, "pending") }],
    [200, { ...exportRow(EXPORT_DONE, "completed"), replayed: false }],
  ]);
  mount();
  await settled();
  await startExport();
  await waitFor(() => expect(screen.getByTestId("export-resumable")).toBeTruthy());
  expect(within(screen.getByTestId("export-resumable")).getByRole("alert").textContent).toContain(
    "The export is pending",
  );
  expect(screen.queryByTestId("export-done")).toBeNull();
  fireEvent.click(screen.getByTestId("export-resume"));
  await waitFor(() => expect(screen.getByTestId("export-done")).toBeTruthy());
  const [first, second] = posts();
  expect(second!.key).toBe(first!.key);
  expect(second!.body).toEqual(first!.body);
});

test("IDEM a lost reply keeps the attempt; Resume re-sends the same key and a replay is shown as such", async () => {
  install(base(), [
    [-1, null],
    [200, { ...exportRow(EXPORT_DONE, "completed"), replayed: true }],
  ]);
  mount();
  await settled();
  await startExport();
  await waitFor(() => expect(screen.getByTestId("export-resumable")).toBeTruthy());
  fireEvent.click(screen.getByTestId("export-resume"));
  await waitFor(() => expect(screen.getByTestId("export-done")).toBeTruthy());
  expect(text("export-done")).toContain("already completed");
  expect(posts()[1]!.key).toBe(posts()[0]!.key);
});

test("IDEM a NEW confirmed export uses a NEW key", async () => {
  install(base(), [
    [201, { ...exportRow(EXPORT_DONE, "completed"), replayed: false }],
    [
      201,
      {
        ...exportRow(EXPORT_FAILED, "completed", { target_dataset_name: "second" }),
        replayed: false,
      },
    ],
  ]);
  mount();
  await settled();
  await startExport();
  await waitFor(() => expect(screen.getByTestId("export-done")).toBeTruthy());
  await settled();
  await startExport("second");
  await waitFor(() => expect(posts().length).toBe(2));
  expect(posts()[1]!.key).not.toBe(posts()[0]!.key);
});

test("L17 a failed export (409 with the row) reads Failed with the reason and next step; no resume", async () => {
  install(base(), [
    [409, { detail: "no_approved_records", export: exportRow(EXPORT_FAILED, "failed") }],
  ]);
  mount();
  await settled();
  await startExport();
  await waitFor(() => expect(screen.getByTestId("export-failed")).toBeTruthy());
  expect(
    screen.getByTestId("export-failed").querySelector('[data-status="failed"]'),
  ).not.toBeNull();
  expect(text("export-failed")).toContain("(no_approved_records)");
  expect(text("export-failed-next")).toContain("Accept at least one record");
  expect(screen.queryByTestId("export-resume")).toBeNull();
});

test("L17 refusals before any export row: reason, code and next step; nothing claimed as done", async () => {
  for (const [status, code, next] of [
    [503, "argilla_not_configured", "bind an Argilla workspace"],
    [403, "role_not_authorized", "Ask an organization admin"],
    [409, "purpose_not_granted", "Choose a purpose the source connection grants"],
    [400, "target_purpose_refused", "Choose training, validation or candidate development"],
  ] as const) {
    install(base(), [[status, { detail: code }]]);
    mount();
    await settled();
    await startExport();
    await waitFor(() => expect(screen.getByTestId("export-refused")).toBeTruthy());
    expect(text("export-refused"), code).toContain(`(${code})`);
    expect(text("export-refused-next"), code).toContain(next);
    expect(screen.queryByTestId("export-done")).toBeNull();
    cleanup();
  }
});

test("L17 a 2xx that is not this export (other queue, other name, still pending) is not success", async () => {
  for (const reply of [
    exportRow(EXPORT_DONE, "completed", { queue_id: OTHER_QUEUE }),
    exportRow(EXPORT_DONE, "completed", { target_dataset_name: "someone-else" }),
    exportRow(EXPORT_DONE, "pending"),
    {},
  ]) {
    install(base(), [[201, reply]]);
    mount();
    await settled();
    await startExport();
    await waitFor(() => expect(screen.getByTestId("export-unbound")).toBeTruthy());
    expect(screen.queryByTestId("export-done")).toBeNull();
    cleanup();
  }
});

test("H5 the name is required and capped; the action is disabled with the reason; nothing sent", async () => {
  install(base());
  mount();
  await settled();
  await waitFor(() => expect(screen.getByTestId("export-form")).toBeTruthy());
  const open = screen.getByTestId("export-open") as HTMLButtonElement;
  expect(open.disabled).toBe(true);
  fireEvent.blur(screen.getByTestId("export-name"));
  expect(text("export-name-error")).toBe("Enter a name for the new dataset.");
  fireEvent.change(screen.getByTestId("export-name"), {
    target: { value: "x".repeat(DATASET_NAME_MAX + 1) },
  });
  expect(text("export-name-error")).toBe("The name must be at most 200 characters.");
  expect(screen.getByTestId("export-name").getAttribute("aria-invalid")).toBe("true");
  expect(open.disabled).toBe(true);
  expect(posts().length).toBe(0);
});

test("H3 Cancel in the confirm dialog sends nothing", async () => {
  install(base());
  mount();
  await settled();
  await waitFor(() => expect(screen.getByTestId("export-form")).toBeTruthy());
  fireEvent.change(screen.getByTestId("export-name"), { target: { value: "x" } });
  fireEvent.click(screen.getByTestId("export-open"));
  await waitFor(() => expect(screen.getByTestId("export-cancel")).toBeTruthy());
  fireEvent.click(screen.getByTestId("export-cancel"));
  await new Promise((r) => setTimeout(r, 10));
  expect(posts().length).toBe(0);
});

test("SCAN the export list follows its pages; capped is Partial; a failing page is an error", async () => {
  const mid = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
  const t: RouteTable = base("ml_engineer");
  for (let i = 0; i <= EXPORT_SCAN_PAGES; i++)
    t[EXPORTS(i === 0 ? null : mid(i - 1))] = [
      200,
      { items: [exportRow(mid(i), "pending")], next_after: mid(i) },
    ];
  install(t);
  mount();
  await settled();
  expect(text("exports-partial")).toContain(`Partial: the first ${EXPORT_SCAN_PAGES} exports`);
  expect(screen.queryByTestId("exports-none")).toBeNull();
  cleanup();
  install({
    ...base("ml_engineer"),
    [EXPORTS()]: [200, { items: [exportRow(mid(0), "pending")], next_after: mid(0) }],
    [EXPORTS(mid(0))]: [500, { detail: "internal_error" }],
  });
  mount();
  await settled();
  expect(screen.getByTestId("exports-error")).toBeTruthy();
  expect(screen.queryByTestId(`export-status-${mid(0)}`)).toBeNull();
});

test("an unreadable role hides the export form (fail closed); the list still shows", async () => {
  install({ ...base(), [MY_ROLE]: [404, { detail: "not_found" }] }, []);
  mount();
  await settled();
  await waitFor(() => expect(screen.getByTestId("admin-hidden")).toBeTruthy());
  expect(screen.queryByTestId("export-form")).toBeNull();
  expect(screen.getByTestId("exports-none")).toBeTruthy();
});

test("ar: the export section is Arabic and right-to-left", async () => {
  install(base());
  mount("ar");
  await settled();
  await waitFor(() => expect(screen.getByTestId("export-form")).toBeTruthy());
  const section = screen.getByTestId("section-export");
  expect(within(section).getAllByRole("heading", { level: 2 })[0]!.textContent).toBe(
    "تصدير السجلات المعتمدة",
  );
  expect(screen.getByTestId("dataset-review").getAttribute("dir")).toBe("rtl");
});

test("L17 a 'completed' export without its dataset or content hash is malformed, never listed as done", async () => {
  for (const over of [{ dataset_id: null }, { content_sha256: null }]) {
    install(base("ml_engineer", [exportRow(EXPORT_DONE, "completed", over)]));
    mount();
    await settled();
    expect(screen.getByTestId("exports-error")).toBeTruthy();
    expect(screen.queryByTestId(`export-status-${EXPORT_DONE}`)).toBeNull();
    cleanup();
  }
});

test("IDEM after a pending export, confirming a DIFFERENT export starts a new key (never reuses the pending one)", async () => {
  install(base(), [
    [503, { detail: "storage_unavailable", export: exportRow(EXPORT_DONE, "pending") }],
    [
      201,
      {
        ...exportRow(EXPORT_FAILED, "completed", { target_dataset_name: "other-name" }),
        replayed: false,
      },
    ],
  ]);
  mount();
  await settled();
  await startExport();
  await waitFor(() => expect(screen.getByTestId("export-resumable")).toBeTruthy());
  await settled();
  await startExport("other-name");
  await waitFor(() => expect(posts().length).toBe(2));
  expect(posts()[1]!.key).not.toBe(posts()[0]!.key);
  expect(posts()[1]!.body).toEqual({ target_purpose: "training", dataset_name: "other-name" });
});
