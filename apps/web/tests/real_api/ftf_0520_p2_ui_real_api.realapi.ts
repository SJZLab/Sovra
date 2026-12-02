// @vitest-environment jsdom
//
// FTF-0520-P2 -- the real dataset review screen against the REAL review-queue routes on the REAL
// argilla-server 2.8.0 (run by tests/integration/test_ftf_0520_p2_ui_real_api.py, which seeds
// the world, switches the phases and verifies the database and the Argilla server afterwards).
// Nothing about the server is mocked. The only test double is the transport wrapper, which adds
// the product's own session cookie (`sovra_session`) for the acting principal, as the browser does.
import { createElement } from "react";

import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { DatasetReview } from "../../components/dataset-factory/dataset_review_ui";

const ENV = (globalThis as unknown as { process: { env: Record<string, string | undefined> } })
  .process.env;
function required(name: string): string {
  const value = ENV[name];
  if (!value)
    throw new Error(
      `${name} is required (run via tests/integration/test_ftf_0520_p2_ui_real_api.py)`,
    );
  return value;
}

const API_BASE = required("FTF_0520_P2_API_BASE");
const S = JSON.parse(required("FTF_0520_P2_SEEDS")) as {
  org: string;
  project: string;
  dataset: string;
};
const COOKIE = {
  ml: required("FTF_0520_P2_COOKIE_ML"),
  admin: required("FTF_0520_P2_COOKIE_ADMIN"),
};
let who: keyof typeof COOKIE = "ml";
const realFetch = globalThis.fetch;
const reviews = `${API_BASE}/api/v1/organizations/${S.org}/projects/${S.project}/reviews`;

beforeEach(() => {
  who = "ml";
  vi.stubGlobal("fetch", async (url: string, init: RequestInit = {}) => {
    const headers = new Headers(init.headers);
    headers.set("Cookie", COOKIE[who]);
    return realFetch(url, { ...init, headers });
  });
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function mount() {
  render(
    createElement(DatasetReview, {
      apiBaseUrl: API_BASE,
      organizationId: S.org,
      projectId: S.project,
      datasetId: S.dataset,
    }),
  );
}
async function settled() {
  await waitFor(
    () => {
      for (const id of ["queue-loading", "items-loading", "create-pending"])
        expect(screen.queryByTestId(id)).toBeNull();
    },
    { timeout: 120_000 },
  );
}
/** The record articles in position order, with their item ids. */
function records(): Array<{ id: string; el: HTMLElement }> {
  return Array.from(document.querySelectorAll<HTMLElement>('article[data-testid^="item-"]')).map(
    (el) => ({ id: el.getAttribute("data-testid")!.slice("item-".length), el }),
  );
}

test("PA UA1 real: an ml_engineer queues the dataset; the records are read from Argilla", async () => {
  mount();
  await settled();
  expect(screen.getByTestId("queue-none")).toBeTruthy();
  fireEvent.click(screen.getByTestId("queue-create"));
  await waitFor(
    () => expect(screen.getByTestId("queue-status").textContent).toBe("Ready for review"),
    {
      timeout: 120_000,
    },
  );
  await settled();
  const list = records();
  expect(list.length).toBe(3);
  for (const r of list)
    expect(screen.getByTestId(`item-text-${r.id}`).textContent).toContain("ui0520p2");
});

test("PA UA2 real: accept with a rationale is recorded and shown as the stored decision", async () => {
  mount();
  await settled();
  const first = records()[0]!;
  fireEvent.click(screen.getByTestId(`item-accept-${first.id}`));
  fireEvent.change(screen.getByTestId(`item-rationale-${first.id}`), {
    target: { value: "matches the support policy" },
  });
  fireEvent.click(screen.getByTestId(`item-submit-${first.id}`));
  await waitFor(() => expect(screen.getByTestId(`item-recorded-${first.id}`)).toBeTruthy(), {
    timeout: 120_000,
  });
  await waitFor(() =>
    expect(screen.getByTestId(`item-mine-${first.id}`).textContent).toBe(
      "Your decision: Accept (version 1)",
    ),
  );
});

test("PA UA3 real: a decision changed elsewhere first -> the stale submit shows the conflict and reloads", async () => {
  mount();
  await settled();
  const second = records()[1]!;
  const recordId = /\(([^)]+)\)/.exec(
    within(second.el).getByRole("heading", { level: 3 }).textContent ?? "",
  )![1]!;
  // the same reviewer decides in another tab first
  const other = await fetch(`${reviews}/${await queueId()}/responses`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ record_id: recordId, decision: "reject", expected_version: 0 }),
  });
  expect(other.status).toBe(201);
  // this screen still holds version 0
  fireEvent.click(screen.getByTestId(`item-accept-${second.id}`));
  fireEvent.click(screen.getByTestId(`item-submit-${second.id}`));
  await waitFor(() => expect(screen.getByTestId(`item-alert-${second.id}`)).toBeTruthy(), {
    timeout: 120_000,
  });
  expect(screen.getByTestId(`item-alert-${second.id}`).getAttribute("data-alert")).toBe("conflict");
  await waitFor(() =>
    expect(screen.getByTestId(`item-mine-${second.id}`).textContent).toBe(
      "Your decision: Reject (version 1)",
    ),
  );
  expect(screen.queryByTestId(`item-recorded-${second.id}`)).toBeNull();
});

