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
import { mkdtempSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import { createServer as createHttpsServer, get as httpsGet } from "node:https";
import type { AddressInfo } from "node:net";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

import { chromium, type Browser, type BrowserContext, type Page } from "@playwright/test";
import { afterAll, afterEach, beforeAll, describe, expect, test } from "vitest";

import { JOURNEYS, LANG_PARAM, journeyLocales } from "../../lib/journeys";
import { M0516 } from "../../components/dataset-factory/strings_0516";
import { browserLaunchOptions } from "../support/browser_launch";
import {
  CANDIDATE,
  CASE_UX,
  CONNECTION_UX,
  DATASET_MAP,
  MANIFEST_UX,
  ORG_UX,
  PROJECT_UX,
  SNAPSHOT_EMPTY,
  SNAPSHOT_UX,
  SUITE_LOCK,
  SUITE_UX,
  UX07_MODES,
  handleUx07,
  resetUx07Mappings,
  ux07,
} from "../support/ux07_stub";

// FTF-H012-P5-F2: what this job exercises, in the dotted form scripts/ci_policy.py `select_jobs`
// reads: the whole production build of apps/web (the built-web URL scan,
// tests/tasks/test_ftf_h027_p3c1a.py, scans every page). Any change under apps/web selects the job.
export const EXERCISES = ["apps.web"];
import { t04a03 } from "../../components/target-application/strings_04a03";
import { t04a04 } from "../../components/target-application/strings_04a04";
import { t04a18 } from "../../components/target-application/strings_04a18";
import { t04a21 } from "../../components/target-application/strings_04a21";
import { t0602 } from "../../components/evaluation-factory/strings_0602";
import { STRINGS_0603 } from "../../components/evaluation-factory/suite_validation_locking";
import { STRINGS_H011 } from "../../components/dataset-factory/dataset_mapping_wizard_ui";
import { walkAction, walkMovedOn, walkMovedOnRefused } from "./ux07_walk";
import { UX07_REGISTRY, sweepParams } from "./ux07_registry";
import { rbacParts } from "../../components/ui/rbac";
import {
  DATASET_F2,
  ISSUE_A,
  ISSUE_B,
  handleIssuesFlow,
  issuesRoutes,
} from "../support/ftf_0516_fixtures";
import {
  CREATED_DATASET,
  FLOW_CONNECTION,
  handleUpload,
  setPartOrigin,
} from "../support/upload_stub";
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
// FTF-0501-F1: long unbroken data the upload screen must wrap, not widen the page with.
const LONG_CODE = `unrecognised_${"x".repeat(100)}_${"y".repeat(60)}`;
const LONG_FILE = `${"z".repeat(160)}.jsonl`;
const NEXT_BIN = resolve(WEB, "node_modules/next/dist/bin/next");
// FTF-R008-P2a (ruling D1): LIVE_BUILD_SERVER=https runs the same suite against the production
// placement's web front door, apps/web/server/https.mjs (TLS at the pod), with the stub API on
// HTTPS too so the page has no mixed content. Unset: `next start`, as the compact placement.
// Any other set value is a misconfigured run, never a silent fall-back to plain `next start`.
const SERVER_MODE = process.env.LIVE_BUILD_SERVER;
if (SERVER_MODE !== undefined && SERVER_MODE !== "https") {
  throw new Error(
    `LIVE_BUILD_SERVER must be unset or exactly "https", not ${JSON.stringify(SERVER_MODE)}`,
  );
}
const HTTPS = SERVER_MODE === "https";
const HTTPS_SERVER = resolve(WEB, "server/https.mjs");
let tls: { cert: string; key: string; certFile: string; keyFile: string } | undefined;

/** A self-signed certificate for 127.0.0.1, made with the runner's openssl. */
function makeCertificate(): NonNullable<typeof tls> {
  const dir = mkdtempSync(join(tmpdir(), "livebuild-tls-"));
  const certFile = join(dir, "cert.pem");
  const keyFile = join(dir, "key.pem");
  const made = spawnSync(
    "openssl",
    [
      "req",
      "-x509",
      "-newkey",
      "rsa:2048",
      "-nodes",
      "-days",
      "1",
      "-keyout",
      keyFile,
      "-out",
      certFile,
      "-subj",
      "/CN=127.0.0.1",
      "-addext",
      "subjectAltName=IP:127.0.0.1",
    ],
    { encoding: "utf8" },
  );
  if (made.status !== 0) throw new Error(`openssl failed: ${made.stderr}`);
  return {
    cert: readFileSync(certFile, "utf8"),
    key: readFileSync(keyFile, "utf8"),
    certFile,
    keyFile,
  };
}

/** GET `url` and read the body; over HTTPS it trusts only this run's certificate. */
function getText(url: string): Promise<{ ok: boolean; text: string }> {
  if (!url.startsWith("https:")) {
    return fetch(url).then(async (r) => ({ ok: r.ok, text: await r.text() }));
  }
  return new Promise((ok, fail) => {
    httpsGet(url, { ca: tls?.cert }, (res) => {
      let text = "";
      res.setEncoding("utf8");
      res.on("data", (c: string) => (text += c));
      res.on("end", () => ok({ ok: (res.statusCode ?? 0) < 400, text }));
    }).on("error", fail);
  });
}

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
/**
 * Every page in this suite opens through here: over HTTPS the front door serves this run's own
 * throwaway certificate, which the browser cannot be told to trust, so certificate errors are
 * ignored for the page (the certificate itself is checked by `getText`, which trusts only it).
 */
function newContext(options: Parameters<Browser["newContext"]>[0] = {}) {
  return browser.newContext({ ...options, ignoreHTTPSErrors: HTTPS }).then(watchPolicy);
}
async function watchPolicy(context: BrowserContext): Promise<BrowserContext> {
  // FTF-H027-P3c-1b: every page of every journey reports a Content-Security-Policy violation two
  // ways -- the browser's own `securitypolicyviolation` event and its console message -- and
  // `afterEach` fails the test on any. The policy is never bypassed for the suite.
  await context.exposeBinding("__cspViolation", (_source, directive: string, blocked: string) => {
    cspViolations.push(`${directive} ${blocked}`);
  });
  await context.addInitScript(() => {
    document.addEventListener("securitypolicyviolation", (e) => {
      (window as unknown as { __cspViolation: (d: string, b: string) => void }).__cspViolation(
        e.violatedDirective,
        e.blockedURI,
      );
    });
  });
  context.on("console", (message) => {
    if (/Content Security Policy/i.test(message.text())) cspConsole.push(message.text());
  });
  return context;
}
/** Violations seen since the last `afterEach`, as "<violated directive> <blocked URI>". */
const cspViolations: string[] = [];
const cspConsole: string[] = [];
/** The storage origins of this run: parts are served from `declared`, never from the API's. */
let storage: { declared: string; undeclared: string } = { declared: "", undeclared: "" };
const extraServers: Server[] = [];
/** The exact policy this run's build must serve (csp.mjs), written out in full. */
const expectedPolicy = (apiOrigin: string, uploadOrigin: string) =>
  "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self'; " +
  `font-src 'self'; connect-src 'self' ${apiOrigin} ${uploadOrigin}; frame-ancestors 'none'; ` +
  "base-uri 'self'; object-src 'none'; form-action 'self'";
let apiOriginOfRun = "";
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
    ...issuesRoutes(),
  };
  // FTF-0501-F1: creating an upload session is refused with a long, unknown, unbroken code.
  const postRoutes: Record<string, [number, unknown]> = {
    [`/api/v1/organizations/${ORG}/projects/${PROJECT}/upload-sessions`]: [
      422,
      { detail: LONG_CODE },
    ],
  };
  if (HTTPS) tls = makeCertificate();
  let apiBase = "";
  const handler = async (req: IncomingMessage, res: ServerResponse) => {
    const origin = req.headers.origin ?? "*";
    res.setHeader("Access-Control-Allow-Origin", origin);
    res.setHeader("Access-Control-Allow-Credentials", "true");
    res.setHeader("Access-Control-Allow-Headers", "content-type, idempotency-key, traceparent");
    res.setHeader("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, OPTIONS");
    res.setHeader("Vary", "Origin");
    if (req.method === "OPTIONS") {
      res.writeHead(204).end();
      return;
    }
    // FTF-0516-F2: the issues screen's live flow (slow report, a second page, decisions).
    if (await handleIssuesFlow(req, res)) return;
    // FTF-UX07: the severity-3 screens' actions, fast / slow / refused.
    if (await handleUx07(req, res)) return;
    // FTF-0501-F3: a whole upload, for sessions created on the flow's own connection.
    if (await handleUpload(req, res, storage.declared)) return;
    const hit = (req.method === "GET" ? routes : postRoutes)[req.url ?? ""];
    const [status, body] = hit ?? [404, { detail: "not_found" }];
    res.writeHead(status, { "content-type": "application/json" }).end(JSON.stringify(body));
  };
  api = tls ? createHttpsServer({ cert: tls.cert, key: tls.key }, handler) : createServer(handler);
  const apiPort = await listen(api);
  apiBase = `${tls ? "https" : "http"}://127.0.0.1:${apiPort}`;
  apiOriginOfRun = apiBase;
  // FTF-H027-P3c-1b: two object-store stand-ins on their own origins. The build declares the
  // first as NEXT_PUBLIC_UPLOAD_ORIGIN; the second is in no policy.
  const origins: string[] = [];
  for (let i = 0; i < 2; i++) {
    const s = tls
      ? createHttpsServer({ cert: tls.cert, key: tls.key }, handler)
      : createServer(handler);
    extraServers.push(s);
    origins.push(`${tls ? "https" : "http"}://127.0.0.1:${await listen(s)}`);
  }
  storage = { declared: origins[0]!, undeclared: origins[1]! };
  const env = {
    ...process.env,
    NEXT_PUBLIC_API_BASE_URL: `${tls ? "https" : "http"}://127.0.0.1:${apiPort}`,
    NEXT_PUBLIC_UPLOAD_ORIGIN: storage.declared,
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
  base = `${tls ? "https" : "http"}://127.0.0.1:${port}`;
  // Read from the environment itself, not from HTTPS: a run CI starts as https must be https.
  if (process.env.LIVE_BUILD_SERVER === "https" && !base.startsWith("https://")) {
    throw new Error("the HTTPS run is not on https://");
  }
  web = tls
    ? spawn(process.execPath, [HTTPS_SERVER], {
        cwd: WEB,
        env: {
          ...env,
          SOVRA_WEB_TLS_CERT_FILE: tls.certFile,
          SOVRA_WEB_TLS_KEY_FILE: tls.keyFile,
          PORT: String(port),
          HOSTNAME: "127.0.0.1",
        },
        stdio: "ignore",
      })
    : spawn(process.execPath, [NEXT_BIN, "start", "-p", String(port), "-H", "127.0.0.1"], {
        cwd: WEB,
        env,
        stdio: "ignore",
      });
  for (let i = 0; ; i++) {
    try {
      if ((await getText(`${base}/`)).ok) break;
    } catch {
      /* not up yet */
    }
    if (i > 120) throw new Error(`${tls ? "the HTTPS front door" : "next start"} did not answer`);
    await new Promise((r) => setTimeout(r, 250));
  }
  browser = await chromium.launch(browserLaunchOptions());
});

