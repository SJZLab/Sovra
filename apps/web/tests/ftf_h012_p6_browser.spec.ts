// FTF-H012-P6 (UX_STANDARD.md section 4 / FINE_TUNING_FACTORY_RELEASE_1.md section 72.5): the viewport
// (1280/768/390/320), 200 % zoom, keyboard-only and automated-accessibility (axe, light AND dark)
// evidence for the ingestion panel, in a REAL Chromium, in CI.
//
// The page mounts the real panel from a client bundle (vite, in memory) and replaces `fetch` with a
// route table, so the loading, empty, start-validation, running, waiting, completed, failed,
// cancel-decision, populated-list and permission-denied states exist in a real layout engine. Each
// state is opened once per locale (en, ar/rtl) and colour scheme and every check family runs on it.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { chromium, type Browser, type Page } from "@playwright/test";
import { build } from "vite";
import { afterAll, beforeAll, describe, expect, test } from "vitest";

import type { Route } from "./browser/h012_p6_entry";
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
const ENTRY = resolve(__dirname, "browser/h012_p6_entry.tsx");

const API = "http://localhost:8000";
const ORG = "11111111-1111-1111-1111-111111111111";
const PROJECT = "33333333-3333-3333-3333-333333333333";
const CONN = "44444444-4444-4444-4444-444444444444";
const ING = "55555555-5555-5555-5555-555555555555";
const BASE = `/api/v1/organizations/${ORG}/projects/${PROJECT}/dataset-sources/${CONN}/ingestions`;
const PROPS = {
  apiBaseUrl: API,
  organizationId: ORG,
  projectId: PROJECT,
  connectionId: CONN,
  allowedPurposes: ["training", "validation"],
};

function view(over: Record<string, unknown> = {}) {
  return {
    id: ING,
    dataset_source_connection_id: CONN,
    source_type: "s3",
    purpose: "training",
    dataset_name: "support-tickets-2026",
    status: "capturing",
    failure_code: null,
    last_error: null,
    snapshot_object_count: 3,
    snapshot_source_bytes: 15_728_640,
    parts_stored: 1,
    extract_bytes_written: 5_242_880,
    stalled_steps: 0,
    not_before: null,
    cancel_requested: false,
    duplicates_dropped: 0,
    dataset_id: null,
    dataset_version: null,
    created_at: "2026-12-09T10:00:00+00:00",
    completed_at: null,
    ...over,
  };
}

type Step = { click: string } | { select: [string, string] } | { fill: [string, string] };

interface UiState {
  id: string;
  routes: Route[];
  steps?: Step[];
  ready: string;
  /** A modal is open: Tab must stay inside it (its trap), so the page-wide tab order is not walked. */
  modal?: boolean;
}

const EMPTY: Route = { method: "GET", path: BASE, body: { items: [] } };
const one = (over: Record<string, unknown>): Route => ({
  method: "GET",
  path: BASE,
  body: { items: [view(over)] },
});
const START: Step[] = [
  { fill: ["ingestion-dataset-name", "support-tickets-2026"] },
  { select: ["ingestion-purpose", "training"] },
  { click: "ingestion-start" },
];
const FUTURE = "2099-01-01T00:00:00+00:00";

