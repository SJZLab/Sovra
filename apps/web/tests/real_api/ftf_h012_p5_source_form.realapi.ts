// @vitest-environment node
//
// FTF-H012-P5 -- the source form in REAL Chromium, on the production build (`next build` +
// `next start`), against the REAL API (connection, ingestion and mapping routes on PostgreSQL 16 as
// sovra_app, OpenBao, SeaweedFS), every journey starting at "/" (Law 6). The user is a real signed
// `sovra_session` cookie; the API's own session resolver and membership table decide the role.
//
// Run by tests/integration/test_ftf_h012_p5_source_form.py, which boots the services, passes them
// in the environment and afterwards checks the database and OpenBao independently; not part of the
// default vitest include.
import { spawn, spawnSync, type ChildProcess } from "node:child_process";
import { readFileSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";

import { chromium, type Browser, type BrowserContext, type Page } from "@playwright/test";
import { afterAll, beforeAll, describe, expect, test } from "vitest";

import {
  INGESTION_TYPES,
  buildSourceBody,
  initialSettings,
} from "../../components/dataset-factory/dataset_source_config";
import { SOURCE_TYPES } from "../../components/dataset-factory/dataset_source_contract.gen";
import { browserLaunchOptions } from "../support/browser_launch";

function required(name: string): string {
  const value = process.env[name];
  if (!value) throw new Error(`${name} is required (run via the FTF-H012-P5 harness)`);
  return value;
}

const API = required("P5_API_BASE");
const WEB_PORT = Number(required("P5_WEB_PORT"));
const WEB = `http://127.0.0.1:${WEB_PORT}`;
const IDS = JSON.parse(required("P5_IDS")) as Record<"org1" | "org2" | "p1" | "p2", string>;
const COOKIE_NAME = required("P5_COOKIE_NAME");
const COOKIES = JSON.parse(required("P5_COOKIES")) as Record<
  "admin" | "viewer" | "org2admin",
  string
>;
const S3_SOURCE = JSON.parse(required("P5_S3")) as Record<string, string>;
const RESULTS = required("P5_RESULTS");
const APP_DIR = resolve(__dirname, "../..");
const NEXT_BIN = resolve(APP_DIR, "node_modules/next/dist/bin/next");

interface Vector {
  name: string;
  type: string;
  values: Record<string, string>;
  filters: { column: string; op: string; valueType: string; value: string }[];
  schema: Record<string, string[]>;
  valid: boolean;
  field?: string;
}
const VECTORS: Vector[] = JSON.parse(
  readFileSync(
    resolve(APP_DIR, "../../packages/contracts/test-vectors/dataset-source-settings.json"),
    "utf8",
  ),
).vectors;

const results = {
  created: {} as Record<string, string>,
  forced: {} as Record<string, string>,
  journey: { connection: "", dataset: "" },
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

/** "/" -> the journey's own form on the front door -> its page. */
async function fromFrontDoor(
  page: Page,
  title: string,
  values: Record<string, string>,
  ready: string,
): Promise<void> {
  await page.goto(`${WEB}/`);
  const section = page.locator("section", { has: page.locator("h2", { hasText: title }) });
  for (const [name, value] of Object.entries(values)) {
    await section.locator(`input[name="${name}"]`).fill(value);
  }
  await section.getByRole("button", { name: "Open" }).click();
  await page.locator(ready).waitFor({ timeout: 30_000 });
}

const SOURCE_TITLE = "Dataset source and purpose authorization";

async function openSourceForm(page: Page, org = IDS.org1, project = IDS.p1) {
  await fromFrontDoor(
    page,
    SOURCE_TITLE,
    { organizationId: org, projectId: project },
    '[data-testid="dataset-source-selector"]',
  );
}

async function fillBase(page: Page, type: string, name: string) {
  await page.getByTestId("dataset-source-form").waitFor();
  await page.getByTestId("dataset-source-type-select").selectOption(type);
  await page.getByTestId("dataset-source-display-name-input").fill(name);
  await page.getByTestId("dataset-source-purpose-training").check();
  await page.getByTestId("dataset-source-security-classification-select").selectOption("internal");
}

async function fillVector(page: Page, v: Pick<Vector, "values" | "filters" | "schema">) {
  for (const [key, value] of Object.entries(v.values)) {
    const field = page.getByTestId(`dataset-source-setting-${key}`);
    const tag = await field.evaluate((el) => el.tagName);
    if (tag === "SELECT") await field.selectOption(value);
    else await field.fill(value);
  }
  for (const [i, row] of v.filters.entries()) {
    await page.getByTestId("dataset-source-add-filter").click();
    await page.getByTestId(`dataset-source-setting-filter-${i}-column`).selectOption(row.column);
    await page.getByTestId(`dataset-source-setting-filter-${i}-op`).selectOption(row.op);
    await page.getByTestId(`dataset-source-setting-filter-${i}-type`).selectOption(row.valueType);
    const value = page.getByTestId(`dataset-source-setting-filter-${i}-value`);
    if (row.valueType === "boolean") await value.selectOption(row.value);
    else await value.fill(row.value);
  }
  for (const [field, kinds] of Object.entries(v.schema)) {
    for (const kind of kinds)
      await page.getByTestId(`dataset-source-schema-${field}-${kind}`).check();
  }
}

async function confirmAndCreate(page: Page) {
  await page.getByTestId("dataset-source-review-button").click();
  await page.getByTestId("dataset-source-preview").waitFor();
  await page.getByTestId("dataset-source-confirm-button").click();
}

function credentialValues(type: string, v: Vector): string[] {
  const keys: Record<string, string[]> = {
    s3: ["s3_access_key_id", "s3_secret_access_key"],
    minio: ["s3_access_key_id", "s3_secret_access_key"],
    database: ["db_username", "db_password"],
  };
  return (keys[type] ?? ["rest_auth_value"]).map((k) => v.values[k]!);
}

const sourcesPath = (org = IDS.org1, project = IDS.p1) =>
  `${API}/api/v1/organizations/${org}/projects/${project}/dataset-sources`;

async function listed(context: BrowserContext): Promise<Record<string, unknown>[]> {
  const response = await context.request.get(sourcesPath());
  expect(response.status()).toBe(200);
  return (await response.json()) as Record<string, unknown>[];
}

describe("F: a source of every type created through the form", () => {
  for (const type of [...INGESTION_TYPES, "upload"]) {
    test(`${type}: created from "/" and read back from the API`, async () => {
      const context = await as("admin");
      const page = await context.newPage();
      await openSourceForm(page);
      const name = `p5-${type}`;
      // Every console call's ARGUMENT VALUES (an object logged shows as "Object" in text()).
      const consoleCalls: Promise<string>[] = [];
      page.on("console", (m) =>
        consoleCalls.push(
          Promise.all(
            m.args().map((a) =>
              a.jsonValue().then(
                (v: unknown) => JSON.stringify(v) ?? String(v),
                () => String(a),
              ),
            ),
          ).then((values) => values.join(" ")),
        ),
      );
      const created = page.waitForResponse(
        (r) => r.url() === sourcesPath() && r.request().method() === "POST",
      );
      await fillBase(page, type, name);
      const vector = VECTORS.find((v) => v.valid && v.type === type);
      if (type !== "upload") await fillVector(page, vector!);
      await confirmAndCreate(page);
      await page.getByTestId("dataset-source-authorization-section").waitFor();
      // FTF-H012-P5 (control-plane ruling): the credential never comes back from the API and never
      // lands in the page, the URL, browser storage or the console.
      const response = await (await created).text();
      const secrets = type === "upload" ? [] : credentialValues(type, vector!);
      const listedText = JSON.stringify(await listed(context));
      const stored = await page.evaluate(() =>
        JSON.stringify({ ...window.localStorage, ...window.sessionStorage }),
      );
      const html = await page.content();
      const logged = await Promise.all(consoleCalls);
      for (const secret of secrets) {
        expect(response, "the create response echoes no credential").not.toContain(secret);
        expect(listedText, "the stored source read back carries no credential").not.toContain(
          secret,
        );
        expect(page.url()).not.toContain(encodeURIComponent(secret));
        expect(stored).not.toContain(secret);
        expect(html).not.toContain(secret);
        expect(logged.join("\n")).not.toContain(secret);
      }
      const row = (await listed(context)).find((c) => c.display_name === name)!;
      expect(row.source_type).toBe(type);
      expect(row.has_connection_config).toBe(type !== "upload");
      expect(row.has_credential).toBe(type !== "upload");
      results.created[type] = String(row.id);
      await context.close();
    });
  }
});

describe("N: refusals", () => {
  test("N1 the form offers exactly the API's types; an unshipped type forced is refused", async () => {
    const context = await as("admin");
    const page = await context.newPage();
    await openSourceForm(page);
    const offered = await page
      .getByTestId("dataset-source-type-select")
      .locator("option")
      .evaluateAll((options) => options.map((o) => (o as HTMLOptionElement).value));
    expect([...offered].sort()).toEqual([...SOURCE_TYPES].sort());
    const forced = await context.request.post(sourcesPath(), {
      data: {
        source_type: "ftp",
        display_name: "p5-forced-ftp",
        allowed_purposes: ["training"],
        security_classification: "internal",
      },
    });
    expect(forced.status()).toBe(400);
    expect(((await forced.json()) as { detail: string }).detail).toContain("source_type");
    await context.close();
  });

  for (const type of INGESTION_TYPES) {
    test(`N2 ${type}: a malformed setting is refused by the form and nothing is sent`, async () => {
      // minio shares the s3 connector's settings, production_conversations the trace settings.
      const like =
        ({ minio: "s3", production_conversations: "agent_traces" } as Record<string, string>)[
          type
        ] ?? type;
      // A refusal of a setting the form shows (a trace vector with no fields has no schema rows).
      const v = VECTORS.find((x) => !x.valid && x.type === like && x.field !== "rest_fields")!;
      const context = await as("admin");
      const page = await context.newPage();
      const posts: string[] = [];
      page.on("request", (r) => {
        if (r.method() === "POST") posts.push(r.url());
      });
      await openSourceForm(page);
      await fillBase(page, type, `p5-bad-${type}`);
      await fillVector(page, v);
      await page.getByTestId("dataset-source-review-button").click();
      const summary = page.locator('[role="alert"][tabindex="-1"]');
      await expect.poll(() => summary.evaluate((el) => el === document.activeElement)).toBe(true);
      const target =
        v.field === "schema" ? "dataset-source-trace-schema" : `dataset-source-setting-${v.field}`;
      expect(await summary.locator(`a[href="#${target}"]`).count()).toBe(1);
      expect(await page.getByTestId("dataset-source-preview").count()).toBe(0);
      expect(posts).toEqual([]);
      await context.close();
    });
  }

  test("N2 forced past the form: the API stores a malformed setting and the ingestion start refuses it; direct upload is not an ingestion source", async () => {
    const context = await as("admin");
    const bad = VECTORS.find((v) => !v.valid && v.type === "s3" && v.field === "s3_bucket")!;
    const body = buildSourceBody("s3", {
      ...initialSettings(),
      values: { ...initialSettings().values, ...bad.values },
    });
    const made = await context.request.post(sourcesPath(), {
      data: {
        source_type: "s3",
        display_name: "p5-forced-malformed",
        allowed_purposes: ["training"],
        security_classification: "internal",
        ...body,
      },
    });
    expect(made.status()).toBe(201);
    const id = String(((await made.json()) as { id: string }).id);
    results.forced.malformed = id;
    const start = await context.request.post(`${sourcesPath()}/${id}/ingestions`, {
      headers: { "Idempotency-Key": "p5-forced-malformed-0001" },
      data: { purpose: "training", dataset_name: "p5-forced" },
    });
    expect(start.status()).toBe(422);
    expect(await start.json()).toEqual({ detail: "source_config_invalid" });
    // The same for the other two connectors: stored, then refused at the ingestion start.
    for (const [type, field] of [
      ["database", "db_host"],
      ["api", "rest_endpoint"],
    ] as const) {
      const badOne = VECTORS.find((v) => !v.valid && v.type === type && v.field === field)!;
      const forced = await context.request.post(sourcesPath(), {
        data: {
          source_type: type,
          display_name: `p5-forced-${type}`,
          allowed_purposes: ["training"],
          security_classification: "internal",
          ...buildSourceBody(type, {
            ...initialSettings(),
            values: { ...initialSettings().values, ...badOne.values },
            filters: badOne.filters as never,
            schema: badOne.schema,
          }),
        },
      });
      expect(forced.status(), type).toBe(201);
      const forcedId = String(((await forced.json()) as { id: string }).id);
      results.forced[type] = forcedId;
      const refused = await context.request.post(`${sourcesPath()}/${forcedId}/ingestions`, {
        headers: { "Idempotency-Key": `p5-forced-${type}-0001` },
        data: { purpose: "training", dataset_name: "p5-forced" },
      });
      expect(refused.status(), type).toBe(422);
      expect(await refused.json(), type).toEqual({ detail: "source_config_invalid" });
    }
    const upload = await context.request.post(
      `${sourcesPath()}/${results.created.upload}/ingestions`,
      {
        headers: { "Idempotency-Key": "p5-forced-upload-0001" },
        data: { purpose: "training", dataset_name: "p5-forced" },
      },
    );
    expect(upload.status()).toBe(409);
    expect(await upload.json()).toEqual({ detail: "not_an_ingestion_source" });
    await context.close();
  });

  test("N3 a role without the permission: the refusal is shown and nothing is created", async () => {
    const context = await as("viewer");
    const page = await context.newPage();
    await openSourceForm(page);
    await expect
      .poll(() => page.getByTestId("dataset-source-list-error").textContent())
      .toBe("You do not have permission for this action. Ask an administrator for access.");
    await fillBase(page, "s3", "p5-viewer");
    await fillVector(
      page,
      VECTORS.find((v) => v.valid && v.type === "s3")!,
    );
    await confirmAndCreate(page);
    await expect
      .poll(() => page.getByTestId("dataset-source-create-error").textContent())
      .toBe("You do not have permission for this action. Ask an administrator for access.");
    await context.close();
  });

  test("N4 another organization's project: the refusal is shown and nothing is created", async () => {
    const context = await as("admin");
    const page = await context.newPage();
    // This organization's path with the other organization's project.
    await openSourceForm(page, IDS.org1, IDS.p2);
    // Row-level security: this organization sees no source of that project (an empty list).
    await page.getByTestId("dataset-source-empty-state").waitFor();
    await fillBase(page, "s3", "p5-foreign");
    await fillVector(
      page,
      VECTORS.find((v) => v.valid && v.type === "s3")!,
    );
    await confirmAndCreate(page);
    await expect
      .poll(() => page.getByTestId("dataset-source-create-error").textContent())
      .toBe("The project could not be found.");
    // The other organization's own path: this user has no role there.
    const other = await context.newPage();
    await openSourceForm(other, IDS.org2, IDS.p2);
    await expect
      .poll(() => other.getByTestId("dataset-source-list-error").textContent())
      .toBe("You do not have permission for this action. Ask an administrator for access.");
    await context.close();
  });
});

describe("J: one composed journey on the real object store", () => {
  test("J1 S3 source from the form -> ingestion through the real routes -> the dataset version visible", async () => {
    const context = await as("admin");
    const page = await context.newPage();
    await openSourceForm(page);
    await fillBase(page, "s3", "p5-journey");
    await fillVector(page, {
      values: {
        s3_endpoint: S3_SOURCE.endpoint!,
        s3_region: S3_SOURCE.region!,
        s3_bucket: S3_SOURCE.bucket!,
        s3_prefix: S3_SOURCE.prefix!,
        s3_access_key_id: S3_SOURCE.access_key_id!,
        s3_secret_access_key: S3_SOURCE.secret_access_key!,
      },
      filters: [],
      schema: {},
    });
    await confirmAndCreate(page);
    await page.getByTestId("dataset-source-authorization-section").waitFor();
    const connection = String(
      (await listed(context)).find((c) => c.display_name === "p5-journey")!.id,
    );
    results.journey.connection = connection;
    const started = await context.request.post(`${sourcesPath()}/${connection}/ingestions`, {
      headers: { "Idempotency-Key": "p5-journey-0001" },
      data: { purpose: "training", dataset_name: "p5-journey" },
    });
    expect(started.status()).toBe(201);
    const ingestion = (await started.json()) as { id: string; status: string };
    let view: { status: string; dataset_id?: string | null } = ingestion;
    for (let i = 0; i < 20 && view.status === "capturing"; i++) {
      const ran = await context.request.post(
        `${sourcesPath()}/${connection}/ingestions/${ingestion.id}/run`,
      );
      expect(ran.status()).toBe(200);
      view = (await ran.json()) as typeof view;
    }
    expect(view.status).toBe("completed");
    results.journey.dataset = String(view.dataset_id);
    // The dataset version, in the browser: the mapping page reads its rows.
    const mapping = await context.newPage();
    await fromFrontDoor(
      mapping,
      "Dataset preview, field mapping and approval",
      { organizationId: IDS.org1, projectId: IDS.p1, datasetId: results.journey.dataset },
      '[data-testid="mapping-versions-empty"]',
    );
    await mapping.getByRole("radio", { name: /JSON Lines/ }).check();
    await mapping.getByTestId("probe-button").click();
    await mapping.getByTestId("probe-records").waitFor({ timeout: 60_000 });
    expect(await mapping.getByTestId("probe-records").textContent()).toContain("CANARY-P5");
    await context.close();
  });
});
