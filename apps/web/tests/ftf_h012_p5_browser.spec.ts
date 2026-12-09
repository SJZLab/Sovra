// FTF-H012-P5 (UX_STANDARD.md section 4 / FINE_TUNING_FACTORY_RELEASE_1.md section 72.5): the viewport
// (1280/768/390/320), 200 % zoom, keyboard-only and automated-accessibility (axe, light AND dark)
// evidence for the FTF-0500A source form with its per-type source settings, in a REAL Chromium, in CI.
//
// The page mounts the real component from a client bundle (vite, in memory) and replaces `fetch`
// with a route table, so the loading, empty, populated, per-type settings (S3, PostgreSQL with a
// filter, REST, traces with the schema), validation, review, error, permission-denied and
// direct-upload states exist in a real layout engine. Each state is opened once per locale (en,
// ar/rtl) and colour scheme and every check family runs on that one page.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { chromium, type Browser, type Page } from "@playwright/test";
import { build } from "vite";
import { afterAll, beforeAll, describe, expect, test } from "vitest";

import type { Route } from "./browser/h012_p5_entry";
import {
  axeProblems,
  keyboardProblems,
  overflowProblems,
  regionScrollProblems,
  rtlProblems,
  type Locale,
  type Scheme,
} from "./browser/page_checks";
import { browserLaunchOptions } from "./support/browser_launch";

const TOKENS_CSS = readFileSync(resolve(__dirname, "../styles/tokens.css"), "utf8");
const AXE_SOURCE = readFileSync(resolve(__dirname, "../node_modules/axe-core/axe.min.js"), "utf8");
const ENTRY = resolve(__dirname, "browser/h012_p5_entry.tsx");

const API = "http://localhost:8000";
const ORG = "11111111-1111-1111-1111-111111111111";
const PROJECT = "33333333-3333-3333-3333-333333333333";
const SOURCES = `/api/v1/organizations/${ORG}/projects/${PROJECT}/dataset-sources`;
const PROPS = { apiBaseUrl: API, organizationId: ORG, projectId: PROJECT };

const EXISTING = {
  id: "44444444-4444-4444-4444-444444444444",
  organization_id: ORG,
  project_id: PROJECT,
  source_type: "database",
  display_name: "Support tickets",
  has_credential: true,
  has_connection_config: true,
  allowed_purposes: ["training"],
  security_classification: "confidential",
  connection_status: "active",
  last_validated_at: null,
  created_by: "user-1",
  created_at: "2026-12-01T00:00:00+00:00",
  updated_at: "2026-12-01T00:00:00+00:00",
  revoked_at: null,
};

type Step =
  { wait: number } | { click: string } | { select: [string, string] } | { fill: [string, string] };

interface UiState {
  id: string;
  routes: Route[];
  steps?: Step[];
  ready: string;
  loading?: boolean;
}

const LIST_EMPTY: Route = { method: "GET", path: SOURCES, body: [] };
const LIST_ONE: Route = { method: "GET", path: SOURCES, body: [EXISTING] };
const base = (type: string): Step[] => [
  { select: ["dataset-source-type-select", type] },
  { fill: ["dataset-source-display-name-input", "Support tickets"] },
  { click: "dataset-source-purpose-training" },
  { select: ["dataset-source-security-classification-select", "internal"] },
];
const s3: Step[] = [
  { fill: ["dataset-source-setting-s3_endpoint", "https://s3.example.com"] },
  { fill: ["dataset-source-setting-s3_region", "eu-west-1"] },
  { fill: ["dataset-source-setting-s3_bucket", "tickets-bucket"] },
  { fill: ["dataset-source-setting-s3_prefix", "exports/2026/"] },
  { fill: ["dataset-source-setting-s3_access_key_id", "AKIAEXAMPLE"] },
  { fill: ["dataset-source-setting-s3_secret_access_key", "secret"] },
];
const FORM = '[data-testid="dataset-source-form"]';

const STATES: UiState[] = [
  {
    id: "loading",
    routes: [{ method: "GET", path: SOURCES, pending: true }],
    ready: '[data-testid="dataset-source-form"]',
    loading: true,
  },
  { id: "empty, S3 settings", routes: [LIST_EMPTY], steps: base("s3"), ready: FORM },
  {
    id: "populated, PostgreSQL with a filter",
    routes: [LIST_ONE],
    steps: [
      ...base("database"),
      { fill: ["dataset-source-setting-db_columns", "id, subject"] },
      { fill: ["dataset-source-setting-db_key_column", "id"] },
      { click: "dataset-source-add-filter" },
    ],
    ready: '[data-testid="dataset-source-filter-0"]',
  },
  { id: "REST settings", routes: [LIST_EMPTY], steps: base("api"), ready: FORM },
  {
    id: "trace settings with the schema",
    routes: [LIST_EMPTY],
    steps: [
      ...base("agent_traces"),
      { fill: ["dataset-source-setting-rest_fields", "id, messages"] },
      { fill: ["dataset-source-setting-trace_time_field", "at"] },
    ],
    ready: '[data-testid="dataset-source-schema-messages"]',
  },
  {
    id: "validation summary",
    routes: [LIST_EMPTY],
    steps: [
      ...base("s3"),
      { fill: ["dataset-source-setting-s3_bucket", "Bad_Bucket"] },
      { click: "dataset-source-review-button" },
    ],
    ready: '[role="alert"][tabindex="-1"]',
  },
  {
    id: "review with settings",
    routes: [LIST_EMPTY],
    steps: [...base("s3"), ...s3, { click: "dataset-source-review-button" }],
    ready: '[data-testid="dataset-source-preview-settings"]',
  },
  {
    // The API's longest valid values, unbroken: the review wraps them (no sideways scroll).
    id: "review with the longest values",
    routes: [LIST_EMPTY],
    steps: [
      ...base("s3"),
      ...s3,
      { fill: ["dataset-source-setting-s3_endpoint", `https://${"s".repeat(60)}.example.com`] },
      { fill: ["dataset-source-setting-s3_bucket", "a".repeat(63)] },
      { fill: ["dataset-source-setting-s3_prefix", `exports/${"x".repeat(120)}/`] },
      { fill: ["dataset-source-display-name-input", "N".repeat(200)] },
      { click: "dataset-source-review-button" },
    ],
    ready: '[data-testid="dataset-source-preview-settings"]',
  },
  {
    id: "error on create",
    routes: [LIST_EMPTY, { method: "POST", path: SOURCES, status: 500, body: {} }],
    steps: [
      ...base("s3"),
      ...s3,
      { click: "dataset-source-review-button" },
      { click: "dataset-source-confirm-button" },
    ],
    ready: '[data-testid="dataset-source-create-error"]',
  },
  {
    id: "permission denied",
    routes: [
      { method: "GET", path: SOURCES, status: 403, body: { detail: "role_not_authorized" } },
    ],
    ready: '[data-testid="dataset-source-list-error"]',
  },
  {
    id: "direct upload",
    routes: [LIST_EMPTY],
    steps: base("upload"),
    ready: '[data-testid="dataset-source-upload-note"]',
  },
];

