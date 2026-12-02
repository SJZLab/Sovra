// FTF-0520-P1 -- real-Chromium §72.5 / UX_STANDARD.md §4 evidence for the dataset report: every
// state x en/ar x light/dark: axe (wcag2a..22aa) with 0 violations, viewports 1280/768/390/320 and
// 200% zoom with 0 px page overflow and no table that scrolls inside its own region, keyboard-only
// Tab order in DOM order with a visible, >= 3:1 focus outline, no trap, Enter and Space on a
// button, RTL attributes and computed direction. Long unbroken values (a 200-character dataset
// name, source name and creator, 64-character hashes) are the realistic worst case for reflow.
// Same in-memory bundle technique as ftf_h010_p6_browser.spec.ts; the checks are page_checks.ts.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { chromium, type Browser, type Page } from "@playwright/test";
import { build } from "vite";
import { afterAll, beforeAll, describe, expect, test } from "vitest";

import type { Route } from "./browser/ftf_0520_entry";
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
import {
  API,
  DATASET,
  MANIFEST,
  ORG,
  OTHER_QUEUE,
  OTHER_DATASET,
  PROJECT,
  URLS,
  dataset,
  fullRoutes,
  manifestDetail,
  manifestSummary,
  pendingRoutes,
  queue,
  source,
  type RouteTable,
} from "./support/ftf_0520_fixtures";

const TOKENS_CSS = readFileSync(resolve(__dirname, "../styles/tokens.css"), "utf8");
const AXE_SOURCE = readFileSync(resolve(__dirname, "../node_modules/axe-core/axe.min.js"), "utf8");
const ENTRY = resolve(__dirname, "browser/ftf_0520_entry.tsx");
const PROPS = { apiBaseUrl: API, organizationId: ORG, projectId: PROJECT, datasetId: DATASET };
const ROOT = "dataset-report";

const LONG = (p: string) => `${p}_${"x".repeat(200 - p.length - 1)}`;

const toRoutes = (table: RouteTable): Route[] =>
  Object.entries(table).map(([path, [status, body]]) =>
    status === -1
      ? { path, reject: true }
      : status === -2
        ? { path, pending: true }
        : { path, status, body },
  );

function longValues(): RouteTable {
  const t = fullRoutes();
  t[URLS.dataset] = [200, dataset({ name: LONG("dataset"), created_by: LONG("creator") })];
  t[URLS.source] = [200, source({ display_name: LONG("source") })];
  return t;
}

interface UiState {
  id: string;
  routes: Route[];
  ready: string;
  steps?: string[];
}

const ALL_PENDING: RouteTable = Object.fromEntries(
  [URLS.dataset, URLS.quality, URLS.mappings, URLS.splits, URLS.queues].map((u) => [u, [-2, null]]),
);

const STATES: UiState[] = [
  { id: "loading", routes: toRoutes(ALL_PENDING), ready: '[data-testid="review-loading"]' },
  {
    id: "populated with long values",
    routes: toRoutes(longValues()),
    ready: '[data-testid="export-result-bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"]',
  },
  {
    id: "nothing recorded yet",
    routes: toRoutes(pendingRoutes()),
    ready: '[data-testid="review-none"]',
  },
  {
    id: "blocked: revoked source",
    routes: toRoutes({
      ...fullRoutes(),
      [URLS.source]: [
        200,
        source({ connection_status: "revoked", revoked_at: "2026-11-25T00:00:00+00:00" }),
      ],
    }),
    ready: '[data-testid="grant-state"] [data-status="blocked"]',
  },
  {
    id: "every load fails",
    routes: toRoutes({
      [URLS.dataset]: [403, { detail: "role_not_authorized" }],
      [URLS.quality]: [500, { detail: "internal_error" }],
      [URLS.mappings]: [200, { items: "malformed", next_after: null }],
      [URLS.splits]: [-1, null],
      [URLS.queues]: [409, { detail: "brand_new_code" }],
    }),
    ready: '[data-testid="review-error"]',
  },
  {
    id: "more to check, held-out counts hidden",
    routes: toRoutes({
      ...fullRoutes(),
      [URLS.splits]: [200, { items: [manifestSummary(MANIFEST)], next_after: MANIFEST }],
      [URLS.split(MANIFEST)]: [200, manifestDetail(MANIFEST, DATASET, {}, false)],
      [URLS.queues]: [200, { items: [queue(OTHER_QUEUE, OTHER_DATASET)], next_after: OTHER_QUEUE }],
    }),
    ready: '[data-testid="queues-more"]',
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
      lib: { entry: ENTRY, name: "F0520Bundle", formats: ["iife"], fileName: "f0520" },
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
      `<title>FTF-0520 evidence</title><style>${TOKENS_CSS}</style></head>` +
      `<body><main><div id="root"></div></main></body></html>`,
    { waitUntil: "load" },
  );
  await page.addScriptTag({ content: AXE_SOURCE });
  await page.addScriptTag({ content: bundle });
  await page.evaluate(
    ({ routes, props }) => {
      const f = (
        window as unknown as {
          F0520: { stubFetch: (r: unknown) => void; mount: (p: unknown) => void };
        }
      ).F0520;
      f.stubFetch(routes);
      f.mount(props);
    },
    { routes: state.routes, props: { ...PROPS, locale } },
  );
  for (const tid of state.steps ?? []) await page.getByTestId(tid).click();
  try {
    await page.waitForSelector(state.ready, { state: "visible", timeout: 10_000 });
  } catch (error) {
    throw new Error(
      `state "${state.id}" never became ready: ${pageErrors.join(" | ") || String(error).slice(0, 200)}`,
    );
  }
  return page;
}

