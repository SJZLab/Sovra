// FTF-0516-F1 -- real-Chromium UX_STANDARD.md §4 evidence for the dataset issue resolution screen,
// every state x en/ar x light/dark: axe (wcag2a..22aa) 0 violations; 1280/768/390/320 and 200 % zoom
// with 0 px page overflow; keyboard order with a visible focus outline, no trap; lang/dir and the
// computed direction; under ar no English outside server data (<bdi>).
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { chromium, type Browser, type Page } from "@playwright/test";
import { build } from "vite";
import { afterAll, beforeAll, describe, expect, test } from "vitest";

import { M0516 } from "../components/dataset-factory/strings_0516";
import type { Route } from "./browser/ftf_0516_f1_entry";
import {
  axeProblems,
  keyboardProblems,
  overflowProblems,
  type Locale,
  type Scheme,
} from "./browser/page_checks";
import { browserLaunchOptions } from "./support/browser_launch";

const TOKENS_CSS = readFileSync(resolve(__dirname, "../styles/tokens.css"), "utf8");
const AXE_SOURCE = readFileSync(resolve(__dirname, "../node_modules/axe-core/axe.min.js"), "utf8");
const ENTRY = resolve(__dirname, "browser/ftf_0516_f1_entry.tsx");

const API_BASE = "http://localhost:8000";
const ORG = "11111111-1111-1111-1111-111111111111";
const PROJECT = "22222222-2222-2222-2222-222222222222";
const DATASET = "33333333-3333-3333-3333-333333333333";
const REPORT = "44444444-4444-4444-4444-444444444444";
const sha = (c: string) => c.repeat(64);
const ISSUE_OPEN = sha("a");
const ISSUE_WARN = sha("b");
const ISSUE_FAIL = sha("c");
const ISSUE_DONE = sha("d");
const EVIDENCE = sha("e");
const AFTER = sha("f");

function report(extra: Record<string, unknown> = {}) {
  return {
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
    ...extra,
  };
}

function resolution(extra: Record<string, unknown> = {}) {
  return {
    id: "66666666-6666-6666-6666-666666666666",
    quality_report_id: REPORT,
    issue_id: ISSUE_DONE,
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
    ...extra,
  };
}

function issue(id: string, extra: Record<string, unknown> = {}) {
  return {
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
  };
}

const ISSUES = [
  issue(ISSUE_OPEN),
  issue(ISSUE_WARN, { severity: "warning" }),
  issue(ISSUE_FAIL, { is_detector_failure: true }),
  issue(ISSUE_DONE, { state: "resolved", resolution: resolution() }),
];

// The server's echo of the default exclude flow below (ISSUE_OPEN, position 0, reason "because"
// against resolution_version 3): every field matches what the UI sent, so a test overrides only
// the field it wants to differ.
const P = `/api/v1/organizations/${ORG}/projects/${PROJECT}/datasets/${DATASET}`;
const PROPS = { apiBaseUrl: API_BASE, organizationId: ORG, projectId: PROJECT, datasetId: DATASET };
const ok = (path: string, body: unknown, method = "GET"): Route => ({ method, path, body });
const LOADED: Route[] = [
  ok(`${P}/quality-report`, report()),
  ok(`${P}/issues`, { items: ISSUES, next_after: null }),
  ok(`${P}/issue-resolutions`, { items: [resolution()] }),
];

type Step = (page: Page, locale: Locale) => Promise<void>;
const t = (key: keyof typeof M0516, locale: Locale) => M0516[key][locale];
const click =
  (name: (l: Locale) => string): Step =>
  async (page, l) =>
    page.getByRole("button", { name: name(l), exact: true }).click();
const load = click((l) => t("loadReport", l));
const reviewOf = (id: string): Step =>
  click((l) => `${l === "ar" ? "مراجعة" : "Review"} ${id.slice(0, 8)}`);

