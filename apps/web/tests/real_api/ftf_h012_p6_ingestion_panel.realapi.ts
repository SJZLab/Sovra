// @vitest-environment node
//
// FTF-H012-P6 -- the ingestion panel in REAL Chromium, on the production build (`next build` +
// `next start`), against the REAL API (connection, ingestion and mapping routes on PostgreSQL 16 as
// sovra_app, OpenBao, SeaweedFS), every journey starting at "/" (Law 6). The user is a real signed
// `sovra_session` cookie; the API's own session resolver and membership table decide the role.
//
// Run by tests/integration/test_ftf_h012_p6_ingestion_panel.py, which boots the services, passes
// them in the environment and afterwards checks the database and the object store independently;
// not part of the default vitest include.
import { spawn, spawnSync, type ChildProcess } from "node:child_process";
import { rmSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";

import {
  chromium,
  type Browser,
  type BrowserContext,
  type Page,
  type Route,
} from "@playwright/test";
import { afterAll, beforeAll, describe, expect, test } from "vitest";

import { codeText, t6 } from "../../components/dataset-factory/strings_h012_p6";
import { browserLaunchOptions } from "../support/browser_launch";

function required(name: string): string {
  const value = process.env[name];
  if (!value) throw new Error(`${name} is required (run via the FTF-H012-P6 harness)`);
  return value;
}

const API = required("P6_API_BASE");
const WEB_PORT = Number(required("P6_WEB_PORT"));
const WEB = `http://127.0.0.1:${WEB_PORT}`;
const IDS = JSON.parse(required("P6_IDS")) as Record<"org1" | "org2" | "p1" | "p2", string>;
const COOKIE_NAME = required("P6_COOKIE_NAME");
const COOKIES = JSON.parse(required("P6_COOKIES")) as Record<
  "admin" | "viewer" | "mle" | "org2admin",
  string
>;
const S3_SOURCE = JSON.parse(required("P6_S3")) as Record<string, string>;
const RESULTS = required("P6_RESULTS");
const RELAY_ENDPOINT = required("P6_RELAY_ENDPOINT");
const SOURCE_DOWN = required("P6_SOURCE_DOWN");
const APP_DIR = resolve(__dirname, "../..");
const NEXT_BIN = resolve(APP_DIR, "node_modules/next/dist/bin/next");
const STEP_TIMEOUT = 120_000;

const results = {
  journey: { connection: "", ingestion: "", dataset: "" },
  cancel: { ingestion: "" },
  stale: { ingestion: "" },
  failed: { ingestion: "" },
  two: { ingestion: "" },
  reopen: { ingestion: "" },
  transient: { ingestion: "" },
};

let web: ChildProcess | undefined;
let browser: Browser;

beforeAll(async () => {
  const env = { ...process.env, NEXT_PUBLIC_API_BASE_URL: API, NEXT_TELEMETRY_DISABLED: "1" };
  const build = spawnSync(process.execPath, [NEXT_BIN, "build"], {
    cwd: APP_DIR,
    env,
    encoding: "utf8",
  });
  if (build.status !== 0) throw new Error(`next build failed:\n${build.stdout}\n${build.stderr}`);
  web = spawn(process.execPath, [NEXT_BIN, "start", "-p", String(WEB_PORT), "-H", "127.0.0.1"], {
    cwd: APP_DIR,
    env,
    stdio: "ignore",
  });
  for (let i = 0; ; i++) {
    try {
      if ((await fetch(`${WEB}/`)).ok) break;
    } catch {
      /* not up yet */
    }
    if (i > 240) throw new Error("next start did not answer");
    await new Promise((r) => setTimeout(r, 250));
  }
  browser = await chromium.launch(browserLaunchOptions());
}, 600_000);

afterAll(async () => {
  writeFileSync(RESULTS, JSON.stringify(results, null, 2));
  await browser?.close();
  web?.kill("SIGTERM");
});

async function as(who: keyof typeof COOKIES): Promise<BrowserContext> {
  const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
  await context.addCookies([
    {
      name: COOKIE_NAME,
      value: COOKIES[who],
      domain: "127.0.0.1",
      path: "/",
      httpOnly: true,
      sameSite: "Lax",
    },
  ]);
  return context;
}

async function fromFrontDoor(
  page: Page,
  title: string,
  values: Record<string, string>,
  ready: string,
  lang: "en" | "ar" = "en",
): Promise<void> {
  await page.goto(`${WEB}/`);
  const section = page.locator("section", { has: page.locator("h2", { hasText: title }) });
  for (const [name, value] of Object.entries(values)) {
    await section.locator(`input[name="${name}"]`).fill(value);
  }
  if (lang === "ar") await section.locator('select[name="lang"]').selectOption("ar");
  await section.getByRole("button", { name: "Open" }).click();
  await page.locator(ready).waitFor({ timeout: 30_000 });
}

async function openSourceScreen(page: Page, org = IDS.org1, project = IDS.p1) {
  await fromFrontDoor(
    page,
    "Dataset source and purpose authorization",
    { organizationId: org, projectId: project },
    '[data-testid="dataset-source-selector"]',
  );
}

/** Creates an S3 source through the form on the CI object store; returns its id. */
async function createS3Source(
  page: Page,
  context: BrowserContext,
  name: string,
  prefix: string,
  purposes: string[] = ["training"],
  endpoint: string = S3_SOURCE.endpoint!,
): Promise<string> {
  await page.getByTestId("dataset-source-type-select").selectOption("s3");
  await page.getByTestId("dataset-source-display-name-input").fill(name);
  for (const p of purposes) await page.getByTestId(`dataset-source-purpose-${p}`).check();
  await page.getByTestId("dataset-source-security-classification-select").selectOption("internal");
  for (const [key, value] of Object.entries({
    s3_endpoint: endpoint,
    s3_region: S3_SOURCE.region!,
    s3_bucket: S3_SOURCE.bucket!,
    s3_prefix: prefix,
    s3_access_key_id: S3_SOURCE.access_key_id!,
    s3_secret_access_key: S3_SOURCE.secret_access_key!,
  })) {
    await page.getByTestId(`dataset-source-setting-${key}`).fill(value);
  }
  await page.getByTestId("dataset-source-review-button").click();
  await page.getByTestId("dataset-source-preview").waitFor();
  await page.getByTestId("dataset-source-confirm-button").click();
  // The new source is selected: its panel opens.
  await page.getByTestId("ingestion-panel").waitFor({ timeout: 30_000 });
  const listed = await context.request.get(sourcesPath());
  const row = ((await listed.json()) as { id: string; display_name: string }[]).find(
    (c) => c.display_name === name,
  )!;
  return row.id;
}

const sourcesPath = (org = IDS.org1, project = IDS.p1) =>
  `${API}/api/v1/organizations/${org}/projects/${project}/dataset-sources`;

async function startFromPanel(page: Page, name: string, purpose = "training") {
  await page.getByTestId("ingestion-dataset-name").fill(name);
  await page.getByTestId("ingestion-purpose").selectOption(purpose);
  await page.getByTestId("ingestion-start").click();
}

const stateOf = (page: Page) => page.getByTestId("ingestion-state").textContent();

async function messageOf(page: Page): Promise<string | null> {
  const message = page.getByTestId("ingestion-message");
  return (await message.count()) ? await message.textContent() : null;
}

/** Opens an existing import on a fresh page from "/": the source, then the import in the list. */
async function openImport(page: Page, connection: string, ingestion: string) {
  await openSourceScreen(page);
  await page.getByTestId(`dataset-source-option-${connection}`).click();
  await page.getByTestId(`ingestion-item-${ingestion}`).click();
}

/** The id of the panel's import named `name`, read from the API's own list (waits until the start
 * the panel sent has been answered: a start whose first step is held returns before that). */
async function importId(context: BrowserContext, connection: string, name: string) {
  let found: string | undefined;
  await expect
    .poll(
      async () => {
        const response = await context.request.get(`${sourcesPath()}/${connection}/ingestions`);
        const items = ((await response.json()) as { items: { id: string; dataset_name: string }[] })
          .items;
        found = items.find((i) => i.dataset_name === name)?.id;
        return found !== undefined;
      },
      { timeout: 30_000 },
    )
    .toBe(true);
  return found!;
}

describe("J: journeys", () => {
  test("J1 form -> source -> start from the panel -> completed -> the dataset version visible", async () => {
    const context = await as("admin");
    const page = await context.newPage();
    await openSourceScreen(page);
    const connection = await createS3Source(page, context, "p6-journey", "train/");
    results.journey.connection = connection;
    await startFromPanel(page, "p6-journey");
    await expect.poll(() => stateOf(page), { timeout: STEP_TIMEOUT }).toBe("Completed");
    expect(await page.getByTestId("ingestion-parts").textContent()).toBe("1");
    expect(await page.getByTestId("ingestion-last-updated").textContent()).toMatch(/UTC$/);
    results.journey.ingestion = await importId(context, connection, "p6-journey");
    const link = page.getByTestId("ingestion-open-dataset");
    expect(await link.textContent()).toBe("Open dataset version 1");
    const href = (await link.getAttribute("href"))!;
    results.journey.dataset = new URL(href, WEB).searchParams.get("datasetId")!;
    // The past imports list shows it, in words.
    await expect
      .poll(() =>
        page.getByTestId(`ingestion-item-state-${results.journey.ingestion}`).textContent(),
      )
      .toBe("Completed");
    await link.click();
    await page.locator('[data-testid="mapping-versions-empty"]').waitFor({ timeout: 30_000 });
    await page.getByRole("radio", { name: /JSON Lines/ }).check();
    await page.getByTestId("probe-button").click();
    await page.getByTestId("probe-records").waitFor({ timeout: 60_000 });
    expect(await page.getByTestId("probe-records").textContent()).toContain("CANARY-P6");
    await context.close();
  });

  test("J2 cancel: a multi-step import paused after its first part, cancelled with the confirm step", async () => {
    const context = await as("admin");
    const page = await context.newPage();
    await openSourceScreen(page);
    const connection = await createS3Source(page, context, "p6-cancel", "big/");
    await startFromPanel(page, "p6-cancel");
    await expect
      .poll(() => page.getByTestId("ingestion-parts").textContent(), { timeout: STEP_TIMEOUT })
      .toBe("1");
    await page.getByTestId("ingestion-pause").click();
    await expect.poll(() => page.getByTestId("ingestion-paused").isVisible()).toBe(true);
    await page.getByTestId("ingestion-cancel").click();
    expect(await page.getByTestId("ingestion-cancel-confirm").textContent()).toContain(
      "no dataset version is created",
    );
    await page.getByTestId("ingestion-cancel-confirm-button").click();
    await expect.poll(() => stateOf(page), { timeout: STEP_TIMEOUT }).toBe("Cancelled");
    results.cancel.ingestion = await importId(context, connection, "p6-cancel");

    // A second import, paused; another actor cancels it; this page's stale view then confirms a
    // cancel: the typed 409 in words, and the state re-read from the API.
    await startFromPanel(page, "p6-stale");
    await expect
      .poll(() => page.getByTestId("ingestion-parts").textContent(), { timeout: STEP_TIMEOUT })
      .toBe("1");
    await page.getByTestId("ingestion-pause").click();
    const stale = await importId(context, connection, "p6-stale");
    results.stale.ingestion = stale;
    // The user opens the cancel decision (the panel stops re-reading while it is open); another
    // actor cancels the import first; the user then confirms on the now-stale view.
    await page.getByTestId("ingestion-cancel").click();
    const elsewhere = await context.request.post(
      `${sourcesPath()}/${connection}/ingestions/${stale}/cancel`,
    );
    expect(elsewhere.status()).toBe(200);
    await page.getByTestId("ingestion-cancel-confirm-button").click();
    await expect
      .poll(() => page.getByTestId("ingestion-message").textContent())
      .toBe(codeText("ingestion_not_cancellable", "en"));
    await expect.poll(() => stateOf(page), { timeout: STEP_TIMEOUT }).toBe("Cancelled");
    await context.close();
  });

  test("J3 failure: the typed reason, in words (English and Arabic)", async () => {
    const context = await as("admin");
    const page = await context.newPage();
    await openSourceScreen(page);
    const connection = await createS3Source(page, context, "p6-failed", "fake/");
    // The reason is a sentence in both languages, never the raw code.
    expect(codeText("content_type_mismatch", "en")).not.toBe("content_type_mismatch");
    expect(codeText("content_type_mismatch", "ar")).not.toBe("content_type_mismatch");
    await startFromPanel(page, "p6-failed");
    await expect
      .poll(() => stateOf(page), { timeout: STEP_TIMEOUT })
      .toBe(`Failed — ${codeText("content_type_mismatch", "en")}`);
    results.failed.ingestion = await importId(context, connection, "p6-failed");
    // The same import in Arabic, from "/" with the language chosen there.
    const ar = await context.newPage();
    await fromFrontDoor(
      ar,
      "Dataset source and purpose authorization",
      { organizationId: IDS.org1, projectId: IDS.p1 },
      '[data-testid="dataset-source-selector"]',
      "ar",
    );
    await ar.getByTestId(`dataset-source-option-${connection}`).click();
    await expect
      .poll(() => ar.getByTestId(`ingestion-item-state-${results.failed.ingestion}`).textContent())
      .toBe(`فشل — ${codeText("content_type_mismatch", "ar")}`);
    await context.close();
  });
});

describe("J: concurrency, reopening and outages (control-plane rulings a-c)", () => {
  test("J4 two panels drive the same import at once: the refused step is said in words; nothing lost or doubled", async () => {
    const a = await as("admin");
    const pageA = await a.newPage();
    await openSourceScreen(pageA);
    const connection = await createS3Source(pageA, a, "p6-two", "big/");
    // The first step from each panel is held until both are waiting, then both go at once.
    let release!: () => void;
    const together = new Promise<void>((r) => (release = r));
    let waiting = 0;
    let holding = true;
    const hold = async (route: Route) => {
      if (holding) {
        waiting += 1;
        if (waiting === 2) {
          holding = false;
          release();
        }
        await together;
      }
      await route.continue();
    };
    await pageA.route("**/ingestions/*/run", hold);
    await startFromPanel(pageA, "p6-two");
    const ingestion = await importId(a, connection, "p6-two");
    results.two.ingestion = ingestion;
    const b = await as("admin");
    const pageB = await b.newPage();
    await pageB.route("**/ingestions/*/run", hold);
    await openImport(pageB, connection, ingestion);
    await pageB.getByTestId("ingestion-continue").click();
    const refused = t6("anotherStep", "en");
    await expect
      .poll(async () => [await messageOf(pageA), await messageOf(pageB)], {
        timeout: STEP_TIMEOUT,
        interval: 50,
      })
      .toContain(refused);
    await expect.poll(() => stateOf(pageA), { timeout: STEP_TIMEOUT }).toBe("Completed");
    await expect.poll(() => stateOf(pageB), { timeout: STEP_TIMEOUT }).toBe("Completed");
    expect(await pageA.getByTestId("ingestion-parts").textContent()).toBe("3");
    expect(await pageB.getByTestId("ingestion-parts").textContent()).toBe("3");
    await a.close();
    await b.close();
  });

  test("J5 the page closed mid-import and opened again: the stored state, then Continue to the exact result", async () => {
    const context = await as("admin");
    const page = await context.newPage();
    await openSourceScreen(page);
    const connection = await createS3Source(page, context, "p6-reopen", "big/");
    await startFromPanel(page, "p6-reopen");
    await expect
      .poll(() => page.getByTestId("ingestion-parts").textContent(), { timeout: STEP_TIMEOUT })
      .toBe("1");
    const ingestion = await importId(context, connection, "p6-reopen");
    results.reopen.ingestion = ingestion;
    await page.close();
    const again = await context.newPage();
    await openImport(again, connection, ingestion);
    // What the panel shows is what the API has stored.
    const stored = (await (
      await context.request.get(`${sourcesPath()}/${connection}/ingestions/${ingestion}`)
    ).json()) as { parts_stored: number; status: string };
    expect(stored.status).not.toBe("completed");
    await expect
      .poll(() => again.getByTestId("ingestion-parts").textContent())
      .toBe(String(stored.parts_stored));
    expect(await again.getByTestId("ingestion-paused").isVisible()).toBe(true);
    await again.getByTestId("ingestion-continue").click();
    await expect.poll(() => stateOf(again), { timeout: STEP_TIMEOUT }).toBe("Completed");
    expect(await again.getByTestId("ingestion-parts").textContent()).toBe("3");
    await context.close();
  });

  test("J6 a transient outage mid-step: Blocked in words, no step on a timer; the source back and Continue completes it", async () => {
    const context = await as("admin");
    const page = await context.newPage();
    await openSourceScreen(page);
    const connection = await createS3Source(
      page,
      context,
      "p6-transient",
      "train/",
      ["training"],
      RELAY_ENDPOINT,
    );
    const runs: number[] = [];
    page.on("request", (r) => {
      if (r.method() === "POST" && r.url().endsWith("/run")) runs.push(Date.now());
    });
    // The import starts with the source up (its snapshot is taken); its first step is held until
    // the source is switched off, so the step meets a real outage.
    let goOn!: () => void;
    const off = new Promise<void>((r) => (goOn = r));
    await page.route("**/ingestions/*/run", async (route) => {
      await off;
      await route.continue();
    });
    await startFromPanel(page, "p6-transient");
    results.transient.ingestion = await importId(context, connection, "p6-transient");
    writeFileSync(SOURCE_DOWN, "down");
    goOn();
    await expect
      .poll(() => stateOf(page), { timeout: STEP_TIMEOUT })
      .toBe(`Blocked — ${codeText("source_unavailable", "en")}`);
    expect(await messageOf(page)).toBe(t6("blockedStopped", "en"));
    // A quiet interval: no step on any timer (a loop would have made several in 8 s).
    const seen = runs.length;
    await page.waitForTimeout(8_000);
    expect(runs.length).toBe(seen);
    expect(seen).toBe(1);
    rmSync(SOURCE_DOWN, { force: true });
    await page.getByTestId("ingestion-continue").click();
    await expect.poll(() => stateOf(page), { timeout: STEP_TIMEOUT }).toBe("Completed");
    // After Continue the steps run again, one at a time, at least the step gap apart.
    expect(runs.length).toBeGreaterThanOrEqual(2);
    for (let i = 2; i < runs.length; i++)
      expect(runs[i]! - runs[i - 1]!).toBeGreaterThanOrEqual(900);
    await context.close();
  });
});

describe("N: refusals", () => {
  test("N1 an ml_engineer may not start a held-out import: the typed 403, nothing started", async () => {
    const admin = await as("admin");
    const adminPage = await admin.newPage();
    await openSourceScreen(adminPage);
    await createS3Source(adminPage, admin, "p6-heldout", "train/", [
      "training",
      "held_out_evaluation",
    ]);
    await admin.close();
    const context = await as("mle");
    const page = await context.newPage();
    await openSourceScreen(page);
    const listed = await context.request.get(sourcesPath());
    const id = ((await listed.json()) as { id: string; display_name: string }[]).find(
      (c) => c.display_name === "p6-heldout",
    )!.id;
    await page.getByTestId(`dataset-source-option-${id}`).click();
    await page.getByTestId("ingestion-panel").waitFor();
    await startFromPanel(page, "p6-mle", "held_out_evaluation");
    await expect
      .poll(() => page.getByTestId("ingestion-message").textContent())
      .toBe(codeText("purpose_forbidden", "en"));
    await context.close();
  });

  test("N2 a viewer: no source list and no panel; the ingestion routes forced are refused", async () => {
    const admin = await as("admin");
    const listed = await admin.request.get(sourcesPath());
    const id = ((await listed.json()) as { id: string; display_name: string }[]).find(
      (c) => c.display_name === "p6-journey",
    )!.id;
    await admin.close();
    const context = await as("viewer");
    const page = await context.newPage();
    await openSourceScreen(page);
    await expect
      .poll(() => page.getByTestId("dataset-source-list-error").textContent())
      .toBe("You do not have permission for this action. Ask an administrator for access.");
    expect(await page.getByTestId("ingestion-panel").count()).toBe(0);
    const forced = await context.request.post(`${sourcesPath()}/${id}/ingestions`, {
      headers: { "Idempotency-Key": "p6-viewer-0001" },
      data: { purpose: "training", dataset_name: "p6-viewer" },
    });
    expect(forced.status()).toBe(403);
    const listForced = await context.request.get(`${sourcesPath()}/${id}/ingestions`);
    expect(listForced.status()).toBe(403);
    await context.close();
  });

  test("N3 another organization: refused on this organization's imports; no panel on its project here", async () => {
    const admin = await as("admin");
    const listed = await admin.request.get(sourcesPath());
    const id = ((await listed.json()) as { id: string; display_name: string }[]).find(
      (c) => c.display_name === "p6-journey",
    )!.id;
    const page = await admin.newPage();
    await openSourceScreen(page, IDS.org1, IDS.p2);
    await page.getByTestId("dataset-source-empty-state").waitFor();
    expect(await page.getByTestId("ingestion-panel").count()).toBe(0);
    await admin.close();
    const other = await as("org2admin");
    // In the browser: this organization's source screen, opened from "/" by the other
    // organization's admin, lists nothing and offers no panel.
    const otherPage = await other.newPage();
    await openSourceScreen(otherPage, IDS.org1, IDS.p1);
    await otherPage.getByTestId("dataset-source-list-error").waitFor({ timeout: 30_000 });
    expect(await otherPage.getByTestId("ingestion-panel").count()).toBe(0);
    expect(await otherPage.getByTestId(`dataset-source-option-${id}`).count()).toBe(0);
    const read = await other.request.get(
      `${sourcesPath()}/${id}/ingestions/${results.journey.ingestion}`,
    );
    expect(read.status()).toBe(403);
    const ownPath = await other.request.post(`${sourcesPath(IDS.org2, IDS.p2)}/${id}/ingestions`, {
      headers: { "Idempotency-Key": "p6-org2-0001" },
      data: { purpose: "training", dataset_name: "p6-org2" },
    });
    expect(ownPath.status()).toBe(404);
    await other.close();
  });
});
