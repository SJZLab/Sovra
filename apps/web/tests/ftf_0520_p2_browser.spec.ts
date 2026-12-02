// FTF-0520-P2 -- real-Chromium §72.5 / UX_STANDARD.md §4 evidence for the dataset review screen:
// every state x en/ar x light/dark: axe (wcag2a..22aa) 0 violations; 1280/768/390/320 and 200 %
// zoom with 0 px page overflow; keyboard Tab order in DOM order with a visible >= 3:1 focus
// outline, no trap, Enter + Space; lang/dir/computed direction. Long unbroken record text and ids.
// Plus: Tab / Shift+Tab mirror under ar, masked text absent from the page's text, focus and
// announcements after a decision.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { chromium, type Browser, type Page } from "@playwright/test";
import { build } from "vite";
import { afterAll, beforeAll, describe, expect, test } from "vitest";

import type { Route } from "./browser/ftf_0520_p2_entry";
import {
  axeProblems,
  keyboardProblems,
  overflowProblems,
  rtlProblems,
  type Locale,
  type Scheme,
} from "./browser/page_checks";
import { browserLaunchOptions } from "./support/browser_launch";
import {
  API,
  DATASET,
  ITEM_A,
  ITEM_B,
  ITEM_C,
  ITEMS,
  ORG,
  PROJECT,
  MY_ROLE,
  QUEUE,
  RECONCILE,
  RESPONSES,
  REVIEWS,
  URLS,
  EXPORT_DONE,
  EXPORT_FAILED,
  exportRow,
  item,
  queue,
  responseRow,
} from "./support/ftf_0520_fixtures";

const TOKENS_CSS = readFileSync(resolve(__dirname, "../styles/tokens.css"), "utf8");
const AXE_SOURCE = readFileSync(resolve(__dirname, "../node_modules/axe-core/axe.min.js"), "utf8");
const ENTRY = resolve(__dirname, "browser/ftf_0520_p2_entry.tsx");
const PROPS = { apiBaseUrl: API, organizationId: ORG, projectId: PROJECT, datasetId: DATASET };
const ROOT = "dataset-review";
const SECRET = "CARD 4111 1111 1111 1111";

const LONG_TEXT = `user: ${"x".repeat(600)}\nassistant: ${"y".repeat(300)}`;
const LONG_RECORD = `record_${"r".repeat(150)}`;
const ITEM_ROWS = [
  item(ITEM_A, 0, { text: LONG_TEXT, record_id: LONG_RECORD }),
  item(ITEM_B, 1, { text: { masked: true, chars: SECRET.length } }),
  item(ITEM_C, 2, { status: "drift", drift_reason: "record_changed" }),
];
const get = (path: string, body: unknown, status = 200): Route => ({
  method: "GET",
  path,
  status,
  body,
});
const post = (path: string, body: unknown, status = 200): Route => ({
  method: "POST",
  path,
  status,
  body,
});
const ready = (items: unknown[] = ITEM_ROWS): Route[] => [
  get(URLS.queues, { items: [queue(QUEUE, DATASET)], next_after: null }),
  get(ITEMS(QUEUE), { items, next_after_position: null }),
];