const STATES: UiState[] = [
  {
    id: "list loading",
    routes: [{ method: "GET", path: BASE, pending: true }],
    ready: '[data-testid="ingestion-start-form"]',
  },
  { id: "empty", routes: [EMPTY], ready: '[data-testid="ingestion-list-empty"]' },
  {
    id: "start validation",
    routes: [EMPTY],
    steps: [{ click: "ingestion-start" }],
    ready: "#ingestion-dataset-name-error",
  },
  {
    id: "running",
    routes: [
      EMPTY,
      { method: "POST", path: BASE, status: 201, body: view({ parts_stored: 0 }) },
      { method: "POST", path: `${BASE}/${ING}/run`, pending: true },
    ],
    steps: START,
    ready: '[data-state="running"]',
  },
  {
    id: "waiting for the source",
    routes: [
      one({ status: "blocked", last_error: "source_rate_limited", not_before: FUTURE }),
      { method: "GET", path: `${BASE}/${ING}`, pending: true },
    ],
    steps: [{ click: `ingestion-item-${ING}` }],
    ready: '[data-state="waiting"]',
  },
  {
    id: "completed with the dataset link",
    routes: [
      EMPTY,
      {
        method: "POST",
        path: BASE,
        status: 201,
        body: view({
          status: "completed",
          parts_stored: 3,
          dataset_id: "66666666-6666-6666-6666-666666666666",
          dataset_version: 2,
        }),
      },
    ],
    steps: START,
    ready: '[data-testid="ingestion-open-dataset"]',
  },
  {
    id: "failed with its reason",
    routes: [
      EMPTY,
      { method: "POST", path: BASE, status: 201, body: view({ parts_stored: 0 }) },
      {
        method: "POST",
        path: `${BASE}/${ING}/run`,
        body: view({ status: "failed", failure_code: "source_changed" }),
      },
    ],
    steps: START,
    ready: '[data-state="failed"]',
  },
  {
    id: "cancel decision open",
    routes: [one({}), { method: "GET", path: `${BASE}/${ING}`, pending: true }],
    steps: [{ click: `ingestion-item-${ING}` }, { click: "ingestion-cancel" }],
    ready: '[data-testid="ingestion-cancel-confirm"]',
    modal: true,
  },
  {
    id: "past imports of every state",
    routes: [
      {
        method: "GET",
        path: BASE,
        body: {
          items: [
            view({ id: "a1", status: "completed", dataset_id: "d", dataset_version: 1 }),
            view({ id: "a2", status: "failed", failure_code: "source_access_denied" }),
            view({ id: "a3", status: "cancelled", cancel_requested: true }),
            view({ id: "a4", status: "blocked", last_error: "storage_unavailable" }),
            view({ id: "a5", dataset_name: "n".repeat(200) }),
          ],
        },
      },
    ],
    ready: '[data-testid="ingestion-list"]',
  },
  {
    id: "cancelled detail",
    routes: [one({ status: "cancelled", cancel_requested: true })],
    steps: [{ click: `ingestion-item-${ING}` }],
    ready: '[data-state="cancelled"]',
  },
  {
    id: "cancelling",
    routes: [
      one({ cancel_requested: true }),
      { method: "GET", path: `${BASE}/${ING}`, pending: true },
    ],
    steps: [{ click: `ingestion-item-${ING}` }],
    ready: '[data-state="cancelling"]',
  },
  {
    id: "blocked with no time from the source",
    routes: [
      one({ status: "blocked", last_error: "source_unavailable", stalled_steps: 2 }),
      { method: "GET", path: `${BASE}/${ING}`, pending: true },
    ],
    steps: [{ click: `ingestion-item-${ING}` }],
    ready: '[data-state="blocked"]',
  },
  {
    id: "start refused by the role",
    routes: [
      EMPTY,
      { method: "POST", path: BASE, status: 403, body: { detail: "purpose_forbidden" } },
    ],
    steps: START,
    ready: '[data-testid="ingestion-message"]',
  },
  {
    id: "start lost to the network",
    routes: [EMPTY, { method: "POST", path: BASE, reject: true }],
    steps: START,
    ready: '[data-testid="ingestion-message"]',
  },
  {
    id: "list answered 200 but not JSON",
    routes: [{ method: "GET", path: BASE, notJson: true }],
    ready: '[data-testid="ingestion-list-error"]',
  },
  {
    id: "list answered 200 with a null item",
    routes: [{ method: "GET", path: BASE, body: { items: [null] } }],
    ready: '[data-testid="ingestion-list-error"]',
  },
  {
    id: "cancel answered 200 with {}",
    routes: [
      one({}),
      { method: "GET", path: `${BASE}/${ING}`, pending: true },
      { method: "POST", path: `${BASE}/${ING}/cancel`, body: {} },
    ],
    steps: [
      { click: `ingestion-item-${ING}` },
      { click: "ingestion-cancel" },
      { click: "ingestion-cancel-confirm-button" },
    ],
    ready: '[data-testid="ingestion-message"]',
  },
  {
    id: "permission denied",
    routes: [{ method: "GET", path: BASE, status: 403, body: { detail: "role_not_authorized" } }],
    ready: '[data-testid="ingestion-list-error"]',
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
      lib: { entry: ENTRY, name: "P6Bundle", formats: ["iife"], fileName: "p6" },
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
      `<title>FTF-H012-P6 evidence</title><style>${TOKENS_CSS}</style></head>` +
      `<body><main><div id="root"></div></main></body></html>`,
    { waitUntil: "load" },
  );
  await page.addScriptTag({ content: AXE_SOURCE });
  await page.addScriptTag({ content: bundle });
  await page.evaluate(
    ({ routes, props }) => {
      const p6 = (
        window as unknown as {
          P6: { stubFetch: (r: unknown) => void; mount: (p: unknown) => void };
        }
      ).P6;
      p6.stubFetch(routes);
      p6.mount(props);
    },
    { routes: state.routes, props: { ...PROPS, locale } },
  );
  await page.waitForSelector('[data-testid="ingestion-panel"]', { timeout: 10_000 });
  for (const step of state.steps ?? []) {
    if ("click" in step) await page.getByTestId(step.click).click();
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
  "[H012-P6-BROWSER] real-Chromium section 72.5 evidence for the ingestion panel",
  () => {
    for (const state of STATES) {
      for (const locale of ["en", "ar"] as Locale[]) {
        for (const scheme of ["light", "dark"] as Scheme[]) {
          test(`[${state.id}] ${locale} ${scheme}: axe, viewports, zoom, keyboard, focus indicator, rtl`, async () => {
            const page = await openState(state, locale, scheme);
            try {
              const problems: string[] = [];
              problems.push(...(await axeProblems(page)));
              problems.push(...(await rtlProblems(page, "ingestion-panel", locale)));
              if (state.modal) {
                // Six Tabs never leave the dialog, and each lands on one of its buttons.
                for (let i = 0; i < 6; i++) {
                  await page.keyboard.press("Tab");
                  const where = await page.evaluate(() => {
                    const el = document.activeElement as HTMLElement | null;
                    return el?.closest('[role="alertdialog"]') ? el.tagName : `OUT:${el?.tagName}`;
                  });
                  if (where !== "BUTTON") problems.push(`modal: Tab ${i} landed on ${where}`);
                }
              } else {
                const keyboard = await keyboardProblems(page, false);
                problems.push(...keyboard.problems);
              }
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

describe("[H012-P6-FOCUS] the cancel decision is the shared dialog: focus in, Escape, focus back", () => {
  const active = (page: Page) =>
    page.evaluate(() => {
      const el = document.activeElement as HTMLElement | null;
      return {
        tag: el?.tagName ?? "",
        testId: el?.getAttribute("data-testid") ?? "",
        inDialog: Boolean(el?.closest('[role="alertdialog"]')),
      };
    });

  for (const locale of ["en", "ar"] as Locale[]) {
    test(`${locale}: open -> focus inside; Escape and Keep -> back on Cancel; confirm -> the import's heading, never <body>`, async () => {
      const page = await openState(
        {
          id: "focus",
          routes: [
            one({}),
            { method: "GET", path: `${BASE}/${ING}`, pending: true },
            {
              method: "POST",
              path: `${BASE}/${ING}/cancel`,
              body: view({ status: "cancelled", cancel_requested: true }),
            },
          ],
          steps: [{ click: `ingestion-item-${ING}` }],
          ready: '[data-testid="ingestion-cancel"]',
        },
        locale,
        "light",
      );
      try {
        await page.getByTestId("ingestion-cancel").focus();
        await page.keyboard.press("Enter");
        await page.waitForSelector('[role="alertdialog"]');
        await expect.poll(async () => (await active(page)).inDialog).toBe(true);
        await page.keyboard.press("Escape");
        await page.waitForSelector('[role="alertdialog"]', { state: "detached" });
        await expect.poll(async () => (await active(page)).testId).toBe("ingestion-cancel");
        await page.keyboard.press("Enter");
        await page.getByTestId("ingestion-cancel-keep").click();
        await page.waitForSelector('[role="alertdialog"]', { state: "detached" });
        await expect.poll(async () => (await active(page)).testId).toBe("ingestion-cancel");
        await page.keyboard.press("Enter");
        await page.getByTestId("ingestion-cancel-confirm-button").click();
        await page.waitForSelector('[data-state="cancelled"]');
        await expect.poll(async () => (await active(page)).testId).toBe("ingestion-detail-heading");
      } finally {
        await page.close();
      }
    }, 60_000);
  }
});
