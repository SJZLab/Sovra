// FTF-H029-P0-F1 (LIVE-APP-UNSTYLED): proof on the REAL production build, not the test harness.
//
// `next build` + `next start` serve apps/web exactly as a deployment would; a stub API on
// 127.0.0.1 (the build's NEXT_PUBLIC_API_BASE_URL) answers the report and review screens from the
// FTF-0520 fixtures. Real Chromium then reads COMPUTED styles, light and dark, on "/",
// dataset-report and dataset-review: the body font and colours come from styles/tokens.css, the
// primary and danger buttons have their token fills and differ from the secondary, the focus ring
// is the token ring (>= 2 px, >= 3:1 against the page), and dark mode applies. Without
// `import "../styles/tokens.css"` in pages/_app.tsx none of that holds (the button fills are
// `var(--color-…)` and resolve to nothing). It also checks the pre-rendered `<html lang>` and walks
// "/" -> report (ar) -> review -> back to the report, staying Arabic.
import { spawn, spawnSync, type ChildProcess } from "node:child_process";
import { createServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { resolve } from "node:path";

import { chromium, type Browser, type Page } from "@playwright/test";
import { afterAll, beforeAll, describe, expect, test } from "vitest";

import { browserLaunchOptions } from "../support/browser_launch";
import {
  DATASET,
  ITEM_A,
  ITEMS,
  MY_ROLE,
  ORG,
  PROJECT,
  QUEUE,
  RESULT_DATASET,
  fullRoutes,
  item,
} from "../support/ftf_0520_fixtures";

const WEB = resolve(__dirname, "../..");
const NEXT_BIN = resolve(WEB, "node_modules/next/dist/bin/next");

const TOKENS = {
  light: {
    surface: "rgb(255, 255, 255)",
    text: "rgb(15, 23, 42)",
    action: "rgb(29, 78, 216)",
    danger: "rgb(185, 28, 28)",
    focus: "rgb(29, 78, 216)",
  },
  dark: {
    surface: "rgb(15, 23, 42)",
    text: "rgb(248, 250, 252)",
    action: "rgb(147, 197, 253)",
    danger: "rgb(252, 165, 165)",
    focus: "rgb(147, 197, 253)",
  },
} as const;
type Scheme = keyof typeof TOKENS;

let api: Server;
let web: ChildProcess | undefined;
let browser: Browser;
let base = "";
export let buildSeconds = 0;

function listen(server: Server): Promise<number> {
  return new Promise((ok) =>
    server.listen(0, "127.0.0.1", () => ok((server.address() as AddressInfo).port)),
  );
}

async function freePort(): Promise<number> {
  const s = createServer();
  const port = await listen(s);
  await new Promise((ok) => s.close(ok));
  return port;
}

beforeAll(async () => {
  const routes: Record<string, [number, unknown]> = {
    ...fullRoutes(),
    [ITEMS(QUEUE)]: [200, { items: [item(ITEM_A, 1)], next_after_position: null }],
    [MY_ROLE]: [200, { role: "organization_admin" }],
  };
  api = createServer((req, res) => {
    const origin = req.headers.origin ?? "*";
    res.setHeader("Access-Control-Allow-Origin", origin);
    res.setHeader("Access-Control-Allow-Credentials", "true");
    res.setHeader("Access-Control-Allow-Headers", "content-type, idempotency-key");
    res.setHeader("Access-Control-Allow-Methods", "GET, POST, OPTIONS");
    res.setHeader("Vary", "Origin");
    if (req.method === "OPTIONS") {
      res.writeHead(204).end();
      return;
    }
    const hit = req.method === "GET" ? routes[req.url ?? ""] : undefined;
    const [status, body] = hit ?? [404, { detail: "not_found" }];
    res.writeHead(status, { "content-type": "application/json" }).end(JSON.stringify(body));
  });
  const apiPort = await listen(api);
  const env = {
    ...process.env,
    NEXT_PUBLIC_API_BASE_URL: `http://127.0.0.1:${apiPort}`,
    NEXT_TELEMETRY_DISABLED: "1",
  };
  const started = Date.now();
  const build = spawnSync(process.execPath, [NEXT_BIN, "build"], {
    cwd: WEB,
    env,
    encoding: "utf8",
  });
  buildSeconds = (Date.now() - started) / 1000;
  if (build.status !== 0) throw new Error(`next build failed:\n${build.stdout}\n${build.stderr}`);
  const port = await freePort();
  base = `http://127.0.0.1:${port}`;
  web = spawn(process.execPath, [NEXT_BIN, "start", "-p", String(port), "-H", "127.0.0.1"], {
    cwd: WEB,
    env,
    stdio: "ignore",
  });
  for (let i = 0; ; i++) {
    try {
      if ((await fetch(`${base}/`)).ok) break;
    } catch {
      /* not up yet */
    }
    if (i > 120) throw new Error("next start did not answer");
    await new Promise((r) => setTimeout(r, 250));
  }
  browser = await chromium.launch(browserLaunchOptions());
});

afterAll(async () => {
  await browser?.close();
  web?.kill("SIGTERM");
  await new Promise((ok) => (api ? api.close(ok) : ok(undefined)));
});

const q = (dataset: string, extra = "") =>
  `organizationId=${ORG}&projectId=${PROJECT}&datasetId=${dataset}${extra}`;

async function open(scheme: Scheme, path: string, ready: string): Promise<Page> {
  const context = await browser.newContext({
    colorScheme: scheme,
    viewport: { width: 1280, height: 900 },
  });
  const page = await context.newPage();
  await page.goto(`${base}${path}`);
  await page.waitForSelector(ready, { timeout: 30_000 });
  return page;
}

const rgb = (c: string): number[] => (c.match(/[\d.]+/g) ?? []).slice(0, 3).map(Number);
function luminance([r, g, b]: number[]): number {
  const lin = (v: number) => ((v /= 255) <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
  return 0.2126 * lin(r!) + 0.7152 * lin(g!) + 0.0722 * lin(b!);
}
function contrast(a: string, b: string): number {
  const [x, y] = [luminance(rgb(a)), luminance(rgb(b))].sort((m, n) => n - m);
  return (x! + 0.05) / (y! + 0.05);
}

async function bodyStyle(page: Page) {
  return page.evaluate(() => {
    const s = getComputedStyle(document.body);
    return { font: s.fontFamily, size: s.fontSize, bg: s.backgroundColor, color: s.color };
  });
}

async function fill(page: Page, testId: string) {
  return page.getByTestId(testId).evaluate((el) => {
    const s = getComputedStyle(el);
    return { bg: s.backgroundColor, border: s.borderTopColor };
  });
}

/** Tab to the first focusable control and read the ring the browser actually paints. */
async function focusRing(page: Page) {
  await page.locator("body").click({ position: { x: 1, y: 1 } });
  await page.keyboard.press("Tab");
  return page.evaluate(() => {
    const el = document.activeElement as HTMLElement;
    const s = getComputedStyle(el);
    return {
      tag: el.tagName,
      style: s.outlineStyle,
      width: parseFloat(s.outlineWidth),
      color: s.outlineColor,
    };
  });
}

async function expectTokens(page: Page, scheme: Scheme, where: string) {
  const t = TOKENS[scheme];
  const body = await bodyStyle(page);
  expect(body.font, `${where} font`).toContain("system-ui");
  expect(body.size, `${where} size`).toBe("14px");
  expect(body.bg, `${where} background`).toBe(t.surface);
  expect(body.color, `${where} text`).toBe(t.text);
  const ring = await focusRing(page);
  expect(ring.tag, `${where} focused`).not.toBe("BODY");
  expect(ring.style, `${where} ring style`).toBe("solid");
  expect(ring.width, `${where} ring width`).toBeGreaterThanOrEqual(2);
  expect(ring.color, `${where} ring colour`).toBe(t.focus);
  expect(contrast(ring.color, t.surface), `${where} ring contrast`).toBeGreaterThanOrEqual(3);
}

describe.each(["light", "dark"] as const)("real build, %s", (scheme) => {
  const t = TOKENS[scheme];

  test(`"/" takes its font, colours and focus ring from the tokens`, async () => {
    const page = await open(scheme, "/", "h1");
    await expectTokens(page, scheme, "/");
    await page.context().close();
  });

  test("dataset-report takes its font, colours and focus ring from the tokens", async () => {
    const page = await open(scheme, `/dataset-report?${q(DATASET)}`, '[data-testid="link-review"]');
    await expectTokens(page, scheme, "report");
    await page.context().close();
  });

  test("dataset-review: primary and danger fills are the tokens and differ from the secondary", async () => {
    // No queue for this dataset yet: the primary "create queue" action.
    let page = await open(
      scheme,
      `/dataset-review?${q(RESULT_DATASET)}`,
      '[data-testid="queue-create"]',
    );
    await expectTokens(page, scheme, "review");
    const primary = await fill(page, "queue-create");
    expect(primary.bg).toBe(t.action);
    await page.context().close();
    // An administrator's reviewer sync: the danger confirm beside the secondary Cancel.
    page = await open(scheme, `/dataset-review?${q(DATASET)}`, '[data-testid="admin-sync"]');
    const secondary = await fill(page, "admin-sync");
    await page.getByTestId("admin-sync").click();
    await page.waitForSelector('[data-testid="sync-confirm"]');
    const danger = await fill(page, "sync-confirm");
    expect(danger.bg).toBe(t.danger);
    expect(secondary.bg).toBe("rgba(0, 0, 0, 0)");
    expect(danger.bg).not.toBe(secondary.bg);
    expect(primary.bg).not.toBe(secondary.bg);
    expect(primary.bg).not.toBe(danger.bg);
    await page.context().close();
  });
});

test("the pre-rendered HTML declares its language before any script runs", async () => {
  const html = await (await fetch(`${base}/`)).text();
  expect(html).toMatch(/<html lang="en" dir="ltr"/);
});

test('walk: "/" -> report (ar) -> review -> back to the report stays Arabic', async () => {
  const page = await open("light", "/", "h1");
  const form = page.locator('form[action="/dataset-report"]');
  await form.locator('input[name="organizationId"]').fill(ORG);
  await form.locator('input[name="projectId"]').fill(PROJECT);
  await form.locator('input[name="datasetId"]').fill(DATASET);
  await form.locator('select[name="lang"]').selectOption("ar");
  await form.getByRole("button", { name: "Open" }).click();
  const arabic = async (where: string) => {
    await page.waitForFunction(() => document.documentElement.lang === "ar");
    expect(
      await page.evaluate(() => [document.documentElement.lang, document.documentElement.dir]),
      where,
    ).toEqual(["ar", "rtl"]);
    expect(new URL(page.url()).searchParams.get("lang"), where).toBe("ar");
    expect(await page.title(), where).toMatch(/[؀-ۿ].* · Sovra Factory$/);
  };
  await page.waitForSelector('[data-testid="link-review"]');
  await arabic("report");
  await page.getByTestId("link-review").click();
  await page.waitForURL(/\/dataset-review\?/);
  await page.waitForSelector('[data-testid="admin-sync"]');
  await arabic("review");
  await page.locator('nav a[href^="/dataset-report"]').first().click();
  await page.waitForURL(/\/dataset-report\?/);
  await page.waitForSelector('[data-testid="link-review"]');
  await arabic("back to report");
  await page.context().close();
});