interface UiState {
  id: string;
  routes: Route[];
  ready: string;
  /** "testid" clicks it; "testid:value" fills it. */
  steps?: string[];
  /** A modal dialog is open: the page behind it is inert, so the keyboard walk is skipped. */
  modal?: boolean;
}
const STATES: UiState[] = [
  {
    id: "loading",
    routes: [{ method: "GET", path: URLS.queues, pending: true }],
    ready: '[data-testid="queue-loading"]',
  },
  {
    id: "not queued",
    routes: [get(URLS.queues, { items: [], next_after: null })],
    ready: '[data-testid="queue-create"]',
  },
  {
    id: "blocked: argilla not configured",
    routes: [
      get(URLS.queues, { items: [], next_after: null }),
      post(REVIEWS, { detail: "argilla_not_configured" }, 503),
    ],
    steps: ["queue-create"],
    ready: '[data-testid="create-refused-next"]',
  },
  {
    id: "building",
    routes: [
      get(URLS.queues, {
        items: [queue(QUEUE, DATASET, { status: "building" })],
        next_after: null,
      }),
    ],
    ready: '[data-testid="queue-finish"]',
  },
  {
    id: "records with long text, masked and drift",
    routes: ready(),
    ready: `[data-testid="item-form-${ITEM_A}"]`,
  },
  {
    id: "decision conflict",
    routes: [...ready(), post(RESPONSES(QUEUE), { detail: "review_version_conflict" }, 409)],
    steps: [`item-accept-${ITEM_A}`, `item-submit-${ITEM_A}`],
    ready: `[data-testid="item-alert-${ITEM_A}"]`,
  },
  {
    id: "decision recorded",
    routes: [...ready(), post(RESPONSES(QUEUE), responseRow(LONG_RECORD, "accept", "", 1), 201)],
    steps: [`item-accept-${ITEM_A}`, `item-submit-${ITEM_A}`],
    ready: `[data-testid="item-recorded-${ITEM_A}"]`,
  },
  {
    id: "admin: reconciled",
    routes: [
      ...ready(),
      get(MY_ROLE, { role: "workspace_admin" }),
      post(RECONCILE(QUEUE), {
        queue_id: QUEUE,
        drift: [{ item_id: ITEM_C, record_id: "rec-2", reason: "record_changed" }],
      }),
    ],
    steps: ["admin-reconcile"],
    ready: '[data-testid="admin-reconciled"]',
  },
  {
    id: "admin hidden: role unreadable",
    routes: [...ready(), get(MY_ROLE, { detail: "not_found" }, 404)],
    ready: '[data-testid="admin-hidden"]',
  },
  {
    id: "export: form and a listed export with a long name",
    routes: [
      ...ready(),
      get(MY_ROLE, { role: "organization_admin" }),
      get(URLS.exports(QUEUE), {
        items: [
          exportRow(EXPORT_DONE, "completed", {
            target_dataset_name: `reviewed_${"n".repeat(180)}`,
          }),
          exportRow(EXPORT_FAILED, "failed"),
        ],
        next_after: null,
      }),
    ],
    ready: `[data-testid="export-status-${EXPORT_DONE}"]`,
  },
  {
    id: "export: confirm dialog",
    routes: [
      ...ready(),
      get(MY_ROLE, { role: "organization_admin" }),
      get(URLS.exports(QUEUE), { items: [], next_after: null }),
    ],
    steps: ["export-name:support-reviewed", "export-open"],
    ready: '[data-testid="export-confirm"]',
    modal: true,
  },
  {
    id: "export: pending, resumable",
    routes: [
      ...ready(),
      get(MY_ROLE, { role: "organization_admin" }),
      get(URLS.exports(QUEUE), { items: [], next_after: null }),
      post(
        URLS.exports(QUEUE).split("?")[0]!,
        { detail: "argilla_unavailable", export: exportRow(EXPORT_DONE, "pending") },
        503,
      ),
    ],
    steps: ["export-name:support-reviewed", "export-open", "export-confirm"],
    ready: '[data-testid="export-resume"]',
  },
  {
    id: "export: failed",
    routes: [
      ...ready(),
      get(MY_ROLE, { role: "organization_admin" }),
      get(URLS.exports(QUEUE), { items: [], next_after: null }),
      post(
        URLS.exports(QUEUE).split("?")[0]!,
        { detail: "no_approved_records", export: exportRow(EXPORT_FAILED, "failed") },
        409,
      ),
    ],
    steps: ["export-name:support-reviewed", "export-open", "export-confirm"],
    ready: '[data-testid="export-failed-next"]',
  },
  {
    id: "records error",
    routes: [
      get(URLS.queues, { items: [queue(QUEUE, DATASET)], next_after: null }),
      get(ITEMS(QUEUE), { detail: "argilla_unavailable" }, 503),
    ],
    ready: '[data-testid="items-refused"]',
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
      lib: { entry: ENTRY, name: "F0520P2Bundle", formats: ["iife"], fileName: "f0520p2" },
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
      `<meta name="viewport" content="width=device-width, initial-scale=1" /><title>FTF-0520-P2 evidence</title>` +
      `<style>${TOKENS_CSS}</style></head><body><main><div id="root"></div></main></body></html>`,
    { waitUntil: "load" },
  );
  await page.addScriptTag({ content: AXE_SOURCE });
  await page.addScriptTag({ content: bundle });
  await page.evaluate(
    ({ routes, props }) => {
      const f = (
        window as unknown as {
          F0520P2: { stubFetch: (r: unknown) => void; mount: (p: unknown) => void };
        }
      ).F0520P2;
      f.stubFetch(routes);
      f.mount(props);
    },
    { routes: state.routes, props: { ...PROPS, locale } },
  );
  for (const step of state.steps ?? []) {
    const [tid, value] = step.split(/:(.*)/s) as [string, string | undefined];
    await page.getByTestId(tid).waitFor({ state: "visible", timeout: 10_000 });
    if (value !== undefined) await page.getByTestId(tid).fill(value);
    else await page.getByTestId(tid).click();
  }
  try {
    await page.waitForSelector(state.ready, { state: "visible", timeout: 10_000 });
  } catch (error) {
    throw new Error(
      `state "${state.id}" never became ready: ${errors.join(" | ") || String(error).slice(0, 200)}`,
    );
  }
  return page;
}