afterAll(async () => {
  await browser?.close();
  web?.kill("SIGTERM");
  api?.closeAllConnections();
  for (const s of extraServers) {
    s.closeAllConnections();
    s.close();
  }
  await new Promise((ok) => (api ? api.close(ok) : ok(undefined)));
});

const q = (dataset: string, extra = "") =>
  `organizationId=${ORG}&projectId=${PROJECT}&datasetId=${dataset}${extra}`;

async function open(scheme: Scheme, path: string, ready: string): Promise<Page> {
  const context = await newContext({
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
  const { text: html } = await getText(`${base}/`);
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

// (5) axe (WCAG 2.0/2.1/2.2 A + AA) on the real build, every journey, en and ar, light and dark,
// with the stylesheet loaded. The stub API answers unknown routes 404, so most journeys show their
// refused / blocked state; report and review show their loaded state.
const AXE_SOURCE = readFileSync(resolve(WEB, "node_modules/axe-core/axe.min.js"), "utf8");
const AXE_TAGS = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"];
const sample = (name: string, i: number): string =>
  name === "modelName"
    ? "model-x"
    : name === "securityProfile"
      ? "strict"
      : name === "datasetId"
        ? DATASET
        : name === "organizationId"
          ? ORG
          : name === "projectId"
            ? PROJECT
            : `0000000${i}-0000-4000-8000-00000000000${i}`.slice(-36);

async function axeOn(page: Page): Promise<string[]> {
  // Evaluated through the debugger, not as an inline <script>: the page's policy allows none.
  await page.evaluate(AXE_SOURCE);
  return page.evaluate(async (tags) => {
    const axe = (
      window as unknown as {
        axe: {
          run: (
            c: unknown,
            o: unknown,
          ) => Promise<{ violations: Array<{ id: string; nodes: Array<{ target: string[] }> }> }>;
        };
      }
    ).axe;
    const r = await axe.run(document, { runOnly: { type: "tag", values: tags } });
    return r.violations.map((v) => `${v.id} ${v.nodes.map((n) => n.target.join(" ")).join(", ")}`);
  }, AXE_TAGS);
}

// FTF-LOOP-2-T-F3: the API's sign-in callback sends a sign-in that met a busy database to the
// web origin's "/?login=database_busy" (tests/tasks/test_ftf_loop2t.py part F). On the real build:
// "/" is served by web (200), the busy notice is an announced alert with the shared text in the
// door's language, the address loses `login` (lang kept), a reload shows no stale notice, an
// unknown value shows nothing, and the page stays axe-clean.
test("FTF-LOOP-2-T-F3 real build: a busy sign-in lands on the front door with the notice; the address is cleaned (en and ar)", async () => {
  const BUSY = {
    en: "The service is busy right now and could not finish this. Wait a few seconds, then try again.",
    ar: "الخدمة مشغولة الآن ولم تتمكن من إكمال هذا. انتظر بضع ثوانٍ ثم حاول مرة أخرى.",
  } as const;
  // `main`: Next's own route announcer (outside main) is also role=alert.
  for (const locale of ["en", "ar"] as const) {
    const context = await newContext({ viewport: { width: 390, height: 844 } });
    const page = await context.newPage();
    const suffix = locale === "ar" ? `&${LANG_PARAM}=ar` : "";
    const response = await page.goto(`${base}/?login=database_busy${suffix}`, {
      waitUntil: "networkidle",
    });
    expect(response?.status(), locale).toBe(200);
    const alert = page.locator('main [role="alert"]');
    await expect.poll(() => alert.count(), { timeout: 15_000 }).toBe(1);
    expect(await alert.innerText()).toContain(BUSY[locale]);
    expect(await alert.getAttribute("lang")).toBe(locale);
    await page.waitForURL((u) => !u.searchParams.has("login"));
    const url = new URL(page.url());
    expect(url.pathname).toBe("/");
    expect(url.searchParams.get(LANG_PARAM)).toBe(locale === "ar" ? "ar" : null);
    expect(await alert.count()).toBe(1);
    expect(await page.locator("main").innerText()).not.toContain("database_busy");
    expect(await axeOn(page)).toEqual([]);
    await page.reload({ waitUntil: "networkidle" });
    expect(await page.locator('main [role="alert"]').count()).toBe(0);
    await page.goto(`${base}/?login=%3Cimg%20src%3Dx%3E${suffix}`, { waitUntil: "networkidle" });
    await page.waitForURL((u) => !u.searchParams.has("login"));
    expect(await page.locator('main [role="alert"]').count()).toBe(0);
    expect(await page.locator("main img").count()).toBe(0);
    await context.close();
  }
}, 120_000);

test("(5) axe on the real build: every journey, en and ar, light and dark", async () => {
  const rows: string[] = [];
  const all: string[] = [];
  for (const j of JOURNEYS) {
    for (const locale of ["en", "ar"] as const) {
      for (const scheme of ["light", "dark"] as const) {
        const query = new URLSearchParams(j.params.map((p, i) => [p.name, sample(p.name, i + 1)]));
        query.set(LANG_PARAM, locale);
        const context = await newContext({
          colorScheme: scheme,
          viewport: { width: 1280, height: 900 },
        });
        const page = await context.newPage();
        await page.goto(`${base}/${j.slug}?${query.toString()}`, { waitUntil: "networkidle" });
        const found = await axeOn(page);
        await context.close();
        const shown = journeyLocales(j).includes(locale) ? locale : `${locale}→en`;
        rows.push(
          `| ${j.slug} | ${shown} | ${scheme} | ${found.length === 0 ? "0" : found.join("<br>")} |`,
        );
        for (const f of found) all.push(`${j.slug} ${locale} ${scheme}: ${f}`);
      }
    }
  }
  const table = [
    "| Journey | Locale | Scheme | axe violations |",
    "|---|---|---|---|",
    ...rows,
  ].join("\n");
  if (process.env.SOVRA_AXE_TABLE) writeFileSync(process.env.SOVRA_AXE_TABLE, table);
  // FTF-0501-F1: dataset-upload's unlabelled file input is fixed; nothing may remain anywhere.
  expect(all).toEqual([]);
}, 600_000);

async function size(page: Page, selector: string) {
  return page
    .locator(selector)
    .first()
    .evaluate((el) => {
      const r = el.getBoundingClientRect();
      return { w: r.width, h: r.height };
    });
}

test("(5) the GitHub credential field and the mapping format radios measure >= 24 px (--target-min)", async () => {
  for (const slug of ["github-repositories", "github-branch"]) {
    const page = await open(
      "light",
      `/${slug}?${q(DATASET, `&targetApplicationConnectionId=${QUEUE}`)}`,
      "main",
    );
    await page.waitForLoadState("networkidle");
    expect(
      await page.locator("#github-credential").count(),
      await page.locator("main").innerText(),
    ).toBe(1);
    const box = await size(page, "#github-credential");
    expect(box.h, `${slug} credential height`).toBeGreaterThanOrEqual(24);
    await page.context().close();
  }
  const page = await open(
    "light",
    `/dataset-mapping?${q(DATASET)}`,
    '[data-testid="mapping-step-format"]',
  );
  const radios = page.locator('[data-testid="mapping-step-format"] input[type="radio"]');
  expect(await radios.count()).toBeGreaterThan(0);
  for (let i = 0; i < (await radios.count()); i++) {
    const r = await radios.nth(i).evaluate((el) => el.getBoundingClientRect().toJSON() as DOMRect);
    expect(r.width, `format radio ${i} width`).toBeGreaterThanOrEqual(24);
    expect(r.height, `format radio ${i} height`).toBeGreaterThanOrEqual(24);
  }
  await page.context().close();
});

test("(6) confirm dialogs: the danger Sync confirm differs from Cancel and from the primary; export confirm differs from Cancel", async () => {
  for (const scheme of ["light", "dark"] as const) {
    const t = TOKENS[scheme];
    const page = await open(scheme, `/dataset-review?${q(DATASET)}`, '[data-testid="admin-sync"]');
    await page.getByTestId("admin-sync").click();
    await page.waitForSelector('[data-testid="sync-confirm"]');
    const confirm = await fill(page, "sync-confirm");
    const cancel = await fill(page, "sync-cancel");
    expect(confirm.bg, `${scheme} sync confirm`).toBe(t.danger);
    expect(cancel.bg, `${scheme} sync cancel`).toBe("rgba(0, 0, 0, 0)");
    expect(confirm.bg).not.toBe(t.action);
    await page.getByTestId("sync-cancel").click();
    // The export confirm (a non-destructive create: primary) beside its Cancel.
    await page.getByTestId("export-name").fill("approved-records");
    await page.getByTestId("export-open").click();
    await page.waitForSelector('[data-testid="export-confirm"]');
    const exportConfirm = await fill(page, "export-confirm");
    const exportCancel = await fill(page, "export-cancel");
    expect(exportConfirm.bg, `${scheme} export confirm`).toBe(t.action);
    expect(exportCancel.bg, `${scheme} export cancel`).toBe("rgba(0, 0, 0, 0)");
    await page.context().close();
  }
});

test("FTF-0501-F1 dataset-upload on the real build: the file input is named, axe-clean and fits 390 and 320 px, en and ar, light and dark", async () => {
  for (const locale of ["en", "ar"] as const) {
    for (const scheme of ["light", "dark"] as const) {
      for (const width of [1280, 390, 320]) {
        const context = await newContext({
          colorScheme: scheme,
          viewport: { width, height: 900 },
        });
        const page = await context.newPage();
        await page.goto(
          `${base}/dataset-upload?organizationId=${ORG}&projectId=${PROJECT}&datasetSourceConnectionId=${QUEUE}&lang=${locale}`,
          { waitUntil: "networkidle" },
        );
        const where = `${locale} ${scheme} ${width}px`;
        const name = await page
          .getByTestId("upload-file-input")
          .evaluate((el) => (el as HTMLInputElement).labels?.[0]?.textContent?.trim() ?? "");
        expect(name, where).toBe(locale === "ar" ? "الملف" : "File");
        expect(await page.evaluate(() => document.documentElement.lang), where).toBe(locale);
        expect(await axeOn(page), where).toEqual([]);
        const overflow = await page.evaluate(
          () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
        );
        expect(overflow, `${where} horizontal overflow`).toBeLessThanOrEqual(0);
        await context.close();
      }
    }
  }
}, 300_000);

test("FTF-0501-F1 dataset-upload with long unbroken data (resume banner file name, unknown-code alert) never scrolls sideways at 390/320 px or 200 % zoom, en and ar", async () => {
  const upload = (locale: string) =>
    `${base}/dataset-upload?organizationId=${ORG}&projectId=${PROJECT}&datasetSourceConnectionId=${QUEUE}&lang=${locale}`;
  const draftKey = `sovra.ftf0501.upload-draft.${ORG}.${PROJECT}.${QUEUE}`;
  const draft = JSON.stringify({
    organizationId: ORG,
    projectId: PROJECT,
    datasetSourceConnectionId: QUEUE,
    uploadSessionId: "44444444-4444-4444-4444-444444444444",
    purpose: "training",
    declaredSizeBytes: 5,
    declaredSha256: "a".repeat(64),
    declaredContentType: "application/json",
    fileName: LONG_FILE,
  });
  for (const locale of ["en", "ar"] as const) {
    for (const [width, zoom] of [
      [390, 1],
      [320, 1],
      [640, 2],
    ] as const) {
      const where = `${locale} ${width}px x${zoom}`;
      const sideways = (page: Page) =>
        page.evaluate(
          () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
        );
      const zoomIn = (page: Page) =>
        zoom === 1
          ? Promise.resolve()
          : page.evaluate((z) => {
              (document.body.style as unknown as { zoom: string }).zoom = String(z);
            }, zoom);
      // The resume banner names the draft's file.
      let context = await newContext({ viewport: { width, height: 900 } });
      let page = await context.newPage();
      await page.addInitScript(([k, v]) => window.localStorage.setItem(k!, v!), [draftKey, draft]);
      await page.goto(upload(locale), { waitUntil: "networkidle" });
      await page.waitForSelector('[data-testid="upload-resume-banner"]');
      await zoomIn(page);
      expect(await page.getByTestId("upload-resume-text").innerText(), where).toContain(LONG_FILE);
      expect(await sideways(page), `${where} resume banner`).toBeLessThanOrEqual(0);
      await context.close();
      // Creating the session is refused with an unknown code: the alert shows it.
      context = await newContext({ viewport: { width, height: 900 } });
      page = await context.newPage();
      await page.goto(upload(locale), { waitUntil: "networkidle" });
      await zoomIn(page);
      await page.getByTestId("upload-file-input").setInputFiles({
        name: "data.jsonl",
        mimeType: "application/jsonl",
        buffer: Buffer.from('{"a":1}\n'),
      });
      await page.getByTestId("upload-start-button").click();
      await page.waitForSelector('[data-testid="upload-error-text"]');
      if (locale === "ar")
        expect(await page.getByTestId("upload-error-text").innerText(), where).toContain(LONG_CODE);
      expect(await sideways(page), `${where} unknown-code alert`).toBeLessThanOrEqual(0);
      await context.close();
    }
  }
}, 300_000);

test("FTF-0516-F1 dataset-issues loaded on the real build: no sideways scroll at 320/390/768/1280 or 200 % zoom, Review buttons >= 24 px, axe clean, en and ar", async () => {
  for (const locale of ["en", "ar"] as const) {
    for (const [width, zoom] of [
      [1280, 1],
      [768, 1],
      [390, 1],
      [320, 1],
      [640, 2],
    ] as const) {
      const context = await newContext({
        viewport: { width, height: 900 },
        deviceScaleFactor: zoom,
      });
      const page = await context.newPage();
      await page.goto(`${base}/dataset-issues?${q(DATASET, `&lang=${locale}`)}`, {
        waitUntil: "networkidle",
      });
      if (zoom !== 1)
        await page.evaluate(
          (z) => ((document.body.style as unknown as { zoom: string }).zoom = String(z)),
          zoom,
        );
      await page
        .getByRole("button", {
          name: locale === "ar" ? "تحميل تقرير الجودة" : "Load quality report",
        })
        .click();
      await page.waitForFunction(() => document.querySelectorAll("main li").length >= 5);
      const where = `${locale} ${width}px x${zoom}`;
      const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
      );
      expect(overflow, `${where} sideways scroll`).toBeLessThanOrEqual(0);
      const heights = await page
        // Every native button on the screen: Load report, Review (one per issue), Load more.
        .locator("main button")
        .evaluateAll((els) => els.map((e) => e.getBoundingClientRect().height));
      expect(heights.length, where).toBeGreaterThanOrEqual(5);
      for (const h of heights)
        expect(h, `${where} Review button height`).toBeGreaterThanOrEqual(24);
      expect(await axeOn(page), where).toEqual([]);
      // The decision form's Record decision button too.
      await page.locator("main ul li button").first().click();
      await page.waitForSelector('main button[type="submit"]');
      const submit = await page
        .locator('main button[type="submit"]')
        .evaluate((e) => e.getBoundingClientRect().height);
      expect(submit, `${where} Record decision height`).toBeGreaterThanOrEqual(24);
      expect(
        await page.evaluate(
          () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
        ),
        `${where} sideways scroll with the form open`,
      ).toBeLessThanOrEqual(0);
      await context.close();
    }
  }
}, 300_000);

test("FTF-0516-F2 real build: Load report, Load more and Record decision keep focus while running, move it to the new content after, and announce start and outcome (en and ar)", async () => {
  for (const locale of ["en", "ar"] as const) {
    const context = await newContext({ viewport: { width: 1280, height: 900 } });
    const page = await context.newPage();
    await page.goto(`${base}/dataset-issues?${q(DATASET_F2, `&lang=${locale}`)}`, {
      waitUntil: "networkidle",
    });
    const active = () =>
      page.evaluate(() => {
        const el = document.activeElement;
        if (!el || el === document.body) return "BODY";
        return (
          el.getAttribute("data-testid") ??
          `${el.tagName}${el.getAttribute("aria-busy") === "true" ? "[busy]" : ""}`
        );
      });
    const said = () => page.getByTestId("issues-status").textContent();
    const where = (step: string) => `${locale}: ${step}`;
    // The announcer is a polite live region, hidden only visually (FTF-0516-F2 r1 C).
    const live = await page.getByTestId("issues-status").evaluate((el) => {
      const cs = getComputedStyle(el);
      return [
        el.getAttribute("role"),
        el.getAttribute("aria-live"),
        el.closest('[aria-hidden="true"],[inert]') === null,
        cs.display !== "none" && cs.visibility !== "hidden",
        el.getBoundingClientRect().width <= 1,
      ].join("|");
    });
    expect(live, where("announcer")).toBe("status|polite|true|true|true");
    // Load quality report: focus stays on the busy button while it runs (> 1 s), the start is
    // announced, then focus lands on the report heading and the outcome is announced.
    await page.getByRole("button", { name: M0516.loadReport[locale] }).focus();
    await page.keyboard.press("Enter");
    await expect.poll(active, { message: where("Load: busy") }).toBe("BUTTON[busy]");
    await expect
      .poll(said, { message: where("Load: start said"), timeout: 3000, interval: 50 })
      .toBe(M0516.loading[locale]);
    expect(await active(), where("Load: still on the button")).toBe("BUTTON[busy]");
    await expect
      .poll(active, { message: where("Load: done"), timeout: 5000 })
      .toBe("report-heading");
    expect(await said()).toBe(
      M0516.reportLoaded[locale].replace(
        "{n}",
        locale === "ar" ? new Intl.NumberFormat("ar").format(1) : "1",
      ),
    );
    // Load more: focus stays, then the first appended issue takes it.
    await page.getByRole("button", { name: M0516.loadMore[locale] }).focus();
    await page.keyboard.press("Enter");
    await expect.poll(active, { message: where("Load more: busy") }).toBe("BUTTON[busy]");
    await expect
      .poll(active, { message: where("Load more: done"), timeout: 5000 })
      .toBe(`issue-${ISSUE_B}`);
    expect(await said()).toBe(
      M0516.moreLoaded[locale].replace(
        "{n}",
        locale === "ar" ? new Intl.NumberFormat("ar").format(1) : "1",
      ),
    );
    // Record decision: focus stays on the busy submit, then the recorded outcome takes it.
    await page.locator(`[data-testid="issue-${ISSUE_A}"] button`).click();
    await page.locator("form textarea").fill("removed the leaked row");
    await page.locator('form input[type="checkbox"]').first().check();
    await page.locator('form button[type="submit"]').focus();
    await page.keyboard.press("Enter");
    await expect.poll(active, { message: where("Record: busy") }).toBe("BUTTON[busy]");
    await expect
      .poll(active, { message: where("Record: done"), timeout: 5000 })
      .toBe("recorded-decision");
    expect(await page.getByTestId("recorded-decision").getAttribute("role")).toBe("status");
    // A refused decision: focus goes to the alert. (First let the reload after the recorded
    // decision finish: it replaces the list with the report's first page.)
    await page.waitForSelector('section > button[aria-busy="true"]', { state: "detached" });
    await page.locator(`[data-testid="issue-${ISSUE_A}"] button`).click();
    await page.locator("form textarea").fill("refuse");
    await page.locator('form input[type="checkbox"]').first().check();
    await page.locator('form button[type="submit"]').focus();
    await page.keyboard.press("Enter");
    await expect
      .poll(active, { message: where("Record refused"), timeout: 5000 })
      .toBe("issues-error");
    expect(await page.getByTestId("issues-error").getAttribute("role")).toBe("alert");
    // The residual-risk disclosure: labelled in the page's language, the server text in English.
    expect(await page.getByTestId("residual-risk").innerText()).toContain(
      M0516.residualRiskLabel[locale],
    );
    expect(await page.getByTestId("residual-risk-text").getAttribute("lang")).toBe("en");
    expect(await axeOn(page), where("axe")).toEqual([]);
    // The report screen shows the same disclosure: labelled, the server text marked English.
    await page.goto(`${base}/dataset-report?${q(DATASET, `&lang=${locale}`)}`, {
      waitUntil: "networkidle",
    });
    await page.waitForSelector('[data-testid="quality-residual"]');
    expect(await page.locator('[data-testid="quality-residual"] bdi').getAttribute("lang")).toBe(
      "en",
    );
    expect(
      await page.evaluate(
        () =>
          document.querySelector('[data-testid="quality-residual"]')?.previousElementSibling
            ?.textContent,
      ),
    ).toBe(
      locale === "ar"
        ? "إفصاح المخاطر المتبقية (نص الخادم بالإنجليزية)"
        : "Residual-risk disclosure (server text)",
    );
    await context.close();
  }
}, 120_000);

// FTF-UX07 (PR A): each severity-3 screen's actions on the real build, in the three cases.
const uxQuery = (locale: string) =>
  `organizationId=${ORG_UX}&projectId=${PROJECT_UX}&lang=${locale}`;

test("FTF-UX07 FTF-04A03 real build: Load repositories and Load more keep focus while busy, land on the new list, and announce the result (fast, slow, refused; en and ar)", async () => {
  for (const locale of ["en", "ar"] as const) {
    for (const mode of UX07_MODES) {
      const context = await newContext({ viewport: { width: 1280, height: 900 } });
      const page = await context.newPage();
      await page.goto(`${base}/github-repositories?${uxQuery(locale)}`, {
        waitUntil: "networkidle",
      });
      await page.getByTestId("github-credential-input").fill("ghs_token");
      const where = `04A03 ${locale}`;
      await walkAction(page, {
        where: `${where} Load repositories`,
        mode,
        trigger: page.getByTestId("github-load-repositories-button"),
        status: "github-repository-status",
        start: t04a03("loadingRepositories", locale),
        result: t04a03("loadedResult", locale, { count: 1 }),
        focusOk: "github-repository-list-note",
        focusRefused: "github-repository-error",
      });
      if (mode !== "refuse") {
        await walkAction(page, {
          where: `${where} Load more`,
          mode,
          trigger: page.getByTestId("github-load-more-button"),
          status: "github-repository-status",
          start: t04a03("loadingRepositories", locale),
          result: t04a03("moreResult", locale, { count: 1 }),
          focusOk: "github-repository-option-acme/repo-2",
          focusRefused: "github-repository-error",
        });
      }
      if (mode === "fast") {
        // Moved on: into the token field of the same form, and to a control outside the screen.
        for (const elsewhere of [page.getByTestId("github-credential-input"), undefined]) {
          await walkMovedOn(page, {
            where: `${where} Load repositories`,
            trigger: page.getByTestId("github-load-repositories-button"),
            status: "github-repository-status",
            result: t04a03("loadedResult", locale, { count: 1 }),
            elsewhere,
          });
        }
      }
      expect(await axeOn(page), `${where} ${mode}: axe`).toEqual([]);
      await context.close();
    }
  }
}, 180_000);

test("FTF-UX07 FTF-04A04 real build: Load branches, Load more and Resolve keep focus while busy, land on the new content, and announce the result (fast, slow, refused; en and ar)", async () => {
  for (const locale of ["en", "ar"] as const) {
    for (const mode of UX07_MODES) {
      const context = await newContext({ viewport: { width: 1280, height: 900 } });
      const page = await context.newPage();
      await page.goto(
        `${base}/github-branch?${uxQuery(locale)}&targetApplicationConnectionId=${PROJECT_UX}`,
        { waitUntil: "networkidle" },
      );
      // Step 1 (repository) always succeeds; the walk below sets the mode for step 2.
      ux07.mode = "fast";
      await page.getByTestId("github-credential-input").fill("ghs_token");
      await page.getByTestId("github-load-repositories-button").click();
      await page.getByTestId("github-repository-option-acme/repo-1").click();
      await page.waitForSelector('[data-testid="github-load-branches-button"]');
      const where = `04A04 ${locale}`;
      const common = {
        mode,
        status: "github-branch-status",
        focusRefused: "github-branch-ref-error",
      };
      await walkAction(page, {
        ...common,
        where: `${where} Load branches`,
        trigger: page.getByTestId("github-load-branches-button"),
        start: t04a04("loadingBranches", locale),
        result: t04a04("branchesResult", locale, { count: 1 }),
        focusOk: "github-branch-list",
      });
      if (mode !== "refuse") {
        await walkAction(page, {
          ...common,
          where: `${where} Load more`,
          trigger: page.getByTestId("github-branch-load-more-button"),
          start: t04a04("loadingBranches", locale),
          result: t04a04("moreBranchesResult", locale, { count: 1 }),
          focusOk: "github-branch-option-branch-2",
        });
      }
      await page.getByTestId("github-ref-input").fill("main");
      await walkAction(page, {
        ...common,
        where: `${where} Resolve`,
        trigger: page.getByTestId("github-resolve-ref-button"),
        start: t04a04("resolving", locale),
        result: t04a04("resolvedResult", locale),
        focusOk: "github-resolved-ref-notice",
      });
      if (mode === "fast") {
        // Moved on: into the ref field, and to a control outside the screen.
        for (const elsewhere of [page.getByTestId("github-ref-input"), undefined]) {
          await walkMovedOn(page, {
            where: `${where} Load branches`,
            trigger: page.getByTestId("github-load-branches-button"),
            status: "github-branch-status",
            result: t04a04("branchesResult", locale, { count: 1 }),
            elsewhere,
          });
        }
        await walkMovedOn(page, {
          where: `${where} Resolve`,
          trigger: page.getByTestId("github-resolve-ref-button"),
          status: "github-branch-status",
          result: t04a04("resolvedResult", locale),
          elsewhere: page.getByTestId("github-ref-input"),
        });
      }
      expect(await axeOn(page), `${where} ${mode}: axe`).toEqual([]);
      await context.close();
    }
  }
}, 180_000);

test("FTF-UX07 FTF-04A18 real build: Load, Reload (empty) and Select keep focus while busy, land on the new content, and announce the result (fast, slow, refused; en and ar)", async () => {
  for (const locale of ["en", "ar"] as const) {
    for (const mode of UX07_MODES) {
      const context = await newContext({ viewport: { width: 1280, height: 900 } });
      const page = await context.newPage();
      const where = `04A18 ${locale}`;
      const common = {
        mode,
        status: "candidate-status",
        start: t04a18("loadingCandidates", locale),
        focusRefused: "candidate-selection-error",
      };
      const go = (snapshot: string) =>
        page.goto(
          `${base}/candidate-selection?${uxQuery(locale)}&connectionId=${CONNECTION_UX}&snapshotId=${snapshot}`,
          { waitUntil: "networkidle" },
        );
      await go(SNAPSHOT_UX);
      await walkAction(page, {
        ...common,
        where: `${where} Load`,
        trigger: page.getByTestId("candidate-load-button"),
        result: t04a18("candidatesResult", locale, { count: 1 }),
        focusOk: "candidate-list",
      });
      if (mode !== "refuse") {
        await walkAction(page, {
          ...common,
          where: `${where} Select`,
          trigger: page.getByTestId(`candidate-select-button-${CANDIDATE}`),
          start: t04a18("selectingCandidate", locale),
          result: t04a18("selectionResult", locale),
          focusOk: "candidate-selection-confirmation",
        });
        expect(await axeOn(page), `${where} ${mode}: axe`).toEqual([]);
        // Select refused: a stale snapshot.
        ux07.mode = "refuse";
        await walkAction(page, {
          ...common,
          mode: "refuse",
          where: `${where} Select (${mode} list)`,
          trigger: page.getByTestId(`candidate-select-button-${CANDIDATE}`),
          start: t04a18("selectingCandidate", locale),
          result: "",
          focusOk: "candidate-selection-confirmation",
        });
      }
      // The empty state's Reload stays mounted while it runs and keeps focus.
      await go(SNAPSHOT_EMPTY);
      ux07.mode = "fast";
      await page.getByTestId("candidate-load-button").click();
      await page.waitForSelector('[data-testid="candidate-reload-button"]');
      await walkAction(page, {
        ...common,
        where: `${where} Reload (empty)`,
        trigger: page.getByTestId("candidate-reload-button"),
        busyOn: "candidate-load-button",
        result: t04a18("candidatesResult", locale, { count: 0 }),
        focusOk: "candidate-empty",
      });
      if (mode === "fast") {
        await walkMovedOn(page, {
          where: `${where} Load`,
          trigger: page.getByTestId("candidate-load-button"),
          status: "candidate-status",
          result: t04a18("candidatesResult", locale, { count: 0 }),
        });
      }
      expect(await axeOn(page), `${where} ${mode} empty: axe`).toEqual([]);
      await context.close();
    }
  }
}, 240_000);

test("FTF-0501-F3 real build: every upload step takes focus and is announced; the end offers a way on (en and ar)", async () => {
  for (const locale of ["en", "ar"] as const) {
    const context = await newContext({ viewport: { width: 1280, height: 900 } });
    const page = await context.newPage();
    await page.goto(
      `${base}/dataset-upload?organizationId=${ORG}&projectId=${PROJECT}&datasetSourceConnectionId=${FLOW_CONNECTION}&lang=${locale}`,
      { waitUntil: "networkidle" },
    );
    // Record what the progress live region says, as a screen reader would hear it.
    await page.evaluate(() => {
      const w = window as unknown as { __said: string[] };
      w.__said = [];
      new MutationObserver(() => {
        const el = document.querySelector('[data-testid="upload-progress-announce"]');
        const text = el?.getAttribute("role") === "status" ? (el.textContent ?? "") : "";
        if (text && w.__said[w.__said.length - 1] !== text) w.__said.push(text);
      }).observe(document.body, { subtree: true, childList: true, characterData: true });
    });
    const active = () =>
      page.evaluate(() => document.activeElement?.getAttribute("data-testid") ?? "BODY");
    const where = (step: string) => `${locale}: ${step}`;
    await page.getByTestId("upload-file-input").setInputFiles({
      name: "data.jsonl",
      mimeType: "application/jsonl",
      // 66 bytes: 17 parts of 4 -- enough that announcing every part (17) breaks the <= 5 rule.
      buffer: Buffer.from("0123456789abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOPQRST"),
    });
    await page.getByTestId("upload-start-button").focus();
    await page.keyboard.press("Enter");
    await expect.poll(active, { message: where("Start") }).toBe("upload-progress-text");
    expect(await page.getByTestId("upload-progress").getAttribute("aria-busy")).toBe("true");
    await expect
      .poll(active, { message: where("all parts"), timeout: 10_000 })
      .toBe("upload-all-parts-uploaded");
    expect(await page.getByTestId("upload-all-parts-uploaded").getAttribute("role")).toBe("status");
    const said = await page.evaluate(() => (window as unknown as { __said: string[] }).__said);
    expect(said.length, where(said.join(" | "))).toBeGreaterThanOrEqual(2);
    expect(said.length, where(said.join(" | "))).toBeLessThanOrEqual(5);
    await page.getByTestId("upload-dataset-name-input").fill("my-dataset");
    await page.getByTestId("upload-finalize-button").focus();
    await page.keyboard.press("Enter");
    await expect.poll(active, { message: where("Finalize") }).toBe("upload-finalizing-text");
    expect(await page.getByTestId("upload-finalizing-text").getAttribute("role")).toBe("status");
    await expect.poll(active, { message: where("accepted") }).toBe("upload-accepted-text");
    // Not a dead end: the report link (keeping the language) and a new upload, by keyboard.
    const href = await page.getByTestId("upload-open-report").getAttribute("href");
    expect(href, where("report link")).toContain(`datasetId=${CREATED_DATASET}`);
    if (locale === "ar") expect(href).toContain("lang=ar");
    await page.keyboard.press("Tab");
    expect(await active(), where("Tab after accepted")).toBe("upload-open-report");
    await page.keyboard.press("Tab");
    expect(await active()).toBe("upload-new-button");
    await page.keyboard.press("Enter");
    await expect.poll(active, { message: where("new upload") }).toBe("upload-purpose-select");
    expect(await axeOn(page), where("axe")).toEqual([]);
    await context.close();
  }
}, 120_000);

test("FTF-0516-F2 r1 real build: a Load more that finishes after the user moved to the rationale never takes focus; typing is not lost (en and ar)", async () => {
  for (const locale of ["en", "ar"] as const) {
    const context = await newContext({ viewport: { width: 1280, height: 900 } });
    const page = await context.newPage();
    await page.goto(`${base}/dataset-issues?${q(DATASET_F2, `&lang=${locale}`)}`, {
      waitUntil: "networkidle",
    });
    await page.getByRole("button", { name: M0516.loadReport[locale] }).click();
    await page.waitForSelector('[data-testid="report-heading"]');
    await page.locator(`[data-testid="issue-${ISSUE_A}"] button`).click();
    await page.getByRole("button", { name: M0516.loadMore[locale] }).click();
    await page.locator("form textarea").focus();
    await page.keyboard.type("abc");
    await page.waitForSelector(`[data-testid="issue-${ISSUE_B}"]`, { timeout: 5000 });
    await page.keyboard.type("def");
    expect(await page.locator("form textarea").inputValue(), locale).toBe("abcdef");
    expect(
      await page.evaluate(() => document.activeElement?.tagName),
      `${locale}: focus stays in the rationale`,
    ).toBe("TEXTAREA");
    await context.close();
  }
}, 60_000);

test("FTF-UX07 FTF-04A21 real build: Retry, Save draft, Submit for review and Lock keep focus while busy, land on the outcome, and announce the result (fast, slow, refused; en and ar)", async () => {
  for (const locale of ["en", "ar"] as const) {
    for (const mode of UX07_MODES) {
      const context = await newContext({ viewport: { width: 1280, height: 900 } });
      const page = await context.newPage();
      const where = `04A21 ${locale}`;
      const tt = (key: Parameters<typeof t04a21>[0]) => t04a21(key, locale);
      const common = {
        mode,
        status: "manifest-request-status",
        focusOk: "manifest-action-notice",
        focusRefused: "manifest-action-error",
      };
      // The first load is refused, so the page opens on its error and Retry.
      ux07.mode = "refuse";
      await page.goto(`${base}/manifest-review?${uxQuery(locale)}&manifestId=${MANIFEST_UX}`, {
        waitUntil: "networkidle",
      });
      await page.waitForSelector('[data-testid="manifest-retry-button"]');
      await walkAction(page, {
        ...common,
        where: `${where} Retry`,
        trigger: page.getByTestId("manifest-retry-button"),
        start: tt("loading"),
        result: tt("loadedResult"),
        focusOk: "manifest-heading",
        focusRefused: "manifest-load-error",
      });
      // Each action, then (after a refusal) the same action succeeding so the next one is possible.
      const steps = [
        { name: "Save draft", id: "save-draft-button", start: "saving", ok: "savedOk" },
        { name: "Submit", id: "submit-for-review-button", start: "submitting", ok: "submittedOk" },
        { name: "Lock", id: "lock-button", start: "locking", ok: "lockedOk" },
      ] as const;
      if (mode === "refuse") {
        ux07.mode = "fast";
        await page.getByTestId("manifest-retry-button").click();
        await page.waitForSelector('[data-testid="manifest-heading"]');
      }
      if (mode === "fast") {
        // Moved on: Save, then the user goes back into the field they edited.
        await page.getByTestId("field-input-agent_name").fill("support-agent-3");
        await walkMovedOn(page, {
          where: `${where} Save draft`,
          trigger: page.getByTestId("save-draft-button"),
          status: "manifest-request-status",
          result: tt("savedOk"),
          elsewhere: page.getByTestId("field-input-agent_name"),
        });
      }
      await page.getByTestId("field-input-agent_name").fill("support-agent-2");
      for (const step of steps) {
        await walkAction(page, {
          ...common,
          where: `${where} ${step.name}`,
          trigger: page.getByTestId(step.id),
          start: tt(step.start),
          result: tt(step.ok),
        });
        if (mode === "refuse") {
          ux07.mode = "fast";
          await page.getByTestId(step.id).click();
          await page.waitForSelector('[data-testid="manifest-action-notice"]');
        }
      }
      expect(await axeOn(page), `${where} ${mode}: axe`).toEqual([]);
      await context.close();
    }
  }
}, 240_000);

test("FTF-UX07 FTF-0602 real build: Load cases, Load more, Import and Save keep focus while busy, land on the new content or outcome, and announce the result (fast, slow, refused; en and ar)", async () => {
  const row = {
    case_key: "imported-1",
    category: "refunds",
    severity: "high",
    language: "en",
    group_key: "group-imported",
    input_json: { prompt: "p" },
    expected_json: { state: "refunded" },
    grader_type: "exact_match",
  };
  for (const locale of ["en", "ar"] as const) {
    for (const mode of UX07_MODES) {
      const context = await newContext({ viewport: { width: 1280, height: 900 } });
      const page = await context.newPage();
      const where = `0602 ${locale}`;
      const tt = (key: Parameters<typeof t0602>[0], vars?: Record<string, number>) =>
        t0602(key, locale, vars);
      await page.goto(`${base}/evaluation-cases?${uxQuery(locale)}&suiteId=${SUITE_UX}`, {
        waitUntil: "networkidle",
      });
      const common = { mode, status: "cases-status" };
      await walkAction(page, {
        ...common,
        where: `${where} Load cases`,
        trigger: page.getByTestId("load-cases-button"),
        start: tt("loadingCases"),
        result: tt("casesResult", { count: 1 }),
        focusOk: "case-list",
        focusRefused: "list-error",
      });
      if (mode === "refuse") {
        ux07.mode = "fast";
        await page.getByTestId("load-cases-button").click();
        await page.waitForSelector('[data-testid="load-more-button"]');
      }
      await walkAction(page, {
        ...common,
        where: `${where} Load more`,
        trigger: page.getByTestId("load-more-button"),
        start: tt("loadingCases"),
        result: tt("moreCasesResult", { count: 1 }),
        focusOk: `case-row-${CASE_UX(2)}`,
        focusRefused: "list-error",
      });
      await page.getByTestId("import-text").fill(JSON.stringify([row]));
      await walkAction(page, {
        ...common,
        where: `${where} Import`,
        trigger: page.getByTestId("import-button"),
        start: tt("importingCases"),
        result: tt("importedResult", { count: 1 }),
        focusOk: "notice",
        focusRefused: "import-error",
      });
      await page.getByTestId(`edit-case-${CASE_UX(1)}`).click();
      await page.getByTestId("field-language").fill("fr");
      await walkAction(page, {
        ...common,
        where: `${where} Save`,
        trigger: page.getByTestId("save-case-button"),
        start: tt("savingCase"),
        result: tt("savedResult"),
        focusOk: "notice",
        focusRefused: "edit-error",
      });
      if (mode === "fast") {
        // Moved on: Save, then into a field of the same form.
        await page.getByTestId("field-language").fill("de");
        await walkMovedOn(page, {
          where: `${where} Save`,
          trigger: page.getByTestId("save-case-button"),
          status: "cases-status",
          result: tt("savedResult"),
          elsewhere: page.getByTestId("field-language"),
        });
        await walkMovedOn(page, {
          where: `${where} Load cases`,
          trigger: page.getByTestId("load-cases-button"),
          status: "cases-status",
          result: tt("casesResult", { count: 1 }),
        });
      }
      expect(await axeOn(page), `${where} ${mode}: axe`).toEqual([]);
      await context.close();
    }
  }
}, 240_000);

test("FTF-UX07 FTF-0603 real build: Load suite (from the empty state) and Lock (after Confirm) keep focus while busy, land on the summary or the outcome, and announce the result (fast, slow, refused; en and ar)", async () => {
  for (const locale of ["en", "ar"] as const) {
    for (const mode of UX07_MODES) {
      const context = await newContext({ viewport: { width: 1280, height: 900 } });
      const page = await context.newPage();
      const where = `0603 ${locale}`;
      await page.goto(`${base}/suite-validation?${uxQuery(locale)}&suiteId=${SUITE_LOCK}`, {
        waitUntil: "networkidle",
      });
      const said = (key: "loading" | "loadedResult" | "locking" | "lockedResult") =>
        STRINGS_0603[key][locale];
      const common = { mode, status: "suite-lock-status", focusRefused: "suite-lock-error" };
      await walkAction(page, {
        ...common,
        where: `${where} Load (empty state)`,
        trigger: page.getByTestId("suite-lock-load-button"),
        start: said("loading"),
        result: said("loadedResult").replace("{count}", "1"),
        focusOk: "suite-lock-summary",
      });
      if (mode === "refuse") {
        ux07.mode = "fast";
        await page.getByTestId("suite-lock-load-button").click();
        await page.waitForSelector('[data-testid="suite-lock-summary"]');
      }
      // Reload from the top button.
      await walkAction(page, {
        ...common,
        where: `${where} Reload`,
        trigger: page.getByTestId("suite-lock-load-button"),
        start: said("loading"),
        result: said("loadedResult").replace("{count}", "1"),
        focusOk: "suite-lock-summary",
      });
      if (mode === "refuse") {
        ux07.mode = "fast";
        await page.getByTestId("suite-lock-load-button").click();
        await page.waitForSelector('[data-testid="suite-lock-summary"]');
      }
      ux07.mode = "fast";
      await page.getByTestId("plan-categories").fill("refunds");
      await page.getByTestId("suite-lock-lock-button").click();
      await page.waitForSelector('[data-testid="suite-lock-confirm-button"]');
      // With the confirm open, the screen behind it is hidden from assistive technology while the
      // announcer region (at body level) stays exposed.
      expect(
        await page.evaluate(() => [
          document.querySelector("main")?.closest('[aria-hidden="true"]') !== null,
          document
            .querySelector('[data-testid="suite-lock-status"]')
            ?.closest('[aria-hidden="true"]') === null,
        ]),
        `${where} ${mode}: modal hides the screen, not the announcer`,
      ).toEqual([true, true]);
      await walkAction(page, {
        ...common,
        where: `${where} Lock`,
        trigger: page.getByTestId("suite-lock-confirm-button"),
        busyOn: "suite-lock-lock-button",
        start: said("locking"),
        result: said("lockedResult"),
        focusOk: "suite-lock-notice",
      });
      if (mode === "fast") {
        await walkMovedOn(page, {
          where: `${where} Reload`,
          trigger: page.getByTestId("suite-lock-load-button"),
          status: "suite-lock-status",
          result: said("loadedResult").replace("{count}", "1"),
        });
      }
      expect(await axeOn(page), `${where} ${mode}: axe`).toEqual([]);
      await context.close();
    }
  }
}, 240_000);

test("FTF-UX07 FTF-H011 real build: Read file and Preview keep focus while busy (Preview hands it to step 3's own busy Preview), land on the next step or the result, and announce it (fast, slow, refused; en and ar)", async () => {
  for (const locale of ["en", "ar"] as const) {
    for (const mode of UX07_MODES) {
      const context = await newContext({ viewport: { width: 1280, height: 900 } });
      const page = await context.newPage();
      const where = `H011 ${locale}`;
      const m = (key: keyof typeof STRINGS_H011, n?: number) =>
        STRINGS_H011[key][locale].replace("{n}", String(n ?? ""));
      // Field labels end with "(required)" / "(optional)": match their start.
      const label = (text: string) =>
        page.getByLabel(new RegExp(`^${text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`));
      // The versions list is refused on open, so the page starts on its error and Reload.
      ux07.mode = "refuse";
      await page.goto(`${base}/dataset-mapping?${uxQuery(locale)}&datasetId=${DATASET_MAP}`, {
        waitUntil: "networkidle",
      });
      const common = { mode, status: "mapping-request-status" };
      await walkAction(page, {
        ...common,
        where: `${where} Reload versions`,
        trigger: page.getByTestId("mapping-versions-reload"),
        start: m("loading"),
        result: m("versionsResult", 0),
        focusOk: "mapping-versions-heading",
        focusRefused: "mapping-versions-error",
      });
      ux07.mode = "fast";
      await page.getByRole("radio", { name: m("fmtJsonl") }).check();
      await walkAction(page, {
        ...common,
        where: `${where} Read file`,
        trigger: page.getByTestId("probe-button"),
        start: m("reading"),
        result: m("readResult"),
        focusOk: "mapping-step-map-heading",
        focusRefused: "probe-error",
      });
      if (mode === "refuse") {
        ux07.mode = "fast";
        await page.getByTestId("probe-button").click();
      }
      await page.waitForSelector('[data-testid="mapping-step-map"]');
      await page.getByRole("radio", { name: m("shapeMessages") }).check();
      await label(m("messagesPointerLabel")).fill("/conversation");
      await label(m("roleKeyLabel")).fill("role");
      await label(m("contentKeyLabel")).fill("content");
      await label(m("rawRoleLabel", 1)).fill("human");
      await label(m("roleTargetLabel", 1)).selectOption("user");
      await page.getByTestId("add-role").click();
      await label(m("rawRoleLabel", 2)).fill("bot");
      await label(m("roleTargetLabel", 2)).selectOption("assistant");
      await walkAction(page, {
        ...common,
        where: `${where} Preview`,
        trigger: page.getByTestId("preview-button"),
        busyOn: "preview-again",
        start: m("previewing"),
        result: m("previewResult"),
        focusOk: "preview-result",
        focusRefused: "preview-error",
      });
      // Preview again, from step 3.
      await walkAction(page, {
        ...common,
        where: `${where} Preview again`,
        trigger: page.getByTestId("preview-again"),
        start: m("previewing"),
        result: m("previewResult"),
        focusOk: "preview-result",
        focusRefused: "preview-error",
      });
      if (mode === "fast") {
        await walkMovedOn(page, {
          where: `${where} Preview again`,
          trigger: page.getByTestId("preview-again"),
          status: "mapping-request-status",
          result: m("previewResult"),
        });
      }
      expect(await axeOn(page), `${where} ${mode}: axe`).toEqual([]);
      await context.close();
    }
  }
}, 240_000);

test("FTF-0501-F3 real build: a refused create, a finalize retry, Check status, a malformed reply, Back and the resume file each move focus to their outcome", async () => {
  const context = await newContext({ viewport: { width: 1280, height: 900 } });
  const page = await context.newPage();
  const active = () =>
    page.evaluate(() => document.activeElement?.getAttribute("data-testid") ?? "BODY");
  const file = {
    name: "data.jsonl",
    mimeType: "application/jsonl",
    buffer: Buffer.from("0123456789abcdefghij"),
  };
  const press = async (testId: string) => {
    await page.getByTestId(testId).focus();
    await page.keyboard.press("Enter");
  };
  // A refused create (another connection: the stub answers 422 with an unknown code).
  await page.goto(
    `${base}/dataset-upload?organizationId=${ORG}&projectId=${PROJECT}&datasetSourceConnectionId=${QUEUE}`,
    { waitUntil: "networkidle" },
  );
  await page.getByTestId("upload-file-input").setInputFiles(file);
  await press("upload-start-button");
  await expect.poll(active, { message: "refused create" }).toBe("upload-error-text");
  // The flow: all parts, then a finalize that fails (5xx) and Check status.
  await page.goto(
    `${base}/dataset-upload?organizationId=${ORG}&projectId=${PROJECT}&datasetSourceConnectionId=${FLOW_CONNECTION}`,
    { waitUntil: "networkidle" },
  );
  await page.getByTestId("upload-file-input").setInputFiles(file);
  await press("upload-start-button");
  await expect.poll(active, { timeout: 10_000 }).toBe("upload-all-parts-uploaded");
  await page.getByTestId("upload-dataset-name-input").fill("retry");
  await press("upload-finalize-button");
  await expect.poll(active, { message: "finalize 5xx" }).toBe("upload-finalize-retry-text");
  await press("upload-check-status-button");
  await expect.poll(active, { message: "Check status" }).toBe("upload-all-parts-uploaded");
  // An unreadable reply: the malformed alert; Back to the resume banner; the resume file.
  await page.getByTestId("upload-dataset-name-input").fill("malformed");
  await press("upload-finalize-button");
  await expect.poll(active, { message: "malformed" }).toBe("upload-malformed-text");
  await press("upload-malformed-back-button");
  await expect.poll(active, { message: "Back" }).toBe("upload-resume-text");
  await page.getByTestId("upload-resume-file-input").setInputFiles(file);
  await expect
    .poll(active, { message: "resume file (the session is verified by now)" })
    .toBe("upload-already-verified-text");
  await context.close();
}, 120_000);

// ---------------------------------------------------------------------------------------------
// FTF-UX07 PR B: the all-journey sweep (fail-closed registry, no exempt list).

test("FTF-UX07 sweep registry: exactly the journeys, at least one action each (fail-closed)", () => {
  expect(Object.keys(UX07_REGISTRY).sort()).toEqual(JOURNEYS.map((j) => j.slug).sort());
  for (const [slug, actions] of Object.entries(UX07_REGISTRY)) {
    expect(actions.length, slug).toBeGreaterThan(0);
  }
});

// Stub state a test sets for itself never reaches the next test, even after a failure.
afterEach(() => {
  ux07.mode = "fast";
  ux07.rbacCode = "role_not_authorized";
  ux07.requirements = false;
  resetUx07Mappings();
});

const sweepUrl = (slug: string, locale: "en" | "ar") => {
  const journey = JOURNEYS.find((j) => j.slug === slug)!;
  return `${base}/${slug}?${sweepParams(journey.params.map((p) => p.name))}&lang=${locale}`;
};
const focusState = (page: Page) =>
  page.evaluate(() => {
    const el = document.activeElement;
    if (!el || el === document.body) return "BODY";
    if (!el.isConnected) return "DETACHED";
    return el.getAttribute("data-testid") ?? el.tagName;
  });

test("FTF-UX07 sweep: every registered action keeps focus off <body> while busy (slow) and after it settles (refused), en and ar", async () => {
  const red: string[] = [];
  for (const locale of ["en", "ar"] as const) {
    for (const [slug, actions] of Object.entries(UX07_REGISTRY)) {
      for (const action of actions) {
        const where = `${locale} ${slug} :: ${action.name}`;
        const context = await newContext({ viewport: { width: 1280, height: 900 } });
        const page = await context.newPage();
        try {
          ux07.mode = "slow";
          await page.goto(sweepUrl(slug, locale), { waitUntil: "networkidle" });
          const trigger = page.locator(action.trigger).first();
          try {
            await trigger.waitFor({ state: "visible", timeout: 10_000 });
          } catch {
            red.push(`${where}: trigger not found (${action.trigger})`);
            continue;
          }
          await action.setup?.(page);
          await trigger.focus();
          await page.keyboard.press("Enter");
          // Sampled well inside the stub's 1.5 s delay, and only counted while something is busy:
          // a sample taken after the action settled would prove nothing (pre-review advisory).
          await page.waitForTimeout(700);
          const during = await focusState(page);
          const busyAtSample = await page.locator('[aria-busy="true"]').count();
          await expect
            .poll(() => page.locator('main [aria-busy="true"]').count(), { timeout: 6000 })
            .toBe(0)
            .catch(() => undefined);
          await page.waitForTimeout(150);
          const after = await focusState(page);
          if (
            during === "BODY" ||
            during === "DETACHED" ||
            after === "BODY" ||
            after === "DETACHED"
          ) {
            red.push(`${where}: during=${during} after=${after}`);
          }
          if (busyAtSample === 0) red.push(`${where}: nothing busy at the during sample`);
        } finally {
          await context.close();
        }
      }
    }
  }
  expect(red, red.join("\n")).toEqual([]);
}, 900_000);

test("FTF-UX07 sweep: an access refusal shows the shared access text on every journey, never the raw code or retry wording (role_not_authorized, not_authenticated, csrf_token_mismatch; en and ar)", async () => {
  const red: string[] = [];
  for (const code of ["role_not_authorized", "not_authenticated", "csrf_token_mismatch"]) {
    for (const locale of ["en", "ar"] as const) {
      // Both parts of the shared text: what happened, and what to do (a screen may put a lead
      // before it or the code between them, as the review screen does).
      const want = rbacParts(code, locale)!;
      for (const [slug, actions] of Object.entries(UX07_REGISTRY)) {
        const context = await newContext({ viewport: { width: 1280, height: 900 } });
        const page = await context.newPage();
        try {
          ux07.mode = "rbac";
          ux07.rbacCode = code;
          await page.goto(sweepUrl(slug, locale), { waitUntil: "networkidle" });
          const shows = () =>
            page.evaluate(({ reason, next }) => {
              const all = document.body.innerText.replace(/\s+/g, " ");
              return all.includes(reason) && all.includes(next);
            }, want);
          if (!(await shows())) {
            const action = actions[0]!;
            const trigger = page.locator(action.trigger).first();
            if (await trigger.isVisible()) {
              await action.setup?.(page);
              await trigger.click();
              await page.waitForTimeout(800);
            }
          }
          if (!(await shows())) {
            red.push(`${code} ${locale} ${slug}: no shared access text`);
            continue;
          }
          // Control plane 11:18Z (pre-review A1): for every swept code, the map's text is there AND
          // the screen says neither the raw code nor any "retry" wording. A screen that falls back
          // to status-only wording for a 403/401 is RED here even where that wording happens to
          // match the map's (role_not_authorized, not_authenticated).
          const leak = await page.evaluate(
            ({ raw, retryEn, retryAr, own }) => {
              const out: string[] = [];
              if (document.body.innerText.includes(raw)) out.push(`raw code "${raw}" shown`);
              // Every non-empty alert is judged with the lines it points to (aria-describedby: a
              // shared AlertMessage keeps its recovery step in a sibling <p>). A Retry button's
              // label is not part of the message.
              const textOf = (el: Element) => {
                const copy = el.cloneNode(true) as HTMLElement;
                copy.querySelectorAll("button").forEach((b) => b.remove());
                return (copy.textContent ?? "").replace(/\s+/g, " ").trim();
              };
              for (const alert of Array.from(document.querySelectorAll('[role="alert"]'))) {
                const own_ = textOf(alert);
                const parts = [own_];
                for (const el of [
                  alert,
                  ...Array.from(alert.querySelectorAll("[aria-describedby]")),
                ])
                  for (const id of (el.getAttribute("aria-describedby") ?? "").split(/\s+/)) {
                    const target = id ? document.getElementById(id) : null;
                    if (target && !alert.contains(target)) parts.push(textOf(target));
                  }
                const scope = parts.join(" ").trim();
                if (scope === "") continue;
                // In this mode every request is refused for access: each alert says the map's
                // reason in its OWN content -- a live alert announces its content, not its
                // description, so a status-only alert whose recovery line happens to hold the
                // map's words still fails a screen-reader user.
                if (!own_.includes(own.reason))
                  out.push(
                    `an alert that does not say the map's reason itself: ${scope.slice(0, 160)}`,
                  );
                // The map's own sentences may name a step that ends "then try again" (reload,
                // then try again): only words the screen adds around them are judged.
                const added = scope.split(own.reason).join(" ").split(own.next).join(" ");
                if (new RegExp(retryEn, "i").test(added) || new RegExp(retryAr).test(added))
                  out.push(`retry wording with the alert: ${scope.slice(0, 160)}`);
              }
              return out;
            },
            {
              raw: code,
              retryEn: "retry|retried|try again",
              retryAr: "المحاولة|حاول مرة أخرى",
              own: want,
            },
          );
          for (const l of leak) red.push(`${code} ${locale} ${slug}: ${l}`);
        } finally {
          await context.close();
        }
      }
    }
  }
  ux07.rbacCode = "role_not_authorized";
  expect(red, red.join("\n")).toEqual([]);
}, 1_200_000);

test("FTF-UX07 sweep: navigating between journeys in the app leaves exactly the visited screen's live regions, none stale and none duplicated", async () => {
  const context = await newContext({ viewport: { width: 1280, height: 900 } });
  const page = await context.newPage();
  ux07.mode = "fast";
  const regions = () =>
    page.evaluate(() =>
      Array.from(document.body.children)
        .filter((el) => el.getAttribute("role") === "status" && el.getAttribute("aria-live"))
        .map((el) => el.getAttribute("data-testid") ?? "?"),
    );
  const fresh: Record<string, string[]> = {};
  for (const journey of JOURNEYS) {
    await page.goto(sweepUrl(journey.slug, "en"), { waitUntil: "networkidle" });
    fresh[journey.slug] = (await regions()).sort();
  }
  // Client-side: from one journey to the next through the app's own links, then back again in
  // reverse, so every journey is also re-entered after it was left: a region the previous journey
  // left behind is stale, and a second copy on returning is a duplicate. Both are RED.
  await page.goto(`${base}/`, { waitUntil: "networkidle" });
  for (const [leg, journey] of [
    ...JOURNEYS.map((j) => ["forward", j] as const),
    ...[...JOURNEYS].reverse().map((j) => ["return", j] as const),
  ]) {
    await page.evaluate(
      (href) => {
        // Next's router, as the app's own links use it.
        const next = (window as unknown as { next?: { router?: { push: (u: string) => unknown } } })
          .next;
        void next?.router?.push(href);
      },
      sweepUrl(journey.slug, "en").replace(base, ""),
    );
    await page.waitForURL((u) => u.pathname === `/${journey.slug}`, { timeout: 10_000 });
    await page.waitForLoadState("networkidle");
    await page.waitForTimeout(150);
    const now = (await regions()).sort();
    expect(new Set(now).size, `${leg} ${journey.slug}: duplicated ${now.join(",")}`).toBe(
      now.length,
    );
    expect(now, `${leg} ${journey.slug}: stale or missing`).toEqual(fresh[journey.slug]);
  }
  await context.close();
}, 600_000);

test("FTF-UX07 PR B1 04A22 real build: mandate Save and Refresh enforcement stay focused and busy while running, then hand focus to their outcome (en and ar)", async () => {
  const active = (page: Page) =>
    page.evaluate(() => {
      const el = document.activeElement;
      if (!el || el === document.body) return "BODY";
      if (!el.isConnected) return "DETACHED";
      return el.getAttribute("data-testid") ?? el.tagName;
    });
  for (const locale of ["en", "ar"] as const) {
    const context = await newContext({ viewport: { width: 1280, height: 900 } });
    const page = await context.newPage();
    const where = (step: string) => `04A22 ${locale}: ${step}`;
    ux07.requirements = true;
    ux07.mode = "fast";
    await page.goto(`${base}/mandate-editor?${uxQuery(locale)}&manifestId=${MANIFEST_UX}`, {
      waitUntil: "networkidle",
    });
    const field = page.locator('[data-testid="mandate-fields-section"] textarea').first();
    const save = page.getByTestId("mandate-save-button");
    for (const [mode, outcome] of [
      ["slowrefuse", "mandate-save-error"],
      ["slow", "mandate-saved-notice"],
    ] as const) {
      await field.fill(`Sweep goal ${mode}`);
      ux07.mode = mode;
      await save.focus();
      await page.keyboard.press("Enter");
      await page.waitForTimeout(700);
      expect(await active(page), where(`${mode} Save: focus while running`)).toBe(
        "mandate-save-button",
      );
      expect(await save.getAttribute("aria-busy"), where(`${mode} Save: busy`)).toBe("true");
      expect(
        await save.evaluate((el) => (el as HTMLButtonElement).disabled),
        where("not native-disabled"),
      ).toBe(false);
      await expect
        .poll(() => active(page), { message: where(`${mode} Save: focus after`), timeout: 5000 })
        .toBe(outcome);
    }
    // Refresh enforcement: busy in place; a refusal hands focus to its error.
    const refresh = page.getByTestId("refresh-enforcement-button");
    ux07.mode = "slowrefuse";
    await refresh.focus();
    await page.keyboard.press("Enter");
    await page.waitForTimeout(700);
    expect(await active(page), where("Refresh: focus while running")).toBe(
      "refresh-enforcement-button",
    );
    expect(await refresh.getAttribute("aria-busy"), where("Refresh: busy")).toBe("true");
    await expect
      .poll(() => active(page), { message: where("Refresh: focus after"), timeout: 5000 })
      .toBe("refresh-enforcement-error");
    await context.close();
  }
  ux07.requirements = false;
}, 120_000);

test("FTF-UX07 PR B1 H011 real build: worksheet Try again, Preview version, Approve and Confirm reject stay focused and busy while running and never drop focus; a success notice never pulls focus from elsewhere (en and ar)", async () => {
  const active = (page: Page) =>
    page.evaluate(() => {
      const el = document.activeElement;
      if (!el || el === document.body) return "BODY";
      if (!el.isConnected) return "DETACHED";
      return el.getAttribute("data-testid") ?? el.getAttribute("role") ?? el.tagName;
    });
  const inAlert = (page: Page, testId: string) =>
    page.evaluate(
      (id) =>
        !!document.activeElement?.closest(`[data-testid="${id}"]`) &&
        !!document.activeElement?.closest('[role="alert"]'),
      testId,
    );
  for (const locale of ["en", "ar"] as const) {
    resetUx07Mappings();
    const context = await newContext({ viewport: { width: 1280, height: 900 } });
    const page = await context.newPage();
    const where = (step: string) => `H011 ${locale}: ${step}`;
    const m = (key: keyof typeof STRINGS_H011, n?: number) =>
      STRINGS_H011[key][locale].replace("{n}", String(n ?? ""));
    const label = (text: string) =>
      page.getByLabel(new RegExp(`^${text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`));
    /** Press `testId` with the keyboard in `mode`; while it runs focus stays on it and it is busy. */
    const pressBusy = async (testId: string, mode: "slow" | "slowrefuse") => {
      ux07.mode = mode;
      await page.getByTestId(testId).focus();
      await page.keyboard.press("Enter");
      await page.waitForTimeout(700);
      expect(await active(page), where(`${testId} ${mode}: focus while running`)).toBe(testId);
      expect(
        await page.getByTestId(testId).getAttribute("aria-busy"),
        where(`${testId} ${mode}: busy`),
      ).toBe("true");
      await page.waitForTimeout(1300);
    };
    ux07.mode = "fast";
    await page.goto(`${base}/dataset-mapping?${uxQuery(locale)}&datasetId=${DATASET_MAP}`, {
      waitUntil: "networkidle",
    });
    // Worksheets: the listing is refused, Try again stays focused and busy, then lands on the alert.
    ux07.mode = "refuse";
    await page.getByRole("radio", { name: m("fmtXlsx") }).check();
    await page.waitForSelector('[data-testid="sheets-retry"]');
    await pressBusy("sheets-retry", "slowrefuse");
    await expect
      .poll(() => active(page), { message: where("sheets retry: focus after"), timeout: 5000 })
      .not.toMatch(/^(BODY|DETACHED)$/);
    // Steps 1-4 (fast), then Save mapping creates version 1.
    ux07.mode = "fast";
    await page.getByRole("radio", { name: m("fmtJsonl") }).check();
    await page.getByTestId("probe-button").click();
    await page.waitForSelector('[data-testid="mapping-step-map"]');
    await page.getByRole("radio", { name: m("shapeMessages") }).check();
    await label(m("messagesPointerLabel")).fill("/conversation");
    await label(m("roleKeyLabel")).fill("role");
    await label(m("contentKeyLabel")).fill("content");
    await label(m("rawRoleLabel", 1)).fill("human");
    await label(m("roleTargetLabel", 1)).selectOption("user");
    await page.getByTestId("add-role").click();
    await label(m("rawRoleLabel", 2)).fill("bot");
    await label(m("roleTargetLabel", 2)).selectOption("assistant");
    await page.getByTestId("preview-button").click();
    await page.waitForSelector('[data-testid="preview-result"]');
    await page.getByTestId("to-propose").click();
    await page.getByTestId("save-mapping").click();
    await page.waitForSelector('[data-testid="mapping-step-approve"]');
    // Resume version 1 from the list: its preview must be run again (Preview version).
    await page.waitForSelector('[data-testid="review-version-1"]');
    await page.getByTestId("review-version-1").click();
    await page.waitForSelector('[data-testid="preview-version"]');
    await pressBusy("preview-version", "slow");
    await expect
      .poll(() => active(page), { message: where("preview version: focus after"), timeout: 5000 })
      .not.toMatch(/^(BODY|DETACHED)$/);
    const approve = page.locator('[data-testid="mapping-step-approve"]');
    await approve.locator("textarea").fill("Sweep rationale");
    await page.getByTestId("approve-confirm").check();
    // Approve refused: busy in place, then focus on the decision alert.
    await pressBusy("approve-button", "slowrefuse");
    await expect
      .poll(() => inAlert(page, "decision-error"), {
        message: where("approve refused: focus on the alert"),
        timeout: 5000,
      })
      .toBe(true);
    // Reject -> Confirm reject refused: the dialog closes and focus lands on the decision alert.
    ux07.mode = "fast";
    await page.getByTestId("reject-button").click();
    await page.waitForSelector('[data-testid="confirm-reject"]');
    await pressBusy("confirm-reject", "slowrefuse");
    await expect
      .poll(() => inAlert(page, "decision-error"), {
        message: where("confirm reject refused: focus on the alert"),
        timeout: 5000,
      })
      .toBe(true);
    // Pre-review r2 (FA6): Confirm reject fails on the network: the dialog closes onto the alert.
    ux07.mode = "fast";
    await page.route("**/reject", (route) => route.abort("connectionreset"));
    await page.getByTestId("reject-button").click();
    await page.getByTestId("confirm-reject").click();
    await expect
      .poll(() => inAlert(page, "decision-error"), {
        message: where("confirm reject network failure: focus on the alert"),
        timeout: 5000,
      })
      .toBe(true);
    await page.unroute("**/reject");
    // Approve succeeds after the user moved to a control inside the wizard but outside the step
    // (the step-1 navigation; pre-review r3): the notice is shown and announced (role=status) but
    // focus stays where the user went.
    ux07.mode = "slow";
    await page.getByTestId("approve-button").focus();
    await page.keyboard.press("Enter");
    await page.waitForTimeout(500);
    await page.getByTestId("step-1").focus();
    await expect
      .poll(() => page.getByTestId("mapping-notice").textContent(), {
        message: where("approve: notice shown"),
        timeout: 5000,
      })
      .not.toBe("");
    await page.waitForTimeout(300);
    expect(await active(page), where("approve notice: focus stays where the user went")).toBe(
      "step-1",
    );
    // A recorded rejection: the dialog closes, Reject is gone, focus lands on the notice.
    ux07.mode = "fast";
    await page.getByTestId("review-version-1").click();
    await page.getByTestId("preview-version").click();
    await page.waitForSelector('[data-testid="preview-version"]', { state: "detached" });
    await approve.locator("textarea").fill("Sweep rationale");
    await page.getByTestId("reject-button").click();
    await page.getByTestId("confirm-reject").click();
    await expect
      .poll(() => active(page), { message: where("reject recorded: focus after"), timeout: 5000 })
      .toBe("mapping-notice");
    await context.close();
  }
  resetUx07Mappings();
}, 240_000);

test("FTF-UX07 PR B F1/F2/A5 real build: a refusal that lands after the user moved into a field or to another control is announced and never pulls focus (0602 Save and Import, H011 Save mapping; en and ar)", async () => {
  const row = {
    case_key: "imported-1",
    category: "refunds",
    severity: "high",
    language: "en",
    group_key: "group-imported",
    input_json: { prompt: "p" },
    expected_json: { state: "refunded" },
    grader_type: "exact_match",
  };
  for (const locale of ["en", "ar"] as const) {
    const context = await newContext({ viewport: { width: 1280, height: 900 } });
    const page = await context.newPage();
    // 0602: Save and Import, refused while the user is in a field of the same section.
    ux07.mode = "fast";
    await page.goto(`${base}/evaluation-cases?${uxQuery(locale)}&suiteId=${SUITE_UX}`, {
      waitUntil: "networkidle",
    });
    await page.getByTestId("load-cases-button").click();
    await page.getByTestId(`edit-case-${CASE_UX(1)}`).click();
    await page.getByTestId("field-language").fill("fr");
    await walkMovedOnRefused(page, {
      where: `0602 ${locale} Save`,
      trigger: page.getByTestId("save-case-button"),
      alert: "edit-error",
      elsewhere: page.getByTestId("field-language"),
    });
    await page.getByTestId("import-text").fill(JSON.stringify([row]));
    await walkMovedOnRefused(page, {
      where: `0602 ${locale} Import`,
      trigger: page.getByTestId("import-button"),
      alert: "import-error",
      elsewhere: page.getByTestId("import-text"),
    });
    // Blocker 4: the user moved to a control outside the import area (a button, not a field).
    await walkMovedOnRefused(page, {
      where: `0602 ${locale} Import, moved to Load cases`,
      trigger: page.getByTestId("import-button"),
      alert: "import-error",
      elsewhere: page.getByTestId("load-cases-button"),
    });
    // H011: Save mapping (step 4), refused while the user is typing in a field.
    const m = (key: keyof typeof STRINGS_H011, n?: number) =>
      STRINGS_H011[key][locale].replace("{n}", String(n ?? ""));
    const label = (text: string) =>
      page.getByLabel(new RegExp(`^${text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`));
    ux07.mode = "fast";
    await page.goto(`${base}/dataset-mapping?${uxQuery(locale)}&datasetId=${DATASET_MAP}`, {
      waitUntil: "networkidle",
    });
    await page.getByRole("radio", { name: m("fmtJsonl") }).check();
    await page.getByTestId("probe-button").click();
    await page.waitForSelector('[data-testid="mapping-step-map"]');
    await page.getByRole("radio", { name: m("shapeMessages") }).check();
    await label(m("messagesPointerLabel")).fill("/conversation");
    await label(m("roleKeyLabel")).fill("role");
    await label(m("contentKeyLabel")).fill("content");
    await label(m("rawRoleLabel", 1)).fill("human");
    await label(m("roleTargetLabel", 1)).selectOption("user");
    await page.getByTestId("add-role").click();
    await label(m("rawRoleLabel", 2)).fill("bot");
    await label(m("roleTargetLabel", 2)).selectOption("assistant");
    await page.getByTestId("preview-button").click();
    await page.waitForSelector('[data-testid="preview-result"]');
    await page.getByTestId("to-propose").click();
    await page.waitForSelector('[data-testid="save-mapping"]');
    await walkMovedOnRefused(page, {
      where: `H011 ${locale} Save mapping`,
      trigger: page.getByTestId("save-mapping"),
      alert: "save-error",
    });
    // Pre-review r2 (FA3): the user moved to a control inside the wizard but outside the current
    // step (the step-1 navigation button).
    await walkMovedOnRefused(page, {
      where: `H011 ${locale} Save mapping, moved to the step-1 navigation`,
      trigger: page.getByTestId("save-mapping"),
      alert: "save-error",
      elsewhere: page.getByTestId("step-1"),
    });
    // Blocker 4: the user moved to a button outside the wizard step.
    await page.evaluate(() => {
      const b = document.createElement("button");
      b.textContent = "elsewhere";
      b.setAttribute("data-testid", "ux07-elsewhere-button");
      document.body.appendChild(b);
    });
    await walkMovedOnRefused(page, {
      where: `H011 ${locale} Save mapping, moved to a button`,
      trigger: page.getByTestId("save-mapping"),
      alert: "save-error",
      elsewhere: page.getByTestId("ux07-elsewhere-button"),
    });
    await context.close();
  }
}, 240_000);

// -- FTF-H027-P3c-1b: the Content-Security-Policy on the real build ---------------------------

afterEach(() => {
  const seen = [...cspViolations, ...cspConsole];
  cspViolations.length = 0;
  cspConsole.length = 0;
  setPartOrigin(null);
  expect(seen, "Content-Security-Policy violations in this journey").toEqual([]);
});

/** Status and CSP header of a GET; over HTTPS it trusts only this run's certificate. */
function getHeader(url: string): Promise<{ status: number; csp: string | undefined }> {
  return new Promise((ok, fail) => {
    const done = (r: IncomingMessage) => {
      r.resume();
      ok({ status: r.statusCode ?? 0, csp: r.headers["content-security-policy"] as string });
    };
    if (url.startsWith("https:")) httpsGet(url, { ca: tls!.cert }, done).on("error", fail);
    else void import("node:http").then((h) => h.get(url, done).on("error", fail));
  });
}

test("FTF-H027-P3c-1b the served policy is exactly the ruled one on every kind of response", async () => {
  const want = expectedPolicy(apiOriginOfRun, storage.declared);
  const chunk = readdirSync(resolve(WEB, ".next/static/chunks")).find((f) => f.endsWith(".js"))!;
  for (const [path, status] of [
    ["/", 200],
    ["/dataset-upload", 200],
    ["/no-such-page", 404],
    [`/_next/static/chunks/${chunk}`, 200],
  ] as const) {
    const got = await getHeader(`${base}${path}`);
    expect(got.status, path).toBe(status);
    expect(got.csp, path).toBe(want);
  }
  expect(want).not.toMatch(/script-src[^;]*unsafe/);
  expect(want).not.toContain("*");
});

test("FTF-H027-P3c-1b the built pages carry no inline executable script and no inline handler", () => {
  const dir = resolve(WEB, ".next/server/pages");
  const pages = readdirSync(dir).filter((f) => f.endsWith(".html"));
  expect(pages.length).toBeGreaterThan(10);
  const inline = (html: string) =>
    [...html.matchAll(/<script\b([^>]*)>/gi)]
      .map((m) => m[1]!)
      .filter((attrs) => !/\ssrc=/i.test(attrs) && !/\stype="application\/json"/i.test(attrs))
      .concat(html.match(/\son[a-z]+="/gi) ?? [], html.match(/(?:href|src)="javascript:/gi) ?? []);
  for (const f of pages) expect(inline(readFileSync(join(dir, f), "utf8")), f).toEqual([]);
  // The check itself can fail: each of these is a finding.
  for (const bad of [
    "<script>alert(1)</script>",
    '<script type="module">x()</script>',
    '<button onclick="x()">',
    '<a href="javascript:x()">',
  ]) {
    expect(inline(`<html>${bad}</html>`), bad).not.toEqual([]);
  }
  expect(inline('<script id="__NEXT_DATA__" type="application/json">{}</script>')).toEqual([]);
});

test("FTF-H027-P3c-1b a blocked request is seen by the run's listener (the listener can fail a journey)", async () => {
  const context = await newContext({ viewport: { width: 1280, height: 900 } });
  const page = await context.newPage();
  await page.goto(`${base}/`, { waitUntil: "networkidle" });
  const refused = await page.evaluate(async (url) => {
    try {
      await fetch(url);
      return false;
    } catch {
      return true;
    }
  }, `${storage.undeclared}/storage/1`);
  expect(refused).toBe(true);
  await expect.poll(() => cspViolations.length).toBeGreaterThan(0);
  expect(cspViolations).toEqual([`connect-src ${storage.undeclared}/storage/1`]);
  expect(cspConsole.join("\n")).toContain("connect-src");
  cspViolations.length = 0;
  cspConsole.length = 0;
  // The same for an inline script: refused, and reported as script-src.
  await page.evaluate(() => {
    const s = document.createElement("script");
    s.textContent = "window.__inlineRan = true";
    document.head.appendChild(s);
  });
  await expect.poll(() => cspViolations.length).toBeGreaterThan(0);
  expect(cspViolations[0]).toMatch(/^script-src(-elem)? inline$/);
  expect(await page.evaluate(() => "__inlineRan" in window)).toBe(false);
  cspViolations.length = 0;
  cspConsole.length = 0;
  await context.close();
});

test("FTF-H027-P3c-1b an upload whose parts are on an undeclared origin is refused by the browser as connect-src; on the declared origin it passes", async () => {
  const start = async (page: Page) => {
    await page.goto(
      `${base}/dataset-upload?organizationId=${ORG}&projectId=${PROJECT}&datasetSourceConnectionId=${FLOW_CONNECTION}`,
      { waitUntil: "networkidle" },
    );
    await page.getByTestId("upload-file-input").setInputFiles({
      name: "data.jsonl",
      mimeType: "application/jsonl",
      buffer: Buffer.from("0123456789abcdef"),
    });
    await page.getByTestId("upload-start-button").click();
  };
  // Declared (the build's NEXT_PUBLIC_UPLOAD_ORIGIN, not the API's origin): every part arrives.
  expect(storage.declared).not.toBe(apiOriginOfRun);
  let context = await newContext({ viewport: { width: 1280, height: 900 } });
  let page = await context.newPage();
  await start(page);
  await page.getByTestId("upload-all-parts-uploaded").waitFor({ timeout: 15_000 });
  expect(cspViolations).toEqual([]);
  await context.close();
  // Undeclared: the browser refuses the first part before any byte leaves.
  setPartOrigin(storage.undeclared);
  context = await newContext({ viewport: { width: 1280, height: 900 } });
  page = await context.newPage();
  await start(page);
  await expect.poll(() => cspViolations.length, { timeout: 15_000 }).toBeGreaterThan(0);
  for (const v of cspViolations)
    expect(v).toMatch(new RegExp(`^connect-src ${storage.undeclared}/storage/\\d+$`));
  expect(await page.getByTestId("upload-all-parts-uploaded").count()).toBe(0);
  cspViolations.length = 0;
  cspConsole.length = 0;
  await context.close();
}, 120_000);