let browser: Browser;
let bundle = "";

beforeAll(async () => {
  const result = await build({
    configFile: false,
    mode: "production",
    oxc: { jsx: { runtime: "automatic", development: false } },
    logLevel: "silent",
    root: resolve(__dirname, "../../.."),
    define: { "process.env.NODE_ENV": JSON.stringify("production") },
    build: {
      write: false,
      minify: false,
      lib: { entry: ENTRY, name: "P5Bundle", formats: ["iife"], fileName: "p5" },
    },
  });
  const outputs = (Array.isArray(result) ? result : [result]).flatMap(
    (r) => ("output" in r ? r.output : []) as { type: string; code?: string }[],
  );
  bundle = outputs.find((o) => o.type === "chunk")?.code ?? "";
  expect(bundle.length, "the in-memory bundle must be built").toBeGreaterThan(1000);
  browser = await chromium.launch(browserLaunchOptions());
}, 120_000);

afterAll(async () => {
  await browser?.close();
});

async function openState(state: UiState, locale: Locale, scheme: Scheme): Promise<Page> {
  const page = await browser.newPage({
    colorScheme: scheme,
    viewport: { width: 1280, height: 900 },
  });
  const pageErrors: string[] = [];
  page.on("pageerror", (error) => pageErrors.push(String(error)));
  const dir = locale === "ar" ? "rtl" : "ltr";
  await page.setContent(
    `<!doctype html><html lang="${locale}" dir="${dir}"><head><meta charset="utf-8" />` +
      `<meta name="viewport" content="width=device-width, initial-scale=1" />` +
      `<title>FTF-H012-P5 evidence</title><style>${TOKENS_CSS}</style></head>` +
      `<body><main><div id="root"></div></main></body></html>`,
    { waitUntil: "load" },
  );
  await page.addScriptTag({ content: AXE_SOURCE });
  await page.addScriptTag({ content: bundle });
  await page.evaluate(
    ({ routes, props }) => {
      const p5 = (
        window as unknown as {
          P5: { stubFetch: (r: unknown) => void; mount: (p: unknown) => void };
        }
      ).P5;
      p5.stubFetch(routes);
      p5.mount(props);
    },
    { routes: state.routes, props: { ...PROPS, locale } },
  );
  await page.waitForSelector(FORM, { timeout: 10_000 });
  for (const step of state.steps ?? []) {
    if ("wait" in step) await page.waitForTimeout(step.wait);
    else if ("click" in step) await page.getByTestId(step.click).click();
    else if ("select" in step) await page.getByTestId(step.select[0]).selectOption(step.select[1]);
    else await page.getByTestId(step.fill[0]).fill(step.fill[1]);
  }
  try {
    await page.waitForSelector(state.ready, { state: "visible", timeout: 10_000 });
  } catch (error) {
    throw new Error(
      `state "${state.id}" never became ready: ${pageErrors.join(" | ") || String(error).slice(0, 200)}`,
    );
  }
  return page;
}

describe.concurrent(
  "[H012-P5-BROWSER] real-Chromium section 72.5 evidence for the source form",
  () => {
    for (const state of STATES) {
      for (const locale of ["en", "ar"] as Locale[]) {
        for (const scheme of ["light", "dark"] as Scheme[]) {
          test(`[${state.id}] ${locale} ${scheme}: axe, viewports, zoom, keyboard, focus indicator, rtl`, async () => {
            const page = await openState(state, locale, scheme);
            try {
              const problems: string[] = [];
              problems.push(...(await axeProblems(page)));
              problems.push(...(await rtlProblems(page, "dataset-source-selector", locale)));
              const keyboard = await keyboardProblems(page, false);
              problems.push(...keyboard.problems);
              problems.push(...(await overflowProblems(page)));
              problems.push(...(await regionScrollProblems(page)));
              expect(problems, problems.join("\n")).toEqual([]);
            } finally {
              await page.close();
            }
          }, 90_000);
        }
      }
    }
  },
);
