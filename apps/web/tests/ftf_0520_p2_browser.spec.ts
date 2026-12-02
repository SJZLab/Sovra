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
  mirrorWalk,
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
  SYNC,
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
const ITEM_D_Q = "f7f7f7f7-0000-4000-8000-00000000000f";
const EXPORT_PENDING = "e8e8e8e8-0000-4000-8000-00000000e008";
const exportPage = (n: number) => `0000e00${n}-0000-4000-8000-000000000000`;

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
          exportRow(EXPORT_FAILED, "failed", { target_purpose: "candidate_development" }),
          exportRow(EXPORT_PENDING, "pending", { target_purpose: "validation" }),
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
    id: "no records",
    routes: ready([]),
    ready: '[data-testid="items-none"]',
  },
  {
    id: "queue scan partial",
    routes: [
      get(URLS.queues, {
        items: [queue(ITEM_D_Q, ITEM_D_Q)],
        next_after: "0000000a-0000-4000-8000-000000000000",
      }),
      ...[..."abcd"].map((c, i) =>
        get(`${URLS.queues}&after=0000000${c}-0000-4000-8000-000000000000`, {
          items: [queue(ITEM_D_Q, ITEM_D_Q)],
          next_after: `0000000${"bcde"[i]}-0000-4000-8000-000000000000`,
        }),
      ),
    ],
    ready: '[data-testid="queues-partial"]',
  },
  {
    id: "records partial",
    routes: [
      get(URLS.queues, { items: [queue(QUEUE, DATASET)], next_after: null }),
      ...[null, 0, 1, 2].map((after, i) =>
        get(ITEMS(QUEUE, after), {
          items: [item(ITEM_A.replace("a1a1", `a${i}a${i}`), i)],
          next_after_position: i,
        }),
      ),
    ],
    ready: '[data-testid="items-partial"]',
  },
  {
    id: "admin: refused",
    routes: [
      ...ready(),
      get(MY_ROLE, { role: "workspace_admin" }),
      post(RECONCILE(QUEUE), { detail: "forbidden" }, 403),
    ],
    steps: ["admin-reconcile"],
    ready: '[data-testid="admin-refused"]',
  },
  {
    id: "admin: synced",
    routes: [
      ...ready(),
      get(MY_ROLE, { role: "organization_admin" }),
      post(SYNC, { members: 3, removed: 1, revoked: 1, revocations_completed: 1 }),
    ],
    steps: ["admin-sync", "sync-confirm"],
    ready: '[data-testid="admin-synced"]',
  },
  {
    id: "export: done",
    routes: [
      ...ready(),
      get(MY_ROLE, { role: "organization_admin" }),
      get(URLS.exports(QUEUE), { items: [], next_after: null }),
      post(
        URLS.exports(QUEUE).split("?")[0]!,
        {
          ...exportRow(EXPORT_DONE, "completed", {
            target_dataset_name: `reviewed_${"d".repeat(180)}`,
          }),
          replayed: false,
        },
        201,
      ),
    ],
    steps: [`export-name:reviewed_${"d".repeat(180)}`, "export-open", "export-confirm"],
    ready: '[data-testid="export-done"]',
  },
  {
    id: "export: refused",
    routes: [
      ...ready(),
      get(MY_ROLE, { role: "organization_admin" }),
      get(URLS.exports(QUEUE), { items: [], next_after: null }),
      post(URLS.exports(QUEUE).split("?")[0]!, { detail: "idempotency_key_reused" }, 409),
    ],
    steps: ["export-name:support-reviewed", "export-open", "export-confirm"],
    ready: '[data-testid="export-refused"]',
  },
  {
    id: "export: unbound reply",
    routes: [
      ...ready(),
      get(MY_ROLE, { role: "organization_admin" }),
      get(URLS.exports(QUEUE), { items: [], next_after: null }),
      post(URLS.exports(QUEUE).split("?")[0]!, {}, 201),
    ],
    steps: ["export-name:support-reviewed", "export-open", "export-confirm"],
    ready: '[data-testid="export-unbound"]',
  },
  {
    id: "export: list partial",
    routes: [
      ...ready(),
      get(MY_ROLE, { role: "ml_engineer" }),
      get(URLS.exports(QUEUE), {
        items: [exportRow(exportPage(0), "pending")],
        next_after: exportPage(0),
      }),
      ...[0, 1, 2, 3].map((n) =>
        get(`${URLS.exports(QUEUE)}&after=${exportPage(n)}`, {
          items: [exportRow(exportPage(n + 1), "pending")],
          next_after: exportPage(n + 1),
        }),
      ),
    ],
    ready: '[data-testid="exports-partial"]',
  },
  {
    id: "admin: sync confirm",
    routes: [...ready(), get(MY_ROLE, { role: "organization_admin" })],
    steps: ["admin-sync"],
    ready: '[data-testid="sync-confirm"]',
    modal: true,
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
      // The whole screen, walked between two sentinels (independent of the browser's
      // end-of-document behaviour); a radio group is one stop.
      const { forward, backward } = await mirrorWalk(page, '[data-testid="dataset-review"]');
      expect(forward.at(-1)).toMatch(/^BUTTON\|walk-end\|/);
      expect(forward.filter((s) => s.startsWith("RADIO|")).length).toBeGreaterThan(0);
      expect(backward).toEqual([...forward.slice(0, -1).reverse(), "BUTTON|walk-start|walk-start"]);
    } finally {
      await page.close();
    }
  }, 60_000);

  // ---- focus after an action (UX_STANDARD H3/H7, WCAG 2.4.3): never on <body>, never back to
  // record 1. The list stays mounted while it is re-read.
  const ITEM_D = "d5d5d5d5-0000-4000-8000-00000000000d";
  const ITEM_E = "e6e6e6e6-0000-4000-8000-00000000000e";
  const PLAIN = [item(ITEM_A, 0), item(ITEM_B, 1), item(ITEM_C, 2)];
  const focusInfo = (page: Page) =>
    page.evaluate(() => {
      const el = document.activeElement as HTMLElement;
      return {
        tag: el.tagName,
        id: el.id,
        article: el.closest("article")?.getAttribute("data-testid") ?? null,
      };
    });
  const custom = (id: string, routes: Route[], ready: string, steps: string[] = []): UiState => ({
    id,
    routes,
    ready,
    steps,
  });
  const settle = (page: Page) =>
    page.waitForFunction(() => !document.querySelector('[data-testid="items-refreshing"]'));

  for (const [label, status, body, done] of [
    ["recorded", 201, responseRow("rec-2", "reject", "", 1, ITEM_C), "item-recorded"],
    ["409 conflict", 409, { detail: "review_version_conflict" }, "item-alert"],
    ["refused", 403, { detail: "forbidden" }, "item-alert"],
  ] as const)
    test(`FX1 after a submit (${label}) focus is on record 3's outcome and Tab stays in record 3`, async () => {
      const page = await openState(
        custom(
          `focus ${label}`,
          [...ready(PLAIN), post(RESPONSES(QUEUE), body, status)],
          `[data-testid="item-form-${ITEM_C}"]`,
          [`item-reject-${ITEM_C}`],
        ),
        "en",
        "light",
      );
      try {
        await page.evaluate((c) => {
          (window as unknown as { __c: Element | null }).__c = document.querySelector(
            `[data-testid="item-${c}"]`,
          );
        }, ITEM_C);
        await page.getByTestId(`item-submit-${ITEM_C}`).focus();
        await page.keyboard.press("Enter");
        await page.getByTestId(`${done}-${ITEM_C}`).waitFor({ state: "visible" });
        await settle(page);
        const at = await focusInfo(page);
        expect(at.tag).not.toBe("BODY");
        expect(at.article).toBe(`item-${ITEM_C}`);
        expect(at.id.endsWith(`${ITEM_C}-outcome`)).toBe(true);
        expect(
          await page.evaluate(
            (c) =>
              (window as unknown as { __c: Element | null }).__c ===
              document.querySelector(`[data-testid="item-${c}"]`),
            ITEM_C,
          ),
          "the record stays mounted while the list is re-read",
        ).toBe(true);
        await page.keyboard.press("Tab");
        expect((await focusInfo(page)).article).toBe(`item-${ITEM_C}`);
      } finally {
        await page.close();
      }
    }, 60_000);

  test("FX2 Show more focuses the first new record, and a later submit keeps every shown record", async () => {
    const one = (id: string, pos: number, next: number | null, after: number | null) =>
      get(ITEMS(QUEUE, after), { items: [item(id, pos)], next_after_position: next });
    const page = await openState(
      custom(
        "focus show more",
        [
          get(URLS.queues, { items: [queue(QUEUE, DATASET)], next_after: null }),
          one(ITEM_A, 0, 0, null),
          one(ITEM_B, 1, 1, 0),
          one(ITEM_C, 2, 2, 1),
          one(ITEM_D, 3, 3, 2),
          one(ITEM_E, 4, null, 3),
          post(RESPONSES(QUEUE), responseRow("rec-4", "accept", "", 1, ITEM_E), 201),
        ],
        '[data-testid="items-more"]',
      ),
      "en",
      "light",
    );
    try {
      await page.getByTestId("items-more").focus();
      await page.keyboard.press("Enter");
      await page.getByTestId(`item-${ITEM_E}`).waitFor({ state: "visible" });
      await settle(page);
      const at = await focusInfo(page);
      expect(at.article).toBe(`item-${ITEM_E}`);
      expect(at.tag).toBe("H3");
      await page.getByTestId(`item-accept-${ITEM_E}`).click();
      await page.getByTestId(`item-submit-${ITEM_E}`).focus();
      await page.keyboard.press("Enter");
      await page.getByTestId(`item-recorded-${ITEM_E}`).waitFor({ state: "visible" });
      await settle(page);
      expect(await page.locator('[data-testid^="item-form-"]').count()).toBe(5);
      expect((await focusInfo(page)).article).toBe(`item-${ITEM_E}`);
    } finally {
      await page.close();
    }
  }, 60_000);

  test("FX3 reconcile, a dismissed admin refusal and Check more review queues keep focus off <body>", async () => {
    const page = await openState(find("admin: reconciled"), "en", "light");
    try {
      await settle(page);
      expect((await focusInfo(page)).id.endsWith("-admin-outcome")).toBe(true);
    } finally {
      await page.close();
    }
    const refused = await openState(
      custom(
        "admin refused",
        [
          ...ready(PLAIN),
          get(MY_ROLE, { role: "workspace_admin" }),
          post(RECONCILE(QUEUE), { detail: "forbidden" }, 403),
        ],
        '[data-testid="admin-refused"]',
        ["admin-reconcile"],
      ),
      "en",
      "light",
    );
    try {
      await refused.getByTestId("admin-refused-reload").focus();
      await refused.keyboard.press("Enter");
      await refused.getByTestId("admin-refused").waitFor({ state: "detached" });
      expect((await focusInfo(refused)).tag).toBe("H2");
    } finally {
      await refused.close();
    }
    const OTHER = "f7f7f7f7-0000-4000-8000-00000000000f";
    const cursor = (n: number) => `0000000${n}-0000-4000-8000-000000000000`;
    const scan: Route[] = [
      get(URLS.queues, { items: [queue(OTHER, OTHER)], next_after: cursor(1) }),
      ...[1, 2, 3, 4].map((n) =>
        get(`${URLS.queues}&after=${cursor(n)}`, {
          items: [queue(OTHER, OTHER)],
          next_after: cursor(n + 1),
        }),
      ),
      get(`${URLS.queues}&after=${cursor(5)}`, {
        items: [queue(QUEUE, DATASET)],
        next_after: null,
      }),
      get(ITEMS(QUEUE), { items: PLAIN, next_after_position: null }),
    ];
    const more = await openState(
      custom("queues more", scan, '[data-testid="queues-more"]'),
      "en",
      "light",
    );
    try {
      await more.getByTestId("queues-more").focus();
      await more.keyboard.press("Enter");
      await more.getByTestId("queue-facts").waitFor({ state: "visible" });
      await more.waitForFunction(() => document.activeElement?.tagName === "H2");
      expect((await focusInfo(more)).tag).toBe("H2");
    } finally {
      await more.close();
    }
  }, 90_000);

  test("FX4 after Queue for review, focus is on the queue heading (ready) or the create outcome (refused)", async () => {
    for (const [label, reply, status, tag] of [
      ["ready", queue(QUEUE, DATASET), 201, "H2"],
      ["refused", { detail: "argilla_not_configured" }, 503, "DIV"],
    ] as const) {
      const page = await openState(
        custom(
          `create ${label}`,
          [
            get(URLS.queues, { items: [], next_after: null }),
            post(REVIEWS, reply, status),
            get(ITEMS(QUEUE), { items: PLAIN, next_after_position: null }),
          ],
          '[data-testid="queue-create"]',
        ),
        "en",
        "light",
      );
      try {
        await page.getByTestId("queue-create").focus();
        await page.keyboard.press("Enter");
        await page.waitForFunction(() => document.activeElement !== document.body, null, {
          timeout: 10_000,
        });
        const at = await focusInfo(page);
        expect(at.tag, label).toBe(tag);
        expect(at.id.endsWith(label === "ready" ? "-queue" : "-create-outcome"), label).toBe(true);
      } finally {
        await page.close();
      }
    }
  }, 60_000);

  test("R2 a pending export in the list reads Queued, never Completed (real browser)", async () => {
    const page = await openState(
      find("export: form and a listed export with a long name"),
      "en",
      "light",
    );
    try {
      const cell = page.getByTestId(`export-status-${EXPORT_PENDING}`);
      expect(await cell.locator('[data-status="queued"]').count()).toBe(1);
      expect(await cell.locator('[data-status="completed"]').count()).toBe(0);
      expect(await cell.innerText()).not.toContain("Completed");
    } finally {
      await page.close();
    }
  }, 60_000);

  test("P4-F2 while a decision is in flight focus stays on its button and the record announces it", async () => {
    for (const locale of ["en", "ar"] as Locale[]) {
      const page = await openState(
        custom(
          `in flight ${locale}`,
          [...ready(PLAIN), { method: "POST", path: RESPONSES(QUEUE), pending: true }],
          `[data-testid="item-form-${ITEM_C}"]`,
          [`item-reject-${ITEM_C}`],
        ),
        locale,
        "light",
      );
      try {
        await page.evaluate(() => {
          const w = window as unknown as { __posts: number; fetch: typeof fetch };
          const real = w.fetch;
          w.__posts = 0;
          w.fetch = ((u: RequestInfo, i?: RequestInit) => {
            if (i?.method === "POST") w.__posts++;
            return real(u, i);
          }) as typeof fetch;
        });
        await page.getByTestId(`item-submit-${ITEM_C}`).focus();
        await page.keyboard.press("Enter");
        await page.getByTestId(`item-busy-${ITEM_C}`).waitFor({ state: "visible" });
        const at = await page.evaluate(() => {
          const el = document.activeElement as HTMLElement;
          return {
            testid: el.getAttribute("data-testid"),
            ariaDisabled: el.getAttribute("aria-disabled"),
            // Not natively disabled: some browsers move focus to <body> from a focused button
            // that becomes disabled, so this cannot depend on the Chromium build.
            nativeDisabled: (el as HTMLButtonElement).disabled,
          };
        });
        expect(at, locale).toEqual({
          testid: `item-submit-${ITEM_C}`,
          ariaDisabled: "true",
          nativeDisabled: false,
        });
        const busy = page.getByTestId(`item-busy-${ITEM_C}`);
        expect(await busy.getAttribute("role")).toBe("status");
        // pressing again (Enter and Space) while in flight sends nothing more
        await page.keyboard.press("Enter");
        await page.keyboard.press("Space");
        await page.waitForTimeout(50);
        expect(
          await page.evaluate(() => (window as unknown as { __posts: number }).__posts),
          locale,
        ).toBe(1);
      } finally {
        await page.close();
      }
    }
  }, 60_000);

  test("P4-F6 Sync reviewers: keyboard-reachable confirm; Escape returns focus to Sync; confirm moves it to the outcome", async () => {
    for (const locale of ["en", "ar"] as Locale[]) {
      const page = await openState(
        custom(
          `sync ${locale}`,
          [
            ...ready(PLAIN),
            get(MY_ROLE, { role: "organization_admin" }),
            post(SYNC, { members: 3, removed: 1, revoked: 1, revocations_completed: 1 }),
          ],
          '[data-testid="admin-sync"]',
        ),
        locale,
        "light",
      );
      try {
        // A double Enter on Sync never revokes: the dialog opens on Cancel (least destructive).
        await page.getByTestId("admin-sync").focus();
        await page.keyboard.press("Enter");
        await page.getByRole("alertdialog").waitFor({ state: "visible" });
        await page.waitForFunction(
          () => document.activeElement?.getAttribute("data-testid") === "sync-cancel",
        );
        await page.keyboard.press("Enter");
        await page.getByRole("alertdialog").waitFor({ state: "detached" });
        await page.waitForTimeout(100);
        expect(await page.getByTestId("admin-synced").count(), locale).toBe(0);
        await page.getByTestId("admin-sync").focus();
        await page.keyboard.press("Enter");
        await page.getByRole("alertdialog").waitFor({ state: "visible" });
        const inDialog = () =>
          page.evaluate(() => Boolean(document.activeElement?.closest('[role="alertdialog"]')));
        expect(await inDialog(), locale).toBe(true);
        await page.keyboard.press("Escape");
        await page.getByRole("alertdialog").waitFor({ state: "detached" });
        await page
          .waitForFunction(
            () => document.activeElement?.getAttribute("data-testid") === "admin-sync",
            null,
            { timeout: 5_000 },
          )
          .catch(async () => {
            const at = await page.evaluate(
              () =>
                `${document.activeElement?.tagName}|${document.activeElement?.getAttribute("data-testid")}|${document.activeElement?.id}`,
            );
            throw new Error(`${locale}: focus after Escape is ${at}, not admin-sync`);
          });
        await page.keyboard.press("Enter");
        await page.getByTestId("sync-confirm").waitFor({ state: "visible" });
        await page.getByTestId("sync-confirm").focus();
        await page.keyboard.press("Enter");
        await page.getByTestId("admin-synced").waitFor({ state: "visible" });
        await page.waitForFunction(() => document.activeElement?.id.endsWith("-admin-outcome"));
      } finally {
        await page.close();
      }
    }
  }, 60_000);

  test("P4 the export confirm dialog opens on Cancel: a double Enter never starts the export", async () => {
    const page = await openState(find("export: confirm dialog"), "en", "light");
    try {
      await page.waitForFunction(
        () => document.activeElement?.getAttribute("data-testid") === "export-cancel",
      );
      await page.keyboard.press("Enter");
      await page.getByTestId("export-confirm").waitFor({ state: "detached" });
      await page.waitForTimeout(100);
      expect(await page.getByTestId("export-pending").count()).toBe(0);
      expect(await page.getByTestId("export-done").count()).toBe(0);
    } finally {
      await page.close();
    }
  }, 60_000);

  test("P4-E14 focus is on the export outcome after Confirm and after Resume, never <body>", async () => {
    const outcomeFocused = (page: Page) =>
      page.waitForFunction(
        () => document.activeElement?.getAttribute("data-testid") === "export-outcome",
        null,
        { timeout: 5_000 },
      );
    const failed = await openState(find("export: failed"), "en", "light");
    try {
      await outcomeFocused(failed);
    } finally {
      await failed.close();
    }
    const pending = await openState(find("export: pending, resumable"), "en", "light");
    try {
      // The Resume request stays in flight: focus must already be on the outcome region,
      // not on <body> where the unmounted Resume button would leave it.
      await pending.evaluate(() => {
        const w = window as unknown as { fetch: typeof fetch };
        const real = w.fetch;
        w.fetch = ((u: RequestInfo, i?: RequestInit) =>
          i?.method === "POST"
            ? new Promise<Response>(() => undefined)
            : real(u, i)) as typeof fetch;
      });
      await pending.getByTestId("export-resume").focus();
      await pending.keyboard.press("Enter");
      await pending.getByTestId("export-pending").waitFor({ state: "visible" });
      await outcomeFocused(pending);
    } finally {
      await pending.close();
    }
  }, 60_000);

  test("under ar no English word outside user data (product name Argilla aside)", async () => {
    for (const id of [
      "records with long text, masked and drift",
      "blocked: argilla not configured",
      "decision conflict",
      "export: form and a listed export with a long name",
      "export: confirm dialog",
      "export: pending, resumable",
      "export: failed",
      "export: done",
      "export: refused",
      "export: unbound reply",
      "export: list partial",
      "admin: sync confirm",
    ]) {
      const page = await openState(find(id), "ar", "light");
      try {
        const text = await page.evaluate((root) => {
          const clone = document
            .querySelector(`[data-testid="${root}"]`)!
            .cloneNode(true) as HTMLElement;
          clone.querySelectorAll("bdi, style").forEach((b) => b.remove());
          // A dialog renders in a portal outside the root: read it too.
          const dialogs = Array.from(
            document.querySelectorAll('[role="alertdialog"], [role="dialog"]'),
          )
            .map((d) => {
              const c = d.cloneNode(true) as HTMLElement;
              c.querySelectorAll("bdi, style").forEach((b) => b.remove());
              return c.textContent ?? "";
            })
            .join(" ");
          return `${clone.innerText} ${dialogs}`;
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
      expect(
        await page.evaluate(() => !!document.activeElement?.closest('[role="alertdialog"]')),
      ).toBe(true);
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