test("PA UA4 real: ml_engineer sees no admin controls; a workspace_admin reconciles against Argilla", async () => {
  mount();
  await settled();
  await new Promise((r) => setTimeout(r, 300));
  expect(screen.queryByTestId("section-admin")).toBeNull();
  cleanup();
  who = "admin";
  mount();
  await settled();
  await waitFor(() => expect(screen.getByTestId("admin-reconcile")).toBeTruthy(), {
    timeout: 60_000,
  });
  fireEvent.click(screen.getByTestId("admin-reconcile"));
  await waitFor(() => expect(screen.getByTestId("admin-reconciled")).toBeTruthy(), {
    timeout: 120_000,
  });
  expect(screen.getByTestId("admin-reconciled").textContent).toBe(
    "Reconciled: 0 records changed in Argilla.",
  );
});

test("PE UE1 real: a workspace_admin exports the approved record; the screen shows the completed export", async () => {
  who = "admin";
  mount();
  await settled();
  await waitFor(() => expect(screen.getByTestId("export-form")).toBeTruthy(), { timeout: 60_000 });
  await waitFor(() => expect(screen.getByTestId("exports-none")).toBeTruthy(), { timeout: 60_000 });
  fireEvent.change(screen.getByTestId("export-purpose"), { target: { value: "training" } });
  fireEvent.change(screen.getByTestId("export-name"), { target: { value: "ui0520p2-reviewed" } });
  fireEvent.click(screen.getByTestId("export-open"));
  await waitFor(() => expect(screen.getByTestId("export-confirm")).toBeTruthy());
  fireEvent.click(screen.getByTestId("export-confirm"));
  await waitFor(() => expect(screen.getByTestId("export-done")).toBeTruthy(), { timeout: 180_000 });
  expect(screen.getByTestId("export-done").textContent).toContain(
    "Export completed: 1 records in ui0520p2-reviewed",
  );
  expect(screen.getByTestId("export-done-link").getAttribute("href")).toContain("/dataset-report?");
  await waitFor(() =>
    expect(document.querySelector('[data-testid^="export-status-"]')?.textContent).toContain(
      "Completed",
    ),
  );
});

async function queueId(): Promise<string> {
  const listed = (await (await fetch(`${reviews}?limit=200`)).json()) as {
    items: Array<{ id: string; dataset_id: string }>;
  };
  return listed.items.find((q) => q.dataset_id === S.dataset)!.id;
}

test("PB UB1 real: confidential values are masked for ml_engineer, in the DOM too; an admin sees them", async () => {
  mount();
  await settled();
  for (const r of records()) {
    expect(screen.getByTestId(`item-masked-${r.id}`).textContent).toMatch(
      /^Hidden for your role \(\d+ characters\)$/,
    );
    expect(r.el.querySelector("textarea, input, form")).toBeNull();
  }
  // the record text (rows_n: "ui0520p2 question i" / "ui0520p2 answer i") is nowhere on the page;
  // the export's dataset NAME (ui0520p2-reviewed) is not record content
  expect(document.body.textContent).not.toMatch(/ui0520p2 (question|answer)/);
  cleanup();
  who = "admin";
  mount();
  await settled();
  for (const r of records())
    expect(screen.getByTestId(`item-text-${r.id}`).textContent).toContain("ui0520p2");
});

test("PC UC1 real: with no Argilla binding the records read is Blocked — argilla_not_configured, with the next step", async () => {
  mount();
  await settled();
  const box = screen.getByTestId("items-refused");
  expect(box.getAttribute("data-kind")).toBe("blocked");
  expect(box.textContent).toContain("(argilla_not_configured)");
  expect(screen.getByTestId("items-refused-next").textContent).toContain(
    "bind an Argilla workspace",
  );
  expect(records().length).toBe(0);
});
