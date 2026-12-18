// @vitest-environment jsdom
//
// FTF-0520-P1 -- the real dataset report against the REAL read routers (datasets, upload sessions,
// dataset sources, quality, mappings, split manifests, review queues and exports) on PostgreSQL 16
// as sovra_app. Nothing about the server is mocked. The only test double is the transport wrapper,
// which adds the test principal header the routers' principal_resolver reads in place of the OIDC
// session cookie the product uses.
//
// Run by tests/integration/test_ftf_0520_ui_real_api.py (which seeds real rows through the real
// stores, passes their ids and database values in the environment, and afterwards checks that the
// report wrote nothing); not part of the default vitest include.
import { createElement } from "react";

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { DatasetReport } from "../../components/dataset-factory/dataset_report_ui";

const ENV = (globalThis as unknown as { process: { env: Record<string, string | undefined> } })
  .process.env;

function required(name: string): string {
  const value = ENV[name];
  if (!value)
    throw new Error(`${name} is required (run via tests/integration/test_ftf_0520_ui_real_api.py)`);
  return value;
}

interface Report {
  sha: string;
  issues: number;
  blocking: number;
  warnings: number;
}
interface Seeds {
  org: string;
  project: string;
  train: {
    id: string;
    name: string;
    version: number;
    sha: string;
    size: number;
    upload: string;
    report: Report;
    mapping: { version: number; sha: string; approvedBy: string };
  };
  manifest: {
    id: string;
    sha: string;
    roles: Record<string, { records: number; groups: number; sha: string }>;
  };
  held: string;
  pending: string;
  revoked: string;
  blocking: { id: string; report: Report };
  foreign: string;
}

const API_BASE = required("FTF_0520_UI_API_BASE");
const S = JSON.parse(required("FTF_0520_UI_SEEDS")) as Seeds;
const ADMIN = required("FTF_0520_UI_PRINCIPAL_ADMIN");
const ML = required("FTF_0520_UI_PRINCIPAL_ML");

let principal = ADMIN;
const methods: string[] = [];
const realFetch = globalThis.fetch;

