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
import { PHRASES } from "../components/ui/phrases";
import { serverError } from "../components/ui/errors";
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
  expect(text("dialog-purpose")).toBe("Validation");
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
    // FTF-UX07 (N1): the shared access text's next step.
    [403, "role_not_authorized", "Ask an administrator for access."],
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
  for (const over of [{ dataset_id: null }, { content_sha256: null }, { record_count: null }]) {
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

// ---- pre-review round 1 (P3) ------------------------------------------------------------------
const latinOutsideBdi = (el: HTMLElement) => {
  const clone = el.cloneNode(true) as HTMLElement;
  clone.querySelectorAll("bdi, style").forEach((b) => b.remove());
  return (clone.textContent?.match(/[A-Za-z]{3,}/g) ?? []).filter((w) => w !== "Argilla");
};

test("R1 ar: purposes read as Arabic labels in the select, the dialog and the list; no Latin word outside user data", async () => {
  install(
    base("workspace_admin", [
      exportRow(EXPORT_DONE, "completed"),
      exportRow(EXPORT_FAILED, "failed", { target_purpose: "candidate_development" }),
    ]),
  );
  mount("ar");
  await settled();
  await waitFor(() => expect(screen.getByTestId("export-form")).toBeTruthy());
  const options = Array.from(
    (screen.getByTestId("export-purpose") as HTMLSelectElement).options,
  ).map((o) => [o.value, o.textContent]);
  expect(options).toEqual([
    ["training", "التدريب"],
    ["validation", "التحقق"],
    ["candidate_development", "تطوير المرشحين"],
  ]);
  expect(latinOutsideBdi(screen.getByTestId("section-export"))).toEqual([]);
  expect(text(`export-target-${EXPORT_DONE}`)).toBe("التدريب");
  expect(text(`export-target-${EXPORT_FAILED}`)).toBe("تطوير المرشحين");
  expect(text(`export-status-${EXPORT_FAILED}`)).not.toBe("");
  fireEvent.change(screen.getByTestId("export-name"), { target: { value: "x" } });
  fireEvent.click(screen.getByTestId("export-open"));
  await waitFor(() => expect(screen.getByTestId("export-confirm")).toBeTruthy());
  expect(text("dialog-purpose")).toBe("التدريب");
});

test("R1 a failed export in the list shows the localized reason beside its code", async () => {
  install(base("ml_engineer", [exportRow(EXPORT_FAILED, "failed")]));
  mount();
  await settled();
  const cell = screen.getByTestId(`export-status-${EXPORT_FAILED}`);
  expect(cell.querySelector('[data-status="failed"]')).not.toBeNull();
  expect(cell.textContent).toContain("No record has been accepted yet.");
  expect(cell.textContent).toContain("(no_approved_records)");
});

test("R2 a pending export in the list reads Queued, never Completed (incomplete stays pending)", async () => {
  install(base("ml_engineer", [exportRow(EXPORT_DONE, "pending")]));
  mount();
  await settled();
  const cell = screen.getByTestId(`export-status-${EXPORT_DONE}`);
  expect(cell.querySelector('[data-status="queued"]')).not.toBeNull();
  expect(cell.querySelector('[data-status="completed"]')).toBeNull();
  expect(cell.textContent).not.toContain("Completed");
  expect(screen.queryByTestId(`export-result-${EXPORT_DONE}`)).toBeNull();
});

test("R3 a 503 or 409 carrying ANOTHER queue's export row is no verdict: unbound, and Resume keeps the key", async () => {
  for (const [status, detail] of [
    [503, "argilla_unavailable"],
    [409, "no_approved_records"],
  ] as const) {
    install(base(), [
      [
        status,
        {
          detail,
          export: exportRow(EXPORT_DONE, status === 503 ? "pending" : "failed", {
            queue_id: OTHER_QUEUE,
          }),
        },
      ],
      [201, { ...exportRow(EXPORT_DONE, "completed"), replayed: true }],
    ]);
    mount();
    await settled();
    await startExport();
    await waitFor(() => expect(screen.getByTestId("export-unbound")).toBeTruthy());
    expect(screen.queryByTestId("export-resumable")).toBeNull();
    expect(screen.queryByTestId("export-failed")).toBeNull();
    fireEvent.click(screen.getByTestId("export-resume"));
    await waitFor(() => expect(screen.getByTestId("export-done")).toBeTruthy());
    expect(posts()[1]!.key).toBe(posts()[0]!.key);
    cleanup();
  }
});

test("R4 a completed reply without its record count is not success", async () => {
  install(base(), [
    [201, { ...exportRow(EXPORT_DONE, "completed", { record_count: null }), replayed: false }],
  ]);
  mount();
  await settled();
  await startExport();
  await waitFor(() => expect(screen.getByTestId("export-unbound")).toBeTruthy());
  expect(screen.queryByTestId("export-done")).toBeNull();
});

test("R5 after Show more exports or a list Reload, focus is on the export heading (never <body>)", async () => {
  const mid = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
  const t: RouteTable = base("ml_engineer");
  for (let i = 0; i <= EXPORT_SCAN_PAGES + 1; i++)
    t[EXPORTS(i === 0 ? null : mid(i - 1))] = [
      200,
      { items: [exportRow(mid(i), "pending")], next_after: i <= EXPORT_SCAN_PAGES ? mid(i) : null },
    ];
  install(t);
  mount();
  await settled();
  const heading = within(screen.getByTestId("section-export")).getAllByRole("heading", {
    level: 2,
  })[0]!;
  screen.getByTestId("exports-more").focus();
  fireEvent.click(screen.getByTestId("exports-more"));
  await waitFor(() => expect(screen.queryByTestId("exports-partial")).toBeNull());
  expect(document.activeElement).toBe(heading);
  cleanup();
  install({ ...base("ml_engineer"), [EXPORTS()]: [500, { detail: "internal_error" }] });
  mount();
  await settled();
  await waitFor(() => expect(screen.getByTestId("exports-error")).toBeTruthy());
  // a Reload that fails again keeps focus on the heading too
  screen.getByTestId("exports-reload").focus();
  fireEvent.click(screen.getByTestId("exports-reload"));
  await waitFor(() => expect(gets(EXPORTS())).toBe(2));
  await waitFor(() => expect(screen.getByTestId("exports-error")).toBeTruthy());
  expect(document.activeElement).toBe(
    within(screen.getByTestId("section-export")).getAllByRole("heading", { level: 2 })[0],
  );
  routes[EXPORTS()] = [200, { items: [], next_after: null }];
  fireEvent.click(screen.getByTestId("exports-reload"));
  await waitFor(() => expect(screen.getByTestId("exports-none")).toBeTruthy());
  const h2 = within(screen.getByTestId("section-export")).getAllByRole("heading", { level: 2 })[0]!;
  expect(document.activeElement).toBe(h2);
});

test("P4-F4 an unknown code on export (4xx and 5xx; refused and listed): a 4xx is localized with the code once in its own <bdi>; a 5xx is the shared server text (FTF-LOOP-2-T-W2); never 'check your connection'", async () => {
  install(base(), [[422, { detail: "brand_new_export_refusal" }]]);
  mount("ar");
  await settled();
  await startExport();
  await waitFor(() => expect(screen.getByTestId("export-refused")).toBeTruthy());
  const all = text("export-refused") ?? "";
  expect(all).toContain("أعاد الخادم ردًّا لا تتعرّف عليه هذه الشاشة.");
  expect(all.split("brand_new_export_refusal").length - 1).toBe(1);
  expect(all).not.toContain(PHRASES.errorRecoveryStep.ar);
  const next = screen.getByTestId("export-refused-next");
  expect(next.querySelector("bdi")?.textContent).toBe("brand_new_export_refusal");
  cleanup();
  // FTF-LOOP-2-T-W2: a 5xx with an unmapped code is the shared server text and its one next step;
  // no code, no second next-step line, never "check your connection".
  install(base(), [[500, { detail: "brand_new_export_refusal" }]]);
  mount("ar");
  await settled();
  await startExport();
  await waitFor(() => expect(screen.getByTestId("export-refused")).toBeTruthy());
  const server = text("export-refused") ?? "";
  expect(server).toContain(serverError(500, "brand_new_export_refusal", "ar").message);
  expect(server.split(PHRASES.serverProblemNext.ar).length - 1).toBe(1);
  expect(server).not.toContain("brand_new_export_refusal");
  expect(server).not.toContain(PHRASES.errorRecoveryStep.ar);
  expect(screen.queryByTestId("export-refused-next")).toBeNull();
  expect(screen.getByTestId("export-refused").querySelector('[role="alert"]')).toBeTruthy();
  cleanup();
  install({ ...base("ml_engineer"), [EXPORTS()]: [422, { detail: "brand_new_list_failure" }] });
  mount("ar");
  await settled();
  const box = screen.getByTestId("exports-error");
  expect((box.textContent ?? "").split("brand_new_list_failure").length - 1).toBe(1);
  expect(box.textContent).not.toContain(PHRASES.errorRecoveryStep.ar);
  expect(screen.getByTestId("exports-error-ref").querySelector("bdi")?.textContent).toBe(
    "brand_new_list_failure",
  );
  cleanup();
  install({ ...base("ml_engineer"), [EXPORTS()]: [500, { detail: "brand_new_list_failure" }] });
  mount("ar");
  await settled();
  const listed = screen.getByTestId("exports-error").textContent ?? "";
  expect(listed).toContain(serverError(500, "brand_new_list_failure", "ar").message);
  expect(listed).not.toContain("brand_new_list_failure");
  expect(listed).not.toContain(PHRASES.errorRecoveryStep.ar);
  expect(screen.queryByTestId("exports-error-ref")).toBeNull();
});

test("P4 the result dataset's version reads 'version N' (localized), not 'vN'", async () => {
  install(base("ml_engineer", [exportRow(EXPORT_DONE, "completed")]));
  mount("ar");
  await settled();
  expect(text(`export-result-${EXPORT_DONE}`)).toContain("الإصدار");
  expect(text(`export-result-${EXPORT_DONE}`)).not.toMatch(/\(v\d/);
});

// ---- P3 certifier findings, carried into FTF-0520-P4 ------------------------------------------
test("P4-X1 a lost reply says the export may already have run, with the verify-state step; no NEW attempt until Resume or Discard", async () => {
  install(base(), [
    [-1, null],
    [201, { ...exportRow(EXPORT_DONE, "completed"), replayed: false }],
  ]);
  mount();
  await settled();
  await startExport();
  await waitFor(() => expect(screen.getByTestId("export-resumable")).toBeTruthy());
  const box = screen.getByTestId("export-resumable");
  expect(box.textContent).toContain("may already have run");
  expect(box.textContent).toContain(PHRASES.recoveryVerifyState.en);
  const open = screen.getByTestId("export-open") as HTMLButtonElement;
  expect(open.disabled).toBe(true);
  expect(
    document.getElementById(open.getAttribute("aria-describedby")!.split(" ").at(-1)!)?.textContent,
  ).toBe("Resume or discard the unfinished export first.");
  // Enter in the name field cannot start a new attempt either
  fireEvent.submit(screen.getByTestId("export-form"));
  expect(screen.queryByTestId("export-confirm")).toBeNull();
  // Discard ends the attempt explicitly; the next confirm is a NEW key
  fireEvent.click(screen.getByTestId("export-discard"));
  await waitFor(() => expect(screen.queryByTestId("export-resumable")).toBeNull());
  expect((screen.getByTestId("export-open") as HTMLButtonElement).disabled).toBe(false);
  await startExport();
  await waitFor(() => expect(screen.getByTestId("export-done")).toBeTruthy());
  expect(posts().length).toBe(2);
  expect(posts()[1]!.key).not.toBe(posts()[0]!.key);
});

test("P4-E7 a 2xx whose purpose is not the one sent is not success", async () => {
  install(base(), [
    [
      201,
      { ...exportRow(EXPORT_DONE, "completed", { target_purpose: "validation" }), replayed: false },
    ],
  ]);
  mount();
  await settled();
  await startExport("support-reviewed", "training");
  await waitFor(() => expect(screen.getByTestId("export-unbound")).toBeTruthy());
  expect(screen.queryByTestId("export-done")).toBeNull();
});

test("P4-E17 the name boundary: 200 code points accepted, 201 refused (emoji count once)", async () => {
  install(base());
  mount();
  await settled();
  await waitFor(() => expect(screen.getByTestId("export-form")).toBeTruthy());
  const open = () => screen.getByTestId("export-open") as HTMLButtonElement;
  for (const [value, ok] of [
    ["x".repeat(DATASET_NAME_MAX), true],
    ["x".repeat(DATASET_NAME_MAX + 1), false],
    ["😀".repeat(DATASET_NAME_MAX), true],
    ["😀".repeat(DATASET_NAME_MAX + 1), false],
  ] as const) {
    fireEvent.change(screen.getByTestId("export-name"), { target: { value } });
    expect(open().disabled, `${[...value].length} code points`).toBe(!ok);
  }
});

test("P4-E21 a failed export (409 with its row) after a POST shows the localized reason and next step", async () => {
  for (const locale of ["en", "ar"] as const) {
    install(base(), [
      [409, { detail: "no_approved_records", export: exportRow(EXPORT_FAILED, "failed") }],
    ]);
    mount(locale);
    await settled();
    await startExport();
    await waitFor(() => expect(screen.getByTestId("export-failed")).toBeTruthy());
    expect(text("export-failed"), locale).toContain(
      locale === "en" ? "No record has been accepted yet." : "لم يُقبل أي سجل بعد.",
    );
    expect(text("export-failed-next"), locale).toContain(
      locale === "en" ? "Accept at least one record" : "اقبل سجلًا واحدًا على الأقل",
    );
    cleanup();
  }
});

test("P4 severity 1: a pending export never says 'Nothing was changed'; the name error is in a live region; Enter opens the confirm", async () => {
  install(base(), [
    [503, { detail: "argilla_unavailable", export: exportRow(EXPORT_DONE, "pending") }],
  ]);
  mount();
  await settled();
  await startExport();
  await waitFor(() => expect(screen.getByTestId("export-resumable")).toBeTruthy());
  expect(text("export-resumable")).not.toContain("Nothing was changed");
  expect(text("export-resumable")).toContain("argilla_unavailable");
  cleanup();
  install(base());
  mount();
  await settled();
  await waitFor(() => expect(screen.getByTestId("export-form")).toBeTruthy());
  fireEvent.blur(screen.getByTestId("export-name"));
  expect(screen.getByTestId("export-name-error").parentElement?.getAttribute("aria-live")).toBe(
    "polite",
  );
  fireEvent.change(screen.getByTestId("export-name"), { target: { value: "via-enter" } });
  fireEvent.submit(screen.getByTestId("export-form"));
  await waitFor(() => expect(screen.getByTestId("export-confirm")).toBeTruthy());
  expect(posts().length).toBe(0);
});

test("P4-F4 an unknown code on a failed (409 + row) or pending (503 + row) export is shown once, in its own <bdi>", async () => {
  for (const [status, row, box] of [
    [409, exportRow(EXPORT_FAILED, "failed"), "export-failed"],
    [503, exportRow(EXPORT_DONE, "pending"), "export-resumable"],
  ] as const) {
    install(base(), [[status, { detail: "brand_new_code_x", export: row }]]);
    mount("ar");
    await settled();
    await startExport();
    await waitFor(() => expect(screen.getByTestId(box)).toBeTruthy());
    const el = screen.getByTestId(box);
    expect((el.textContent ?? "").split("brand_new_code_x").length - 1, box).toBe(1);
    const bdis = Array.from(el.querySelectorAll("bdi")).filter(
      (b) => b.textContent === "brand_new_code_x",
    );
    expect(bdis.length, box).toBe(1);
    expect(el.textContent, box).not.toContain("Nothing was changed");
    cleanup();
  }
});

test("P4-X1 an unbound reply gates new attempts too; Discard is offered; Discard (lost or unbound) moves focus to the export heading", async () => {
  const heading = () =>
    within(screen.getByTestId("section-export")).getAllByRole("heading", { level: 2 })[0]!;
  for (const [label, reply] of [
    ["lost", [-1, null]],
    [
      "unbound",
      [
        201,
        {
          ...exportRow(EXPORT_DONE, "completed", { target_dataset_name: "other" }),
          replayed: false,
        },
      ],
    ],
    ["code-less 504", [504, "gateway timeout"]],
  ] as Array<[string, [number, unknown]]>) {
    install(base(), [reply]);
    mount();
    await settled();
    await startExport();
    await waitFor(() =>
      expect(
        screen.queryByTestId("export-unbound") ?? screen.queryByTestId("export-resumable"),
      ).toBeTruthy(),
    );
    expect(screen.queryByTestId("export-refused"), label).toBeNull();
    const open = screen.getByTestId("export-open") as HTMLButtonElement;
    expect(open.disabled, label).toBe(true);
    expect(
      document.getElementById(open.getAttribute("aria-describedby")!.split(" ").at(-1)!)
        ?.textContent,
      label,
    ).toBe("Resume or discard the unfinished export first.");
    fireEvent.submit(screen.getByTestId("export-form"));
    expect(screen.queryByTestId("export-confirm"), label).toBeNull();
    const discard = screen.getByTestId("export-discard");
    discard.focus();
    fireEvent.click(discard);
    await waitFor(() => expect(screen.queryByTestId("export-discard")).toBeNull());
    expect(document.activeElement, label).toBe(heading());
    expect((screen.getByTestId("export-open") as HTMLButtonElement).disabled, label).toBe(false);
    expect(posts().length, label).toBe(1);
    cleanup();
  }
});

test("P4-G17 Resume after a code-less 5xx re-sends the SAME Idempotency-Key and body", async () => {
  install(base(), [
    [504, "gateway timeout"],
    [201, { ...exportRow(EXPORT_DONE, "completed"), replayed: true }],
  ]);
  mount();
  await settled();
  await startExport();
  await waitFor(() => expect(screen.getByTestId("export-resume")).toBeTruthy());
  fireEvent.click(screen.getByTestId("export-resume"));
  await waitFor(() => expect(screen.getByTestId("export-done")).toBeTruthy());
  expect(posts().length).toBe(2);
  expect(posts()[1]!.key).toBe(posts()[0]!.key);
  expect(posts()[1]!.body).toEqual(posts()[0]!.body);
});

// ---- FTF-H029-P0-F1 N1: a link to another journey keeps the language ---------------------------
test("N1 under ar the breadcrumb to the report, the export result and the done link carry lang=ar", async () => {
  const report = (dataset: string, tail: string) =>
    `/dataset-report?organizationId=${ORG}&projectId=${PROJECT}&datasetId=${dataset}${tail}`;
  for (const locale of ["ar", "en"] as const) {
    install(base("workspace_admin", [exportRow(EXPORT_DONE, "completed")]), [
      [201, { ...exportRow(EXPORT_DONE, "completed"), replayed: false }],
    ]);
    mount(locale);
    await settled();
    const tail = locale === "ar" ? "&lang=ar" : "";
    const crumbs = screen.getByRole("navigation").querySelectorAll("a");
    expect(
      [...crumbs].map((a) => a.getAttribute("href")),
      locale,
    ).toEqual(["/", report(DATASET, tail)]);
    expect(screen.getByTestId(`export-result-${EXPORT_DONE}`).getAttribute("href"), locale).toBe(
      report(RESULT_DATASET, tail),
    );
    await startExport();
    await waitFor(() => expect(screen.getByTestId("export-done-link")).toBeTruthy());
    expect(screen.getByTestId("export-done-link").getAttribute("href"), locale).toBe(
      report(RESULT_DATASET, tail),
    );
    cleanup();
  }
});