describe.concurrent("[F0520P2-BROWSER] real-Chromium §72.5 evidence", () => {
  for (const state of STATES)
    for (const locale of ["en", "ar"] as Locale[])
      for (const scheme of ["light", "dark"] as Scheme[])
        test(`[${state.id}] ${locale} ${scheme}: axe, viewports, zoom, keyboard, focus, rtl`, async () => {
          const page = await openState(state, locale, scheme);
          try {
            const problems: string[] = [];
            problems.push(...(await axeProblems(page)));
            problems.push(...(await rtlProblems(page, ROOT, locale)));
            if (!state.modal) problems.push(...(await keyboardProblems(page, false)).problems);
            problems.push(...(await overflowProblems(page)));
            expect(problems, problems.join("\n")).toEqual([]);
          } finally {
            await page.close();
          }
        }, 60_000);
});

describe("[F0520P2-BROWSER] behaviour in a real browser", () => {
  const find = (id: string) => STATES.find((s) => s.id === id)!;

  test("CP1 the masked record's text is in neither the page text nor a copy of it", async () => {
    const page = await openState(find("records with long text, masked and drift"), "en", "light");
    try {
      await page.keyboard.press("Control+A");
      const copied = await page.evaluate(() => window.getSelection()?.toString() ?? "");
      expect(copied).toContain("Hidden for your role (24 characters)");
      expect(copied).not.toContain("4111");
      expect(
        await page
          .locator(`[data-testid="item-${ITEM_B}"] textarea, [data-testid="item-${ITEM_B}"] input`)
          .count(),
      ).toBe(0);
    } finally {
      await page.close();
    }
  }, 60_000);

  test("CP2 a conflict is announced (role=alert) on the record and the record is re-read", async () => {
    const page = await openState(find("decision conflict"), "en", "light");
    try {
      const alert = page.getByTestId(`item-alert-${ITEM_A}`).getByRole("alert");
      expect(await alert.innerText()).toContain("changed since you loaded it");
      expect(await page.getByTestId(`item-recorded-${ITEM_A}`).count()).toBe(0);
    } finally {
      await page.close();
    }
  }, 60_000);

  test("a recorded decision is announced as role=status", async () => {
    const page = await openState(find("decision recorded"), "en", "light");
    try {
      expect(await page.getByTestId(`item-recorded-${ITEM_A}`).getAttribute("role")).toBe("status");
    } finally {
      await page.close();
    }
  }, 60_000);

  test("CP4 blocked: Argilla not configured reads Blocked with the reason and the next step", async () => {
    const page = await openState(find("blocked: argilla not configured"), "en", "light");
    try {
      const box = page.getByTestId("create-refused");
      expect(await box.locator('[data-status="blocked"]').count()).toBe(1);
      expect(await page.getByTestId("create-refused-next").innerText()).toContain(
        "bind an Argilla workspace",
      );
    } finally {
      await page.close();
    }
  }, 60_000);

  test("ar RTL: Tab and Shift+Tab walk the same order both ways; radios and text flow right-to-left", async () => {
    const page = await openState(find("records with long text, masked and drift"), "ar", "light");
    try {
      const dirs = await page.evaluate(() =>
        Array.from(
          document.querySelectorAll<HTMLElement>(
            '[data-testid="dataset-review"] fieldset, [data-testid="dataset-review"] [data-status], [data-testid="dataset-review"] textarea',
          ),
        ).map((el) => getComputedStyle(el).direction),
      );
      expect(dirs.length).toBeGreaterThan(2);
      expect(new Set(dirs)).toEqual(new Set(["rtl"]));
      const stop = () =>
        page.evaluate(() => {
          const el = document.activeElement as HTMLElement;
          return `${el.tagName}|${el.getAttribute("data-testid") ?? ""}|${(el as HTMLInputElement).value ?? ""}`;
        });
      const forward: string[] = [];
      for (let i = 0; i < 6; i++) {
        await page.keyboard.press("Tab");
        forward.push(await stop());
      }
      const backward: string[] = [];
      for (let i = 0; i < 5; i++) {
        await page.keyboard.press("Shift+Tab");
        backward.push(await stop());
      }
      expect(backward).toEqual(forward.slice(0, -1).reverse());
    } finally {
      await page.close();
    }
  }, 60_000);

  test("under ar no English word outside user data (product name Argilla aside)", async () => {
    for (const id of [
      "records with long text, masked and drift",
      "blocked: argilla not configured",
      "decision conflict",
    ]) {
      const page = await openState(find(id), "ar", "light");
      try {
        const text = await page.evaluate((root) => {
          const clone = document
            .querySelector(`[data-testid="${root}"]`)!
            .cloneNode(true) as HTMLElement;
          clone.querySelectorAll("bdi, style").forEach((b) => b.remove());
          return clone.innerText;
        }, ROOT);
        const words = (text.match(/[A-Za-z]{3,}/g) ?? []).filter((w) => w !== "Argilla");
        expect(words, id).toEqual([]);
      } finally {
        await page.close();
      }
    }
  }, 60_000);

  test("the export confirm dialog is named, takes focus, Escape cancels and focus returns to the opener", async () => {
    const page = await openState(find("export: confirm dialog"), "en", "light");
    try {
      const dialog = page.getByRole("alertdialog", { name: "Export the approved records?" });
      expect(await dialog.count()).toBe(1);
      expect(await dialog.innerText()).toContain("support-reviewed");
      expect(await page.evaluate(() => !!document.activeElement?.closest('[role="alertdialog"]'))).toBe(
        true,
      );
      await page.keyboard.press("Escape");
      await page.waitForFunction(
        () => document.activeElement?.getAttribute("data-testid") === "export-open",
        undefined,
        { timeout: 5000 },
      );
    } finally {
      await page.close();
    }
  }, 60_000);

  test("after a confirmed export the outcome region takes focus, never <body>", async () => {
    for (const id of ["export: pending, resumable", "export: failed"]) {
      const page = await openState(find(id), "en", "light");
      try {
        await page.waitForFunction(
          () => document.activeElement?.getAttribute("data-testid") === "export-outcome",
          undefined,
          { timeout: 5000 },
        );
      } finally {
        await page.close();
      }
    }
  }, 60_000);
});
