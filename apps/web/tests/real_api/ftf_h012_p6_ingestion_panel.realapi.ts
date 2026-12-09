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
import { writeFileSync } from "node:fs";
import { resolve } from "node:path";

import { chromium, type Browser, type BrowserContext, type Page } from "@playwright/test";
import { afterAll, beforeAll, describe, expect, test } from "vitest";

import { codeText } from "../../components/dataset-factory/strings_h012_p6";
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
const APP_DIR = resolve(__dirname, "../..");
const NEXT_BIN = resolve(APP_DIR, "node_modules/next/dist/bin/next");
const STEP_TIMEOUT = 120_000;

const results = {
  journey: { connection: "", ingestion: "", dataset: "" },
  cancel: { ingestion: "" },
  stale: { ingestion: "" },
  failed: { ingestion: "" },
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
): Promise<string> {
  await page.getByTestId("dataset-source-type-select").selectOption("s3");
  await page.getByTestId("dataset-source-display-name-input").fill(name);
  for (const p of purposes) await page.getByTestId(`dataset-source-purpose-${p}`).check();
  await page.getByTestId("dataset-source-security-classification-select").selectOption("internal");
  for (const [key, value] of Object.entries({
    s3_endpoint: S3_SOURCE.endpoint!,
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

/** The id of the panel's current import, read from its list (the API's own record). */
async function importId(context: BrowserContext, connection: string, name: string) {
  const response = await context.request.get(`${sourcesPath()}/${connection}/ingestions`);
  const items = ((await response.json()) as { items: { id: string; dataset_name: string }[] })
    .items;
  return items.find((i) => i.dataset_name === name)!.id;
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