beforeEach(() => {
  principal = ADMIN;
  methods.length = 0;
  vi.stubGlobal("fetch", async (url: string, init: RequestInit = {}) => {
    methods.push(init.method ?? "GET");
    const headers = new Headers(init.headers);
    headers.set("X-Test-Principal", principal);
    return realFetch(url, { ...init, headers });
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function mount(datasetId: string, org = S.org) {
  render(
    createElement(DatasetReport, {
      apiBaseUrl: API_BASE,
      organizationId: org,
      projectId: S.project,
      datasetId,
    }),
  );
}

const SETTLE = [
  "dataset-loading",
  "lineage-loading",
  "quality-loading",
  "mapping-loading",
  "splits-loading",
  "review-loading",
];
async function settled() {
  await waitFor(
    () => {
      for (const id of SETTLE) expect(screen.queryByTestId(id)).toBeNull();
    },
    { timeout: 60_000 },
  );
}
const text = (id: string) => screen.getByTestId(id).textContent;
const fmt = (n: number) => new Intl.NumberFormat("en").format(n);

test("R1 real: the database's counts, hashes, lineage, grant and split statistics are on screen", async () => {
  mount(S.train.id);
  await settled();
  expect(text("dataset-name")).toBe(S.train.name);
  expect(text("dataset-version")).toBe(fmt(S.train.version));
  expect(text("dataset-sha")).toBe(S.train.sha);
  expect(text("dataset-size")).toBe(fmt(S.train.size));
  expect(text("lineage-upload")).toBe(S.train.upload);
  expect(text("grant-state")).toContain("Granted");
  expect(text("quality-sha")).toBe(S.train.report.sha);
  expect(text("quality-issues")).toBe(fmt(S.train.report.issues));
  expect(text("quality-blocking")).toBe(fmt(S.train.report.blocking));
  // A split source's own approved mapping (FTF-0513-F1b), as the database holds it.
  expect(
    screen.getByTestId("mapping-state").querySelector('[data-status="approved"]'),
  ).not.toBeNull();
  expect(text("mapping-version")).toBe(fmt(S.train.mapping.version));
  expect(text("mapping-sha")).toBe(S.train.mapping.sha);
  expect(text("mapping-approved-by")).toBe(S.train.mapping.approvedBy);
  expect(text(`manifest-sha-${S.manifest.id}`)).toBe(S.manifest.sha);
  for (const [role, row] of Object.entries(S.manifest.roles)) {
    expect(text(`records-${S.manifest.id}-${role}`), role).toBe(fmt(row.records));
    expect(text(`groups-${S.manifest.id}-${role}`), role).toBe(fmt(row.groups));
  }
  expect(
    screen
      .getByTestId(`manifest-state-${S.manifest.id}`)
      .querySelector('[data-status="validation_required"]'),
  ).not.toBeNull();
  expect(screen.getByTestId("review-none")).toBeTruthy();
  expect(methods.every((m) => m === "GET")).toBe(true);
});

test("R2 real: no quality report recorded reads Validation required, and still after a reload", async () => {
  mount(S.pending);
  await settled();
  const pending = () =>
    expect(
      screen.getByTestId("quality-none").querySelector('[data-status="validation_required"]'),
    ).not.toBeNull();
  pending();
  fireEvent.click(screen.getByTestId("reload-all"));
  await settled();
  pending();
  expect(screen.getByTestId("splits-none")).toBeTruthy();
  expect(screen.getByTestId("mapping-none")).toBeTruthy();
});

test("R3 real: a revoked source connection reads Blocked with the reason", async () => {
  mount(S.revoked);
  await settled();
  expect(screen.getByTestId("grant-state").querySelector('[data-status="blocked"]')).not.toBeNull();
  expect(text("grant-state")).toContain("the source connection is revoked");
  expect(text("lineage-source-status")).toBe("revoked");
});

test("R4 real: blocking issues read Blocked with the database's blocking count", async () => {
  mount(S.blocking.id);
  await settled();
  expect(text("quality-blocking")).toBe(fmt(S.blocking.report.blocking));
  expect(text("quality-warning")).toBe(fmt(S.blocking.report.warnings));
  expect(text("quality-issues")).toBe(fmt(S.blocking.report.issues));
  expect(text("quality-sha")).toBe(S.blocking.report.sha);
  expect(text("quality-state")).toContain(
    `Blocked — ${fmt(S.blocking.report.blocking)} blocking quality issues are open`,
  );
});

test("R5 real: ml_engineer gets 404 for held-out data and a hidden held-out group count", async () => {
  principal = ML;
  mount(S.held);
  await settled();
  expect(text("dataset-error")).toContain("(not_found)");
  // the held-out dataset IS in the proposed split: an unreadable dataset gets no "not split" verdict
  expect(screen.getByTestId("splits-waiting")).toBeTruthy();
  expect(screen.queryByTestId("splits-none")).toBeNull();
  expect(screen.queryByTestId("review-none")).toBeNull();
  cleanup();
  mount(S.train.id);
  await settled();
  expect(text(`groups-${S.manifest.id}-final_qualification`)).toBe("Hidden for your role");
  expect(text(`records-${S.manifest.id}-final_qualification`)).toBe(
    fmt(S.manifest.roles.final_qualification!.records),
  );
});

test("R6 real: another organization's dataset is a 404 and nothing of it is shown", async () => {
  mount(S.foreign);
  await settled();
  expect(text("dataset-error")).toContain("(not_found)");
  expect(screen.queryByTestId("dataset-name")).toBeNull();
  expect(screen.getByTestId("quality-error")).toBeTruthy();
  expect(screen.queryByTestId("quality-issues")).toBeNull();
  expect(screen.getByTestId("splits-waiting")).toBeTruthy();
  expect(screen.getByTestId("review-waiting")).toBeTruthy();
});