interface UiState {
  id: string;
  /** Every control is disabled while the report loads (Law 17: no action on unsettled data). */
  noControls?: boolean;
  routes: Route[];
  steps: Step[];
  ready: (l: Locale) => string;
}
const STATES: UiState[] = [
  { id: "initial", routes: LOADED, steps: [], ready: () => "section h2" },
  {
    id: "loading",
    routes: [{ method: "GET", path: `${P}/quality-report`, pending: true }, ...LOADED.slice(1)],
    steps: [load],
    // FTF-0516-F2: the running Load button stays focusable (busy, aria-disabled).
    ready: () => 'section button[aria-busy="true"]',
  },
  { id: "loaded", routes: LOADED, steps: [load], ready: () => '[data-testid="report"]' },
  {
    id: "decision form with problems",
    routes: LOADED,
    steps: [load, reviewOf(ISSUE_OPEN)],
    ready: () => "form ul",
  },
  {
    id: "decided issue note",
    routes: LOADED,
    steps: [load, reviewOf(ISSUE_DONE)],
    ready: () => '[role="note"]',
  },
  {
    id: "known error code",
    routes: [
      ok(`${P}/quality-report`, { detail: "quality_report_not_found" }),
      ...LOADED.slice(1),
    ].map((r, i) => (i === 0 ? { ...r, status: 404 } : r)),
    steps: [load],
    ready: () => '[role="alert"]',
  },
  {
    id: "unknown error code",
    routes: [
      {
        method: "GET",
        path: `${P}/quality-report`,
        status: 500,
        body: { detail: "brand_new_code" },
      },
      ...LOADED.slice(1),
    ],
    steps: [load],
    ready: () => '[role="alert"]',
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
      lib: { entry: ENTRY, name: "F0516F1Bundle", formats: ["iife"], fileName: "f0516f1" },
    },
  });
  const outputs = (Array.isArray(result) ? result : [result]).flatMap(
    (r) => ("output" in r ? r.output : []) as { type: string; code?: string }[],
  );
  bundle = outputs.find((o) => o.type === "chunk")?.code ?? "";
  expect(bundle.length).toBeGreaterThan(1000);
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
  const errors: string[] = [];
  page.on("pageerror", (e) => errors.push(String(e)));
  await page.setContent(
    `<!doctype html><html lang="${locale}" dir="${locale === "ar" ? "rtl" : "ltr"}"><head><meta charset="utf-8" />` +
      `<meta name="viewport" content="width=device-width, initial-scale=1" /><title>FTF-0516-F1 evidence</title>` +
      `<style>${TOKENS_CSS}</style></head><body><main><div id="root"></div></main></body></html>`,
    { waitUntil: "load" },
  );
  await page.addScriptTag({ content: AXE_SOURCE });
  await page.addScriptTag({ content: bundle });
  await page.evaluate(
    ({ routes, props }) => {
      const f = (
        window as unknown as {
          F0516F1: { stubFetch: (r: unknown) => void; mount: (p: unknown) => void };
        }
      ).F0516F1;
      f.stubFetch(routes);
      f.mount(props);
    },
    { routes: state.routes, props: { ...PROPS, locale } },
  );
  for (const step of state.steps) await step(page, locale);
  try {
    await page.waitForSelector(state.ready(locale), { state: "attached", timeout: 10_000 });
  } catch (error) {
    throw new Error(
      `state "${state.id}" never became ready: ${errors.join(" | ") || String(error).slice(0, 200)}`,
    );
  }
  return page;
}

describe.concurrent("[F0516F1-BROWSER] real-Chromium §72.5 evidence", () => {
  for (const state of STATES)
    for (const locale of ["en", "ar"] as Locale[])
      for (const scheme of ["light", "dark"] as Scheme[])
        test(`[${state.id}] ${locale} ${scheme}: axe, viewports, zoom, keyboard, lang/dir`, async () => {
          const page = await openState(state, locale, scheme);
          try {
            const problems: string[] = [];
            problems.push(...(await axeProblems(page)));
            problems.push(...(await keyboardProblems(page, state.noControls === true)).problems);
            problems.push(...(await overflowProblems(page)));
            const attrs = await page.evaluate(() => {
              const s = document.querySelector("section")!;
              return {
                lang: s.getAttribute("lang"),
                dir: s.getAttribute("dir"),
                direction: getComputedStyle(s).direction,
              };
            });
            const want = locale === "ar" ? "rtl" : "ltr";
            if (attrs.lang !== locale || attrs.dir !== want || attrs.direction !== want)
              problems.push(`lang/dir: ${JSON.stringify(attrs)}`);
            if (locale === "ar") {
              const words = await page.evaluate(() => {
                const clone = document.querySelector("section")!.cloneNode(true) as HTMLElement;
                clone.querySelectorAll("bdi, textarea, style").forEach((b) => b.remove());
                return (clone.innerText.match(/[A-Za-z]{2,}/g) ?? []).filter((w) => w !== "UUID");
              });
              if (words.length) problems.push(`English under ar: ${words.join(" ")}`);
            }
            expect(problems, problems.join("\n")).toEqual([]);
          } finally {
            await page.close();
          }
        }, 60_000);
});