describe.concurrent("[F0520-BROWSER] real-Chromium §72.5 evidence", () => {
  for (const state of STATES) {
    for (const locale of ["en", "ar"] as Locale[]) {
      for (const scheme of ["light", "dark"] as Scheme[]) {
        test(`[${state.id}] ${locale} ${scheme}: axe, viewports, zoom, inner scroll, keyboard, focus, rtl`, async () => {
          const page = await openState(state, locale, scheme);
          try {
            const problems: string[] = [];
            problems.push(...(await axeProblems(page)));
            problems.push(...(await rtlProblems(page, ROOT, locale)));
            problems.push(...(await keyboardProblems(page, false)).problems);
            problems.push(...(await overflowProblems(page)));
            problems.push(...(await regionScrollProblems(page)));
            expect(problems, problems.join("\n")).toEqual([]);
          } finally {
            await page.close();
          }
        }, 60_000);
      }
    }
  }
});

describe("[F0520-BROWSER] states, headings and bilingual behaviour in a real browser", () => {
  const find = (id: string) => STATES.find((s) => s.id === id)!;

  test("H1 every section shows a busy status while its request is in flight", async () => {
    const page = await openState(find("loading"), "en", "light");
    try {
      expect(await page.locator('[role="status"][aria-busy="true"]').count()).toBe(6);
    } finally {
      await page.close();
    }
  }, 60_000);

  test("H6/H8 one h1, six h2 sections in a fixed order, breadcrumb back to the front door", async () => {
    const page = await openState(find("populated with long values"), "en", "light");
    try {
      expect(await page.locator("h1").count()).toBe(1);
      expect(await page.locator("h2").allInnerTexts()).toEqual([
        "Dataset version",
        "Lineage and purpose grant",
        "Quality findings",
        "Canonical schema validation",
        "Split statistics",
        "Review and export (Argilla)",
      ]);
      const home = page.getByRole("navigation", { name: "Breadcrumb" }).getByRole("link");
      expect(await home.getAttribute("href")).toBe("/");
    } finally {
      await page.close();
    }
  }, 60_000);

  test("H9 every failed section is a role=alert with a recovery line and a Reload button", async () => {
    const page = await openState(find("every load fails"), "en", "light");
    try {
      for (const id of [
        "dataset-error",
        "quality-error",
        "mapping-error",
        "splits-error",
        "review-error",
      ]) {
        expect(await page.getByTestId(id).getAttribute("role"), id).toBe("alert");
        expect((await page.getByTestId(`${id}-recovery`).innerText()).length, id).toBeGreaterThan(
          0,
        );
        expect(await page.getByTestId(`${id}-reload`).count(), id).toBe(1);
      }
      expect(await page.getByTestId("splits-none").count()).toBe(0);
      expect(await page.getByTestId("review-none").count()).toBe(0);
    } finally {
      await page.close();
    }
  }, 60_000);

  test("NEG1 nothing recorded yet shows Validation required twice and no success word or badge", async () => {
    const page = await openState(find("nothing recorded yet"), "en", "light");
    try {
      expect(await page.locator('[data-status="validation_required"]').count()).toBe(2);
      expect(
        await page
          .locator(
            '[data-status="approved"], [data-status="qualified"], [data-status="production"]',
          )
          .count(),
      ).toBe(0);
      expect(await page.getByTestId(ROOT).innerText()).not.toMatch(/\bReady\b/);
    } finally {
      await page.close();
    }
  }, 60_000);

  test("under ar the visible UI text has no English word outside user data (product names aside)", async () => {
    for (const id of ["populated with long values", "every load fails", "nothing recorded yet"]) {
      const page = await openState(find(id), "ar", "light");
      try {
        const text = await page.evaluate((root) => {
          const clone = document
            .querySelector(`[data-testid="${root}"]`)!
            .cloneNode(true) as HTMLElement;
          clone.querySelectorAll("bdi, style").forEach((b) => b.remove());
          return clone.innerText;
        }, ROOT);
        const words = (text.match(/[A-Za-z]{3,}/g) ?? []).filter(
          (w) => !["Argilla", "SHA"].includes(w),
        );
        expect(words, id).toEqual([]);
      } finally {
        await page.close();
      }
    }
  }, 60_000);

  test("Check more is a real button that reads the next page (keyboard Enter)", async () => {
    const page = await openState(find("more to check, held-out counts hidden"), "en", "light");
    try {
      expect(await page.getByTestId(`groups-${MANIFEST}-final_qualification`).innerText()).toBe(
        "Hidden for your role",
      );
      await page.getByTestId("splits-more").focus();
      const requested = page.evaluate(() => {
        const w = window as unknown as { __seen: string[] };
        w.__seen = [];
        const orig = window.fetch;
        window.fetch = ((u: string, i?: RequestInit) => {
          w.__seen.push(String(u));
          return orig(u, i);
        }) as typeof window.fetch;
      });
      await requested;
      await page.keyboard.press("Enter");
      await page.waitForFunction(
        (m) =>
          (window as unknown as { __seen: string[] }).__seen.some((u) => u.includes(`after=${m}`)),
        MANIFEST,
      );
    } finally {
      await page.close();
    }
  }, 60_000);
});
