// @vitest-environment jsdom
//
// FTF-0520-P2 -- Dataset review screen (component/DOM level) against a route-table `fetch` whose
// bodies are shaped as review_queue_routes serializes them. Real-Argilla coverage is
// tests/integration/test_ftf_0520_p2_ui_real_api.py; real Chromium is ftf_0520_p2_browser.spec.ts.
//
//   AC3   Argilla-backed review in the unified UI: queue, records, accept / reject
//   CP1   masked text stays masked in the DOM (Control-plane addition 1)
//   CP2   a stale expected_version shows the conflict and reloads, never overwrites (addition 2)
//   CP4   every blocked state names what to do next (addition 4)
//   NEG2  no direct vendor-UI bypass
import { createElement } from "react";

import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import {
  DatasetReview,
  ITEM_SCAN_PAGES,
  QUEUE_SCAN_PAGES,
  RATIONALE_MAX,
} from "../components/dataset-factory/dataset_review_ui";
import { MR, REVIEW_ERRORS } from "../components/dataset-factory/strings_0520_review";
import { serverError } from "../components/ui/errors";
import { PHRASES } from "../components/ui/phrases";
import {
  API,
  DATASET,
  ITEM_A,
  ITEM_B,
  ITEM_C,
  ITEMS,
  ORG,
  OTHER_DATASET,
  OTHER_QUEUE,
  PROJECT,
  QUEUE,
  MY_ROLE,
  RECONCILE,
  RESPONSES,
  REVIEWS,
  SYNC,
  URLS,
  item,
  queue,
  responseRow,
  type RouteTable,
} from "./support/ftf_0520_fixtures";

interface Call {
  method: string;
  path: string;
  body: unknown;
}
let routes: RouteTable = {};
let posts: Record<string, Array<[number, unknown]>> = {};
const calls: Call[] = [];

/** GET answers from `routes`; each POST to a path answers with the next queued reply. */
function install(table: RouteTable, postReplies: Record<string, Array<[number, unknown]>> = {}) {
  routes = table;
  posts = postReplies;
  calls.length = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit = {}) => {
      const path = String(url).slice(API.length);
      const method = init.method ?? "GET";
      calls.push({ method, path, body: init.body ? JSON.parse(String(init.body)) : undefined });
      const hit = method === "POST" ? posts[path]?.shift() : routes[path];
      if (hit === undefined)
        return new Response(JSON.stringify({ detail: "not_found" }), { status: 404 });
      if (hit[0] === -1) throw new TypeError("Failed to fetch");
      return new Response(JSON.stringify(hit[1]), { status: hit[0] });
    }),
  );
}

const ITEM_ROWS = [
  item(ITEM_A, 0),
  item(ITEM_B, 1, { text: { masked: true, chars: 37 } }),
  item(ITEM_C, 2, { status: "drift", drift_reason: "record_changed" }),
];
function readyRoutes(items: unknown[] = ITEM_ROWS): RouteTable {
  return {
    [URLS.queues]: [
      200,
      { items: [queue(OTHER_QUEUE, OTHER_DATASET), queue(QUEUE, DATASET)], next_after: null },
    ],
    [ITEMS(QUEUE)]: [200, { items, next_after_position: null }],
  };
}
const noQueue = (): RouteTable => ({ [URLS.queues]: [200, { items: [], next_after: null }] });

function mount(locale: "en" | "ar" = "en") {
  return render(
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
const gets = (path: string) => calls.filter((c) => c.method === "GET" && c.path === path).length;
const postsTo = (path: string) => calls.filter((c) => c.method === "POST" && c.path === path);
async function settled() {
  await waitFor(() => {
    for (const id of ["queue-loading", "items-loading", "create-pending"])
      expect(screen.queryByTestId(id)).toBeNull();
  });
}

beforeEach(() => install(readyRoutes()));
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

// ---- queue -----------------------------------------------------------------------------------
test("AC3 the dataset's own queue is found and its records are read from the Factory API", async () => {
  mount();
  await settled();
  expect(text("queue-status")).toBe("Ready for review");
  expect(text("queue-records")).toBe("Records (count): 43");
  expect(gets(ITEMS(QUEUE))).toBe(1);
  expect(text(`item-text-${ITEM_A}`)).toContain("where is my order 0?");
  expect(calls.some((c) => c.path.includes(OTHER_QUEUE))).toBe(false);
});

test("AC3 not queued: the empty state's action queues the dataset (body names only the dataset)", async () => {
  install(noQueue(), { [REVIEWS]: [[201, queue(QUEUE, DATASET)]] });
  mount();
  await settled();
  expect(text("queue-none")).toContain("Not queued for review");
  routes[ITEMS(QUEUE)] = [200, { items: ITEM_ROWS, next_after_position: null }];
  fireEvent.click(screen.getByTestId("queue-create"));
  await waitFor(() => expect(text("queue-status")).toBe("Ready for review"));
  expect(postsTo(REVIEWS).map((c) => c.body)).toEqual([{ dataset_id: DATASET }]);
  await waitFor(() => expect(screen.getByTestId(`item-${ITEM_A}`)).toBeTruthy());
});

test("CP4 queue refused for setup reasons reads Blocked — reason, with the next step", async () => {
  for (const [status, code, next] of [
    [503, "argilla_not_configured", "bind an Argilla workspace"],
    [409, "quality_not_clear", "Resolve the blocking quality issues"],
    [409, "mapping_not_found", "Approve a field mapping"],
    [409, "sealed_purpose_refused", "Review a training, validation"],
  ] as const) {
    install(noQueue(), { [REVIEWS]: [[status, { detail: code }]] });
    mount();
    await settled();
    fireEvent.click(screen.getByTestId("queue-create"));
    await waitFor(() => expect(screen.getByTestId("create-refused")).toBeTruthy());
    const box = screen.getByTestId("create-refused");
    expect(box.getAttribute("data-kind"), code).toBe("blocked");
    expect(box.querySelector('[data-status="blocked"]'), code).not.toBeNull();
    expect(box.textContent, code).toContain(`(${code})`);
    expect(text("create-refused-next"), code).toContain(next);
    expect(screen.queryByTestId("queue-status")).toBeNull();
    cleanup();
  }
});

test("Law 17 an Argilla outage while queueing is an error (not blocked) and the stored state is re-read", async () => {
  install(noQueue(), { [REVIEWS]: [[503, { detail: "argilla_unavailable" }]] });
  mount();
  await settled();
  const before = gets(URLS.queues);
  routes[URLS.queues] = [
    200,
    { items: [queue(QUEUE, DATASET, { status: "building" })], next_after: null },
  ];
  fireEvent.click(screen.getByTestId("queue-create"));
  await waitFor(() => expect(gets(URLS.queues)).toBe(before + 1));
  await settled();
  expect(text("queue-status")).toContain("still being built in Argilla");
});

test("CP4 a queue left building offers Finish building, which replays the queue request", async () => {
  install(
    {
      [URLS.queues]: [
        200,
        { items: [queue(QUEUE, DATASET, { status: "building" })], next_after: null },
      ],
    },
    { [REVIEWS]: [[200, queue(QUEUE, DATASET, { replayed: true })]] },
  );
  mount();
  await settled();
  expect(text("queue-building-next")).toContain("Finish building");
  expect(screen.queryByTestId("section-items")).toBeNull();
  routes[ITEMS(QUEUE)] = [200, { items: ITEM_ROWS, next_after_position: null }];
  fireEvent.click(screen.getByTestId("queue-finish"));
  await waitFor(() => expect(text("queue-status")).toBe("Ready for review"));
  expect(postsTo(REVIEWS).length).toBe(1);
});

test("queue reply for another dataset or project is refused, nothing shown", async () => {
  install(noQueue(), { [REVIEWS]: [[201, queue(QUEUE, OTHER_DATASET)]] });
  mount();
  await settled();
  fireEvent.click(screen.getByTestId("queue-create"));
  await waitFor(() => expect(screen.getByTestId("create-error")).toBeTruthy());
  expect(screen.queryByTestId("queue-status")).toBeNull();
});

test("double activation of Queue for review sends ONE request", async () => {
  install(noQueue(), { [REVIEWS]: [[201, queue(QUEUE, DATASET)]] });
  mount();
  await settled();
  const button = screen.getByTestId("queue-create");
  fireEvent.click(button);
  fireEvent.click(button);
  await waitFor(() => expect(postsTo(REVIEWS).length).toBe(1));
});

test("SCAN queue list capped: Partial, never 'Not queued'; a mid-scan failure is an error", async () => {
  const mid = (n: number) => `00000000-0000-4000-8000-${String(n).padStart(12, "0")}`;
  const t: RouteTable = {};
  for (let i = 0; i < QUEUE_SCAN_PAGES; i++) {
    const url = i === 0 ? URLS.queues : `${URLS.queues}&after=${mid(i - 1)}`;
    t[url] = [200, { items: [queue(mid(i), OTHER_DATASET)], next_after: mid(i) }];
  }
  install(t);
  mount();
  await settled();
  expect(screen.queryByTestId("queue-none")).toBeNull();
  expect(text("queues-partial")).toContain(`Partial: the first ${QUEUE_SCAN_PAGES} review queues`);
  cleanup();
  install({
    [URLS.queues]: [200, { items: [queue(mid(0), OTHER_DATASET)], next_after: mid(0) }],
    [`${URLS.queues}&after=${mid(0)}`]: [500, { detail: "internal_error" }],
  });
  mount();
  await settled();
  expect(screen.getByTestId("queue-refused").getAttribute("data-kind")).toBe("error");
  expect(screen.queryByTestId("queue-none")).toBeNull();
});

// ---- items -----------------------------------------------------------------------------------
test("CP1 masked text stays masked in the DOM: only the fact and the length, no decision control", async () => {
  const secret = "CARD 4111 1111 1111 1111";
  install(readyRoutes([item(ITEM_B, 1, { text: { masked: true, chars: secret.length } })]));
  mount();
  await settled();
  expect(text(`item-masked-${ITEM_B}`)).toBe(`Hidden for your role (${secret.length} characters)`);
  const article = screen.getByTestId(`item-${ITEM_B}`);
  expect(article.textContent).not.toContain("4111");
  expect(article.querySelector("textarea, input, form")).toBeNull();
  expect(text(`item-masked-next-${ITEM_B}`)).toContain("Ask a workspace admin");
  // the whole document's text (what a copy of the page would carry) has no record text at all
  expect(document.body.textContent).not.toMatch(/where is my order/);
});

test("a masked value of any other shape is malformed, never rendered as text", async () => {
  install(readyRoutes([item(ITEM_B, 1, { text: { masked: true, chars: 5, text: "leak" } })]));
  mount();
  await settled();
  expect(screen.getByTestId("items-error")).toBeTruthy();
  expect(document.body.textContent).not.toContain("leak");
});

test("CP4 a drifted record reads Blocked with its reason and the next step; it cannot be decided", async () => {
  mount();
  await settled();
  const drift = screen.getByTestId(`item-drift-${ITEM_C}`);
  expect(drift.querySelector('[data-status="blocked"]')).not.toBeNull();
  expect(drift.textContent).toContain("record_changed");
  expect(drift.textContent).toContain("Ask an administrator to reconcile the queue");
  expect(screen.queryByTestId(`item-form-${ITEM_C}`)).toBeNull();
});

test("CP4 items refused: argilla_not_configured is Blocked with the next step; argilla_unavailable is an error", async () => {
  install({ ...readyRoutes(), [ITEMS(QUEUE)]: [503, { detail: "argilla_not_configured" }] });
  mount();
  await settled();
  expect(screen.getByTestId("items-refused").getAttribute("data-kind")).toBe("blocked");
  expect(text("items-refused-next")).toContain("bind an Argilla workspace");
  expect(screen.queryByTestId("items-none")).toBeNull();
  cleanup();
  install({ ...readyRoutes(), [ITEMS(QUEUE)]: [503, { detail: "argilla_unavailable" }] });
  mount();
  await settled();
  const box = screen.getByTestId("items-refused");
  expect(box.getAttribute("data-kind")).toBe("error");
  expect(within(box).getByRole("alert").textContent).toContain("Argilla did not answer");
  expect(text("items-refused-next")).toBe("Try again in a few minutes.");
});

test("SCAN items capped: Partial with Show more; a mid-scan failure is an error, never a shorter list", async () => {
  const t: RouteTable = { ...readyRoutes() };
  for (let i = 0; i < ITEM_SCAN_PAGES; i++)
    t[ITEMS(QUEUE, i === 0 ? null : i - 1)] = [
      200,
      { items: [item(`0000000${i}-0000-4000-8000-000000000000`, i)], next_after_position: i },
    ];
  install(t);
  mount();
  await settled();
  expect(text("items-partial")).toContain(`Partial: the first ${ITEM_SCAN_PAGES} records`);
  cleanup();
  install({
    ...readyRoutes(),
    [ITEMS(QUEUE)]: [200, { items: [item(ITEM_A, 0)], next_after_position: 0 }],
    [ITEMS(QUEUE, 0)]: [500, { detail: "internal_error" }],
  });
  mount();
  await settled();
  expect(screen.getByTestId("items-refused")).toBeTruthy();
  expect(screen.queryByTestId(`item-${ITEM_A}`)).toBeNull();
});

test("an empty queue reads 'No records in this queue' with what to do", async () => {
  install(readyRoutes([]));
  mount();
  await settled();
  expect(text("items-none")).toContain("No records in this queue");
});

// ---- responses -------------------------------------------------------------------------------
async function decide(id: string, decision: "accept" | "reject", rationale = "") {
  fireEvent.click(screen.getByTestId(`item-${decision}-${id}`));
  if (rationale)
    fireEvent.change(screen.getByTestId(`item-rationale-${id}`), { target: { value: rationale } });
  fireEvent.click(screen.getByTestId(`item-submit-${id}`));
}

test("AC3 accept with a rationale: exact body, expected_version 0, recorded only when bound, then reloaded", async () => {
  install(readyRoutes(), {
    [RESPONSES(QUEUE)]: [[201, responseRow("rec-0", "accept", "matches policy", 1)]],
  });
  mount();
  await settled();
  await decide(ITEM_A, "accept", "  matches policy  ");
  await waitFor(() => expect(screen.getByTestId(`item-recorded-${ITEM_A}`)).toBeTruthy());
  expect(postsTo(RESPONSES(QUEUE)).map((c) => c.body)).toEqual([
    { record_id: "rec-0", decision: "accept", expected_version: 0, rationale: "matches policy" },
  ]);
  expect(text(`item-recorded-${ITEM_A}`)).toBe("Decision recorded: Accept");
  await waitFor(() => expect(gets(ITEMS(QUEUE))).toBe(2));
});

test("changing a decision sends the stored row_version as expected_version", async () => {
  install(
    readyRoutes([
      item(ITEM_A, 0, { my_response: { decision: "accept", rationale: "", row_version: 3 } }),
    ]),
    { [RESPONSES(QUEUE)]: [[200, responseRow("rec-0", "reject", "", 4)]] },
  );
  mount();
  await settled();
  expect(text(`item-mine-${ITEM_A}`)).toBe("Your decision: Accept (version 3)");
  expect(screen.getByTestId(`item-submit-${ITEM_A}`).textContent).toBe("Change decision");
  await decide(ITEM_A, "reject");
  await waitFor(() => expect(screen.getByTestId(`item-recorded-${ITEM_A}`)).toBeTruthy());
  expect(postsTo(RESPONSES(QUEUE))[0]!.body).toEqual({
    record_id: "rec-0",
    decision: "reject",
    expected_version: 3,
  });
});

test("CP2 a stale expected_version shows the conflict and reloads the record; nothing is overwritten", async () => {
  install(readyRoutes(), { [RESPONSES(QUEUE)]: [[409, { detail: "review_version_conflict" }]] });
  mount();
  await settled();
  // someone else decided meanwhile: the reload shows the stored decision
  await decide(ITEM_A, "reject");
  routes[ITEMS(QUEUE)] = [
    200,
    {
      items: [
        item(ITEM_A, 0, { my_response: { decision: "accept", rationale: "", row_version: 1 } }),
      ],
      next_after_position: null,
    },
  ];
  await waitFor(() => expect(screen.getByTestId(`item-alert-${ITEM_A}`)).toBeTruthy());
  expect(screen.getByTestId(`item-alert-${ITEM_A}`).getAttribute("data-alert")).toBe("conflict");
  expect(
    within(screen.getByTestId(`item-alert-${ITEM_A}`)).getByRole("alert").textContent,
  ).toContain("changed since you loaded it");
  await waitFor(() =>
    expect(text(`item-mine-${ITEM_A}`)).toBe("Your decision: Accept (version 1)"),
  );
  expect(screen.queryByTestId(`item-recorded-${ITEM_A}`)).toBeNull();
  expect(postsTo(RESPONSES(QUEUE)).length).toBe(1);
});

test("Law 17 a 2xx that does not echo the decision sent is not shown as recorded", async () => {
  for (const reply of [
    responseRow("rec-0", "reject", "", 1),
    responseRow("rec-9", "accept", "", 1),
    responseRow("rec-0", "accept", "", 2),
    {},
  ]) {
    install(readyRoutes(), { [RESPONSES(QUEUE)]: [[201, reply]] });
    mount();
    await settled();
    await decide(ITEM_A, "accept");
    await waitFor(() => expect(screen.getByTestId(`item-alert-${ITEM_A}`)).toBeTruthy());
    expect(screen.getByTestId(`item-alert-${ITEM_A}`).getAttribute("data-alert")).toBe("unknown");
    expect(screen.queryByTestId(`item-recorded-${ITEM_A}`)).toBeNull();
    cleanup();
  }
});

test("Law 17 a lost reply is 'outcome unknown' and the records are re-read", async () => {
  install(readyRoutes(), { [RESPONSES(QUEUE)]: [[-1, null]] });
  mount();
  await settled();
  await decide(ITEM_A, "accept");
  await waitFor(() => expect(screen.getByTestId(`item-alert-${ITEM_A}`)).toBeTruthy());
  expect(text(`item-alert-${ITEM_A}`)).toContain("not known whether the decision was recorded");
  await waitFor(() => expect(gets(ITEMS(QUEUE))).toBe(2));
});

test("CP4 refused responses carry the reason, the code and the next step", async () => {
  for (const [status, code, next] of [
    [403, "reviewer_revoked", "restore your role"],
    [403, "reviewer_not_authorized", "Ask a workspace admin"],
    [409, "review_item_drift", "reconcile the queue"],
    [503, "argilla_unavailable", "Try again in a few minutes"],
  ] as const) {
    install(readyRoutes(), { [RESPONSES(QUEUE)]: [[status, { detail: code }]] });
    mount();
    await settled();
    await decide(ITEM_A, "accept");
    await waitFor(() => expect(screen.getByTestId(`item-alert-${ITEM_A}`)).toBeTruthy());
    const box = screen.getByTestId(`item-alert-${ITEM_A}`);
    expect(box.textContent, code).toContain(`(${code})`);
    expect(box.textContent, code).toContain(next);
    cleanup();
  }
});

test("H5 prevention: no decision chosen or a rationale over the limit disables Record decision with the reason", async () => {
  mount();
  await settled();
  const submit = screen.getByTestId(`item-submit-${ITEM_A}`) as HTMLButtonElement;
  expect(submit.disabled).toBe(true);
  expect(
    within(screen.getByTestId(`item-form-${ITEM_A}`)).getByTestId("disabled-reason").textContent,
  ).toBe("Choose Accept or Reject.");
  fireEvent.click(screen.getByTestId(`item-accept-${ITEM_A}`));
  expect(submit.disabled).toBe(false);
  fireEvent.change(screen.getByTestId(`item-rationale-${ITEM_A}`), {
    target: { value: "x".repeat(RATIONALE_MAX + 1) },
  });
  expect(submit.disabled).toBe(true);
  expect(text(`item-rationale-error-${ITEM_A}`)).toBe(
    "The rationale must be at most 2000 characters.",
  );
  expect(screen.getByTestId(`item-rationale-${ITEM_A}`).getAttribute("aria-invalid")).toBe("true");
  fireEvent.submit(screen.getByTestId(`item-form-${ITEM_A}`));
  await new Promise((r) => setTimeout(r, 10));
  expect(postsTo(RESPONSES(QUEUE)).length).toBe(0);
});

test("double submit sends ONE response", async () => {
  install(readyRoutes(), { [RESPONSES(QUEUE)]: [[201, responseRow("rec-0", "accept", "", 1)]] });
  mount();
  await settled();
  fireEvent.click(screen.getByTestId(`item-accept-${ITEM_A}`));
  fireEvent.submit(screen.getByTestId(`item-form-${ITEM_A}`));
  fireEvent.submit(screen.getByTestId(`item-form-${ITEM_A}`));
  await waitFor(() => expect(screen.getByTestId(`item-recorded-${ITEM_A}`)).toBeTruthy());
  expect(postsTo(RESPONSES(QUEUE)).length).toBe(1);
});

// ---- cross-cutting ---------------------------------------------------------------------------
test("NEG2 no frame, embed or link to the Argilla UI; in-app links only", async () => {
  mount();
  await settled();
  const root = screen.getByTestId("dataset-review");
  expect(root.querySelector("iframe, frame, object, embed")).toBeNull();
  for (const a of Array.from(root.querySelectorAll("a")))
    expect((a.getAttribute("href") ?? "").startsWith("/")).toBe(true);
});

test("ar locale: rtl, Arabic headings and state words; record text isolated in <bdi>", async () => {
  mount("ar");
  await settled();
  const root = screen.getByTestId("dataset-review");
  expect(root.getAttribute("dir")).toBe("rtl");
  expect(root.getAttribute("lang")).toBe("ar");
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe(MR.title.ar);
  expect(screen.getByTestId(`item-text-${ITEM_A}`).querySelector("bdi")).not.toBeNull();
  expect(screen.getByTestId(`item-drift-${ITEM_C}`).textContent).toContain("محظور");
});

test("every string and every review error has en, ar and a next step in both", () => {
  for (const [k, m] of Object.entries(MR)) {
    expect(m.en.trim(), k).not.toBe("");
    expect(m.ar.trim(), k).not.toBe("");
  }
  for (const [k, m] of Object.entries(REVIEW_ERRORS)) {
    for (const f of ["en", "ar", "next_en", "next_ar"] as const)
      expect(m[f].trim(), `${k}.${f}`).not.toBe("");
  }
});

// ---- admin actions (Control-plane addition 3, FTF-0520-P2a my-role) ---------------------------
const adminRoutes = (role: unknown, status = 200): RouteTable => ({
  ...readyRoutes(),
  [MY_ROLE]: [status, role],
});

test("CP3 an admin role renders Reconcile and Sync; reconcile reports the drift count and reloads the records", async () => {
  install(adminRoutes({ role: "workspace_admin" }), {
    [RECONCILE(QUEUE)]: [
      [
        200,
        {
          queue_id: QUEUE,
          drift: [{ item_id: ITEM_C, record_id: "rec-2", reason: "record_changed" }],
        },
      ],
    ],
    [SYNC]: [
      [200, { scope_id: QUEUE, members: 4, removed: 1, revocations_completed: 0, revoked: 1 }],
    ],
  });
  mount();
  await settled();
  await waitFor(() => expect(screen.getByTestId("admin-reconcile")).toBeTruthy());
  fireEvent.click(screen.getByTestId("admin-reconcile"));
  await waitFor(() => expect(screen.getByTestId("admin-reconciled")).toBeTruthy());
  expect(text("admin-reconciled")).toBe("Reconciled: 1 records changed in Argilla.");
  expect(screen.getByTestId("admin-reconciled").getAttribute("role")).toBe("status");
  await waitFor(() => expect(gets(ITEMS(QUEUE))).toBe(2));
  fireEvent.click(screen.getByTestId("admin-sync"));
  await waitFor(() => expect(screen.getByTestId("sync-confirm")).toBeTruthy());
  fireEvent.click(screen.getByTestId("sync-confirm"));
  await waitFor(() => expect(screen.getByTestId("admin-synced")).toBeTruthy());
  expect(text("admin-synced")).toBe("Reviewers synced: members 4; removed 1; revoked 1");
  expect(postsTo(RECONCILE(QUEUE)).length).toBe(1);
  expect(postsTo(SYNC).length).toBe(1);
});

test("CP3 a role the API would refuse never sees the admin controls", async () => {
  for (const role of ["ml_engineer", "evaluator", "approver", "viewer"]) {
    install(adminRoutes({ role }));
    mount();
    await settled();
    await waitFor(() => expect(gets(MY_ROLE)).toBe(1));
    await new Promise((r) => setTimeout(r, 10));
    expect(screen.queryByTestId("section-admin"), role).toBeNull();
    expect(screen.queryByTestId("admin-reconcile"), role).toBeNull();
    cleanup();
  }
});

test("CP3 fail closed: a failed, refused or malformed role read hides the controls and says why", async () => {
  for (const [status, body] of [
    [404, { detail: "not_found" }],
    [-1, null],
    [200, { role: "superuser" }],
    [200, { role: "workspace_admin", members: [] }],
  ] as Array<[number, unknown]>) {
    install(adminRoutes(body, status));
    mount();
    await settled();
    await waitFor(() => expect(screen.getByTestId("admin-hidden")).toBeTruthy());
    expect(text("admin-hidden")).toContain("your role could not be read");
    expect(screen.queryByTestId("admin-reconcile")).toBeNull();
    cleanup();
  }
});

test("CP3 forced: an admin control the API still refuses shows the 403 with its reason and next step", async () => {
  install(adminRoutes({ role: "organization_admin" }), {
    [RECONCILE(QUEUE)]: [[403, { detail: "role_not_authorized" }]],
  });
  mount();
  await settled();
  await waitFor(() => expect(screen.getByTestId("admin-reconcile")).toBeTruthy());
  fireEvent.click(screen.getByTestId("admin-reconcile"));
  await waitFor(() => expect(screen.getByTestId("admin-refused")).toBeTruthy());
  const box = screen.getByTestId("admin-refused");
  expect(box.getAttribute("data-kind")).toBe("blocked");
  // FTF-UX07 B1 (Control plane 11:18Z): the shared access text is the whole message; the raw code is not repeated.
  expect(box.textContent).toContain("You do not have permission for this action.");
  expect(box.textContent).not.toContain("role_not_authorized");
  // FTF-UX07 (N1): the shared access text's next step (was this screen's own wording).
  expect(text("admin-refused-next")).toContain("Ask an administrator for access.");
});

test("CP3 an admin action whose answer is malformed is not shown as done", async () => {
  install(adminRoutes({ role: "organization_admin" }), {
    [RECONCILE(QUEUE)]: [[200, { queue_id: OTHER_QUEUE, drift: [] }]],
  });
  mount();
  await settled();
  await waitFor(() => expect(screen.getByTestId("admin-reconcile")).toBeTruthy());
  fireEvent.click(screen.getByTestId("admin-reconcile"));
  await waitFor(() => expect(screen.getByTestId("admin-error")).toBeTruthy());
  expect(screen.queryByTestId("admin-reconciled")).toBeNull();
});

// ---- FTF-0520-P4 (certifier severity-2 findings and pins) --------------------------------------
test("P4-F3 one label, one meaning: a retry that writes says so; a dismiss says Dismiss; a read says Reload", async () => {
  // a refused create offers a retry that POSTs again, labelled as a retry
  install(noQueue(), {
    [REVIEWS]: [
      [503, { detail: "argilla_unavailable" }],
      [503, { detail: "argilla_unavailable" }],
    ],
  });
  mount();
  await settled();
  fireEvent.click(screen.getByTestId("queue-create"));
  await waitFor(() => expect(screen.getByTestId("create-refused")).toBeTruthy());
  expect(text("create-refused-reload")).toBe(MR.retryCreate.en);
  fireEvent.click(screen.getByTestId("create-refused-reload"));
  await waitFor(() => expect(postsTo(REVIEWS).length).toBe(2));
  cleanup();
  // a refused admin action offers Dismiss, which sends nothing
  install(adminRoutes({ role: "organization_admin" }), {
    [RECONCILE(QUEUE)]: [[403, { detail: "role_not_authorized" }]],
  });
  mount();
  await settled();
  await waitFor(() => expect(screen.getByTestId("admin-reconcile")).toBeTruthy());
  fireEvent.click(screen.getByTestId("admin-reconcile"));
  await waitFor(() => expect(screen.getByTestId("admin-refused")).toBeTruthy());
  expect(text("admin-refused-reload")).toBe(MR.dismiss.en);
  fireEvent.click(screen.getByTestId("admin-refused-reload"));
  await waitFor(() => expect(screen.queryByTestId("admin-refused")).toBeNull());
  expect(postsTo(RECONCILE(QUEUE)).length).toBe(1);
  cleanup();
  // a failed read offers Reload, which only reads
  install({ ...readyRoutes(), [ITEMS(QUEUE)]: [503, { detail: "argilla_unavailable" }] });
  mount();
  await settled();
  await waitFor(() => expect(screen.getByTestId("items-refused")).toBeTruthy());
  expect(text("items-refused-reload")).toBe(MR.reload.en);
  fireEvent.click(screen.getByTestId("items-refused-reload"));
  await waitFor(() => expect(gets(ITEMS(QUEUE))).toBe(2));
  expect(calls.filter((c) => c.method === "POST").length).toBe(0);
});

test("P4-F4 an unknown code reads as a localized unexpected answer; the code once, in its own <bdi>; a fitting recovery", async () => {
  // FTF-LOOP-2-T-W2: the unknown-code wording is pinned on a non-5xx answer (422); a 5xx with an
  // unknown code is the shared server text with its own next step, and the code is not shown.
  for (const locale of ["en", "ar"] as const) {
    install({ ...readyRoutes(), [ITEMS(QUEUE)]: [422, { detail: "brand_new_failure" }] });
    mount(locale);
    await settled();
    await waitFor(() => expect(screen.getByTestId("items-refused")).toBeTruthy());
    const all = text("items-refused") ?? "";
    expect(all, locale).toContain(MR.unexpectedAnswer[locale]);
    expect(all.split("brand_new_failure").length - 1, locale).toBe(1);
    expect(all, locale).not.toContain(PHRASES.errorRecoveryStep[locale]);
    expect(all, locale).toContain(PHRASES.recoveryRejected[locale]);
    const next = screen.getByTestId("items-refused-next");
    expect(next.textContent, locale).toBe(`${MR.unexpectedNext[locale]} brand_new_failure`);
    expect(next.querySelector("bdi")?.textContent).toBe("brand_new_failure");
    cleanup();

    install({ ...readyRoutes(), [ITEMS(QUEUE)]: [500, { detail: "brand_new_failure" }] });
    mount(locale);
    await settled();
    await waitFor(() => expect(screen.getByTestId("items-refused")).toBeTruthy());
    const server = serverError(500, "brand_new_failure", locale);
    const box = screen.getByTestId("items-refused");
    expect(within(box).getByRole("alert").textContent, locale).toBe(
      `${MR.failedItems[locale]} ${server.message}`,
    );
    const all5 = box.textContent ?? "";
    expect(all5, locale).toContain(server.recoveryText);
    expect(all5, locale).not.toContain("brand_new_failure");
    expect(all5, locale).not.toContain(MR.unexpectedAnswer[locale]);
    expect(all5, locale).not.toContain(PHRASES.errorRecoveryStep[locale]);
    expect(screen.queryByTestId("items-refused-next")).toBeNull();
    cleanup();
  }
});

test("P4-F5 a refused decision with an unknown code still names the next step; the code once, in its own <bdi>", async () => {
  install(readyRoutes(), { [RESPONSES(QUEUE)]: [[400, { detail: "brand_new_refusal" }]] });
  mount();
  await settled();
  await decide(ITEM_A, "accept");
  await waitFor(() => expect(screen.getByTestId(`item-alert-${ITEM_A}`)).toBeTruthy());
  const box = screen.getByTestId(`item-alert-${ITEM_A}`);
  expect(box.textContent).toContain(MR.unexpectedAnswer.en);
  expect(box.textContent).toContain(MR.unexpectedDecisionNext.en);
  expect((box.textContent ?? "").split("brand_new_refusal").length - 1).toBe(1);
  expect(screen.getByTestId(`item-ref-${ITEM_A}`).tagName).toBe("BDI");
  expect(text(`item-ref-${ITEM_A}`)).toBe("brand_new_refusal");
});

test("P4-F6 Sync reviewers asks for confirmation first; Cancel sends nothing; Confirm sends once", async () => {
  install(adminRoutes({ role: "organization_admin" }), {
    [SYNC]: [[200, { members: 4, removed: 1, revocations_completed: 0, revoked: 1 }]],
  });
  mount();
  await settled();
  await waitFor(() => expect(screen.getByTestId("admin-sync")).toBeTruthy());
  fireEvent.click(screen.getByTestId("admin-sync"));
  await waitFor(() => expect(screen.getByTestId("sync-confirm")).toBeTruthy());
  expect(screen.getByRole("alertdialog")).toBeTruthy();
  expect(postsTo(SYNC).length).toBe(0);
  fireEvent.click(screen.getByTestId("sync-cancel"));
  await waitFor(() => expect(screen.queryByTestId("sync-confirm")).toBeNull());
  expect(postsTo(SYNC).length).toBe(0);
  fireEvent.click(screen.getByTestId("admin-sync"));
  await waitFor(() => expect(screen.getByTestId("sync-confirm")).toBeTruthy());
  fireEvent.click(screen.getByTestId("sync-confirm"));
  await waitFor(() => expect(screen.getByTestId("admin-synced")).toBeTruthy());
  expect(postsTo(SYNC).length).toBe(1);
});

test("P4-V24 a non-OK role reply hides the admin controls whatever its body says", async () => {
  for (const status of [403, 404, 500]) {
    install(adminRoutes({ role: "organization_admin" }, status));
    mount();
    await settled();
    await waitFor(() => expect(screen.getByTestId("admin-hidden")).toBeTruthy());
    expect(screen.queryByTestId("admin-reconcile"), String(status)).toBeNull();
    expect(screen.queryByTestId("admin-sync"), String(status)).toBeNull();
    cleanup();
  }
});

test("P4-F3 a failed admin action (network) offers Dismiss, which sends nothing", async () => {
  install(adminRoutes({ role: "organization_admin" }), { [RECONCILE(QUEUE)]: [[-1, null]] });
  mount();
  await settled();
  await waitFor(() => expect(screen.getByTestId("admin-reconcile")).toBeTruthy());
  fireEvent.click(screen.getByTestId("admin-reconcile"));
  await waitFor(() => expect(screen.getByTestId("admin-error")).toBeTruthy());
  expect(text("admin-error-reload")).toBe(MR.dismiss.en);
  fireEvent.click(screen.getByTestId("admin-error-reload"));
  await waitFor(() => expect(screen.queryByTestId("admin-error")).toBeNull());
  expect(postsTo(RECONCILE(QUEUE)).length).toBe(1);
});
