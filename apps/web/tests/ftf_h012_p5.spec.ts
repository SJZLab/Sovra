// @vitest-environment jsdom
//
// FTF-H012-P5 -- the FTF-0500A source form offers exactly the API's source types and sends each
// type's `connection_config` and credential in the API's own shapes.
//
// V  the shared vectors (packages/contracts/test-vectors/dataset-source-settings.json): the form's
//    rules accept exactly the valid ones and send exactly their body; for each invalid one they
//    name the field. tests/tasks/test_ftf_h012_p5.py runs the same bodies through the API's real
//    parsers (valid accepted, invalid refused), so the two sides are proven to agree.
// C  the generated contract: the types offered are the API's, and each connector's body has
//    exactly the API's key sets.
// U  the rendered form (jsdom, real component, mocked fetch): per type the settings shown, the
//    POST body, the review step never showing a secret, field errors on leaving a field and in a
//    focused summary on Review (both languages), filters and the trace schema, direct upload.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { createElement } from "react";

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";

import {
  DIRECT_UPLOAD_TYPES,
  INGESTION_TYPES,
  buildSourceBody,
  connectorOf,
  fieldsFor,
  initialSettings,
  problemText,
  validateSettings,
  type FilterRow,
  type SettingsState,
} from "../components/dataset-factory/dataset_source_config";
import {
  DATABASE,
  INGESTION_CONNECTOR,
  REST,
  S3,
  SOURCE_TYPES,
} from "../components/dataset-factory/dataset_source_contract.gen";
import {
  DatasetSourceSelectorPurposeAuthorizationUi,
  datasetSourceConnectionsUrl,
} from "../components/dataset-factory/dataset_source_selector_purpose_authorization_ui";

import { phrase } from "../components/ui/phrases";

interface Vector {
  name: string;
  type: string;
  values: Record<string, string>;
  filters: FilterRow[];
  schema: Record<string, string[]>;
  valid: boolean;
  field?: string;
  body: { connection_config: Record<string, unknown>; credential: Record<string, unknown> };
}

const VECTORS: Vector[] = JSON.parse(
  readFileSync(
    resolve(__dirname, "../../../packages/contracts/test-vectors/dataset-source-settings.json"),
    "utf8",
  ),
).vectors;

function stateOf(v: Vector): SettingsState {
  const state = initialSettings();
  return {
    values: { ...state.values, ...v.values },
    filters: v.filters,
    schema: v.schema,
  };
}

describe("V: the shared vectors", () => {
  test("there are valid and invalid vectors for every connector", () => {
    for (const connector of ["s3", "database", "rest"]) {
      const of = VECTORS.filter((v) => connectorOf(v.type) === connector);
      expect(
        of.some((v) => v.valid),
        connector,
      ).toBe(true);
      expect(
        of.some((v) => !v.valid),
        connector,
      ).toBe(true);
    }
  });
  for (const v of VECTORS) {
    test(`${v.valid ? "accepts" : "refuses"}: ${v.name}`, () => {
      const problems = validateSettings(v.type, stateOf(v));
      if (v.valid) {
        expect(problems).toEqual({});
        const built = buildSourceBody(v.type, stateOf(v));
        expect(built.connection_config).toEqual(v.body.connection_config);
        expect(JSON.parse(built.credential!)).toEqual(v.body.credential);
      } else {
        expect(Object.keys(problems)).toContain(v.field);
      }
    });
  }
});

describe("C: the generated contract", () => {
  test("the form's types are the API's: the ones it reads from, then direct upload", () => {
    expect([...INGESTION_TYPES, ...DIRECT_UPLOAD_TYPES].sort()).toEqual([...SOURCE_TYPES].sort());
    expect(INGESTION_TYPES.sort()).toEqual(Object.keys(INGESTION_CONNECTOR).sort());
    expect(DIRECT_UPLOAD_TYPES).toEqual(["upload"]);
  });
  test("each connector's body has exactly the API's key sets", () => {
    const valid = (type: string) => VECTORS.find((v) => v.valid && v.type === type)!;
    for (const type of INGESTION_TYPES) {
      const v = valid(type);
      const body = buildSourceBody(type, stateOf(v));
      const config = Object.keys(body.connection_config!).sort();
      const credential = Object.keys(JSON.parse(body.credential!)).sort();
      const connector = INGESTION_CONNECTOR[type];
      if (connector === "s3") {
        expect(config).toEqual([...S3.configKeys]);
        expect(credential).toEqual([...S3.credentialKeys]);
      } else if (connector === "database") {
        expect(config).toEqual([...DATABASE.configKeys]);
        expect(credential).toEqual([...DATABASE.credentialKeys]);
      } else {
        const required = [...REST.configKeys];
        const allowed = [...required, ...REST.optionalKeys, ...REST.traceKeys];
        for (const key of required) expect(config, type).toContain(key);
        for (const key of config) expect(allowed, type).toContain(key);
        const trace = REST.traceKeys.every((k) => config.includes(k));
        expect(trace, type).toBe(type !== "api");
        expect(credential).toEqual([...REST.credentialKeys]);
      }
    }
    expect(buildSourceBody("upload", initialSettings())).toEqual({});
  });
});

const API = "https://api.example";
const ORG = "11111111-1111-1111-1111-111111111111";
const PROJ = "22222222-2222-2222-2222-222222222222";
const URL_ = datasetSourceConnectionsUrl(API, ORG, PROJ);

/** What a test makes the API answer instead of the real shape: a body, or a body that is not JSON. */
type Answer = { body: unknown } | "not json";
const answered = (a: Answer) => async () => {
  if (a === "not json") throw new SyntaxError("Unexpected token < in JSON");
  return a.body;
};

function mount(locale: "en" | "ar" = "en", replies: { create?: Answer; list?: Answer } = {}) {
  const posts: unknown[] = [];
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url === URL_ && init?.method === "POST") {
      const body = JSON.parse(init.body as string);
      posts.push(body);
      if (replies.create) return { ok: true, status: 201, json: answered(replies.create) };
      return {
        ok: true,
        status: 201,
        json: async () => ({
          id: "new-id",
          organization_id: ORG,
          project_id: PROJ,
          source_type: body.source_type,
          display_name: body.display_name,
          has_credential: "credential" in body,
          has_connection_config: "connection_config" in body,
          allowed_purposes: body.allowed_purposes,
          security_classification: body.security_classification,
          connection_status: "active",
          last_validated_at: null,
          created_by: "u",
          created_at: "2026-12-09T00:00:00+00:00",
          updated_at: "2026-12-09T00:00:00+00:00",
          revoked_at: null,
        }),
      };
    }
    if (url === URL_)
      return { ok: true, json: replies.list ? answered(replies.list) : async () => [] };
    throw new Error(`unexpected fetch ${url}`);
  });
  vi.stubGlobal("fetch", fetchMock);
  render(
    createElement(DatasetSourceSelectorPurposeAuthorizationUi, {
      apiBaseUrl: API,
      organizationId: ORG,
      projectId: PROJ,
      locale,
    }),
  );
  return { posts, fetchMock };
}

const byTestId = (id: string) => screen.getByTestId(id) as HTMLInputElement;
const setting = (key: string) => byTestId(`dataset-source-setting-${key}`);

function fillBase(type: string) {
  fireEvent.change(byTestId("dataset-source-type-select"), { target: { value: type } });
  fireEvent.change(byTestId("dataset-source-display-name-input"), { target: { value: "Source" } });
  fireEvent.click(byTestId("dataset-source-purpose-training"));
  fireEvent.change(byTestId("dataset-source-security-classification-select"), {
    target: { value: "internal" },
  });
}

function fillVector(v: Vector) {
  for (const [key, value] of Object.entries(v.values)) {
    fireEvent.change(setting(key), { target: { value } });
  }
  v.filters.forEach((row, i) => {
    fireEvent.click(byTestId("dataset-source-add-filter"));
    fireEvent.change(setting(`filter-${i}-column`), { target: { value: row.column } });
    fireEvent.change(setting(`filter-${i}-op`), { target: { value: row.op } });
    fireEvent.change(setting(`filter-${i}-type`), { target: { value: row.valueType } });
    fireEvent.change(setting(`filter-${i}-value`), { target: { value: row.value } });
  });
  for (const [field, kinds] of Object.entries(v.schema)) {
    for (const kind of kinds) fireEvent.click(byTestId(`dataset-source-schema-${field}-${kind}`));
  }
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

/** Every console call made while `run` runs, each argument serialized (objects included). */
async function consoleDuring(run: () => Promise<void>): Promise<string[]> {
  const seen: string[] = [];
  for (const method of ["log", "info", "warn", "error", "debug", "trace"] as const) {
    vi.spyOn(console, method).mockImplementation((...args: unknown[]) => {
      seen.push(
        args
          .map((a) => {
            try {
              return typeof a === "string" ? a : JSON.stringify(a);
            } catch {
              return String(a);
            }
          })
          .join(" "),
      );
    });
  }
  await run();
  return seen;
}

describe("U: the rendered form", () => {
  test("the type select offers exactly the API's types, grouped, under both languages", async () => {
    for (const locale of ["en", "ar"] as const) {
      mount(locale);
      await waitFor(() => expect(screen.getByTestId("dataset-source-form")).toBeTruthy());
      const groups = Array.from(
        byTestId("dataset-source-type-select").querySelectorAll("optgroup"),
      );
      expect(
        groups.map((g) => Array.from(g.querySelectorAll("option")).map((o) => o.value)),
      ).toEqual([[...INGESTION_TYPES], [...DIRECT_UPLOAD_TYPES]]);
      expect(groups[0]!.label).toBe(
        locale === "ar" ? "مصادر يقرأ منها المصنع" : "Sources the Factory reads from",
      );
      cleanup();
    }
  });

  for (const type of INGESTION_TYPES) {
    test(`${type}: the form shows the type's settings and POSTs exactly the API's body`, async () => {
      const v = VECTORS.find((x) => x.valid && x.type === type)!;
      const { posts } = mount();
      await waitFor(() => expect(screen.getByTestId("dataset-source-form")).toBeTruthy());
      fillBase(type);
      const { settings, secrets } = fieldsFor(type);
      for (const f of [...settings, ...secrets]) expect(setting(f.key)).toBeTruthy();
      fillVector(v);
      fireEvent.click(byTestId("dataset-source-review-button"));
      await waitFor(() => expect(screen.getByTestId("dataset-source-preview")).toBeTruthy());
      // The review step shows the settings but never a credential value.
      const preview = screen.getByTestId("dataset-source-preview").textContent ?? "";
      for (const f of secrets) expect(preview).not.toContain(v.values[f.key]!);
      expect(screen.getByTestId("dataset-source-preview-settings").textContent).toContain(
        Object.values(v.values)[0]!,
      );
      fireEvent.click(byTestId("dataset-source-confirm-button"));
      await waitFor(() => expect(posts).toHaveLength(1));
      const body = posts[0] as Record<string, unknown>;
      expect(body.connection_config).toEqual(v.body.connection_config);
      expect(JSON.parse(body.credential as string)).toEqual(v.body.credential);
      expect(Object.keys(body).sort()).toEqual([
        "allowed_purposes",
        "connection_config",
        "credential",
        "display_name",
        "security_classification",
        "source_type",
      ]);
    });
  }

  test("credentials: password inputs, never autofilled (autocomplete new-password), never rendered back, cleared after a create", async () => {
    const { posts } = mount();
    await waitFor(() => expect(screen.getByTestId("dataset-source-form")).toBeTruthy());
    for (const type of INGESTION_TYPES) {
      fireEvent.change(byTestId("dataset-source-type-select"), { target: { value: type } });
      for (const f of fieldsFor(type).secrets) {
        expect(setting(f.key).type, `${type} ${f.key}`).toBe("password");
        expect(setting(f.key).getAttribute("autocomplete"), `${type} ${f.key}`).toBe(
          "new-password",
        );
      }
    }
    const v = VECTORS.find((x) => x.valid && x.type === "database")!;
    fillBase("database");
    fillVector(v);
    const secrets = fieldsFor("database").secrets.map((f) => v.values[f.key]!);
    fireEvent.click(byTestId("dataset-source-review-button"));
    await waitFor(() => expect(screen.getByTestId("dataset-source-preview")).toBeTruthy());
    for (const secret of secrets) expect(document.body.innerHTML).not.toContain(secret);
    fireEvent.click(byTestId("dataset-source-confirm-button"));
    await waitFor(() => expect(posts).toHaveLength(1));
    await waitFor(() => expect(screen.getByTestId("dataset-source-form")).toBeTruthy());
    fireEvent.change(byTestId("dataset-source-type-select"), { target: { value: "database" } });
    // Cleared from the form's state: the same type shows its credential fields empty again.
    for (const f of fieldsFor("database").secrets) expect(setting(f.key).value).toBe("");
    for (const secret of secrets) {
      expect(document.body.innerHTML).not.toContain(secret);
      expect(window.location.href).not.toContain(encodeURIComponent(secret));
      expect(JSON.stringify({ ...window.localStorage, ...window.sessionStorage })).not.toContain(
        secret,
      );
    }
  });

  for (const type of INGESTION_TYPES) {
    test(`${type}: no console call carries a credential or the request body`, async () => {
      const v = VECTORS.find((x) => x.valid && x.type === type)!;
      const secrets = fieldsFor(type).secrets.map((f) => v.values[f.key]!);
      let sent = "";
      const logged = await consoleDuring(async () => {
        const { posts } = mount();
        await waitFor(() => expect(screen.getByTestId("dataset-source-form")).toBeTruthy());
        fillBase(type);
        fillVector(v);
        fireEvent.click(byTestId("dataset-source-review-button"));
        await waitFor(() => expect(screen.getByTestId("dataset-source-preview")).toBeTruthy());
        fireEvent.click(byTestId("dataset-source-confirm-button"));
        await waitFor(() => expect(posts).toHaveLength(1));
        sent = JSON.stringify(posts[0]);
        await waitFor(() => expect(screen.getByTestId("dataset-source-form")).toBeTruthy());
      });
      const all = logged.join("\n");
      for (const secret of secrets) expect(all).not.toContain(secret);
      expect(all).not.toContain(sent);
      expect(all).not.toContain(JSON.stringify(v.body.credential));
    });
  }

  for (const [label, answer] of [
    ["{}", { body: {} }],
    ["a source with no id", { body: { source_type: "s3", display_name: "x" } }],
    ["not JSON", "not json"],
  ] as [string, Answer][]) {
    test(`a create answered 201 with ${label} is said, nothing is added and the draft is kept`, async () => {
      const v = VECTORS.find((x) => x.valid && x.type === "s3")!;
      const { posts } = mount("en", { create: answer });
      await waitFor(() => expect(screen.getByTestId("dataset-source-form")).toBeTruthy());
      fillBase("s3");
      fillVector(v);
      fireEvent.click(byTestId("dataset-source-review-button"));
      await waitFor(() => expect(screen.getByTestId("dataset-source-preview")).toBeTruthy());
      fireEvent.click(byTestId("dataset-source-confirm-button"));
      await waitFor(() => expect(posts).toHaveLength(1));
      await waitFor(() =>
        expect(screen.getByTestId("dataset-source-create-error").textContent).toBe(
          phrase("responseMalformedRetryable", "en"),
        ),
      );
      // Nothing was taken as a source, and the user's entries are still there to try again.
      expect(screen.queryByTestId("dataset-source-authorization-section")).toBeNull();
      expect(screen.queryByTestId("ingestion-panel")).toBeNull();
      expect(screen.getByTestId("dataset-source-preview")).toBeTruthy();
    });
  }

  for (const [label, answer] of [
    ["a null item", { body: [null] }],
    ["an item with no id", { body: [{ source_type: "s3", display_name: "x" }] }],
    ["not JSON", "not json"],
  ] as [string, Answer][]) {
    test(`a source list answered 200 with ${label} is said as a retryable error`, async () => {
      mount("en", { list: answer });
      await waitFor(() =>
        expect(screen.getByTestId("dataset-source-list-error").textContent).toBe(
          phrase("responseMalformedRetryable", "en"),
        ),
      );
    });
  }

  test("direct upload: a note, no settings, and a body with neither settings nor credential", async () => {
    const { posts } = mount();
    await waitFor(() => expect(screen.getByTestId("dataset-source-form")).toBeTruthy());
    fillBase("upload");
    expect(screen.getByTestId("dataset-source-upload-note").textContent).toContain("Direct upload");
    expect(screen.queryByTestId("dataset-source-settings")).toBeNull();
    fireEvent.click(byTestId("dataset-source-review-button"));
    await waitFor(() => expect(screen.getByTestId("dataset-source-preview")).toBeTruthy());
    expect(screen.queryByTestId("dataset-source-preview-settings")).toBeNull();
    fireEvent.click(byTestId("dataset-source-confirm-button"));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0]).toEqual({
      source_type: "upload",
      display_name: "Source",
      allowed_purposes: ["training"],
      security_classification: "internal",
    });
  });

  test("a field's error shows when it is left, under it and linked; nothing on typing alone", async () => {
    mount();
    await waitFor(() => expect(screen.getByTestId("dataset-source-form")).toBeTruthy());
    fillBase("s3");
    fireEvent.change(setting("s3_bucket"), { target: { value: "Bad_Bucket" } });
    expect(document.getElementById("dataset-source-setting-s3_bucket-error")).toBeNull();
    fireEvent.blur(setting("s3_bucket"));
    const error = document.getElementById("dataset-source-setting-s3_bucket-error");
    expect(error?.textContent).toBe(
      "Use 3-63 lowercase letters, digits, dots or hyphens, starting and ending with a letter or digit.",
    );
    expect(setting("s3_bucket").getAttribute("aria-describedby")).toContain(
      "dataset-source-setting-s3_bucket-error",
    );
    expect(setting("s3_bucket").getAttribute("aria-invalid")).toBe("true");
  });

  for (const locale of ["en", "ar"] as const) {
    test(`${locale}: Review with invalid settings sends nothing, focuses a summary linking each field`, async () => {
      const { fetchMock } = mount(locale);
      await waitFor(() => expect(screen.getByTestId("dataset-source-form")).toBeTruthy());
      fillBase("database");
      fireEvent.change(setting("db_host"), { target: { value: "postgres://db" } });
      fireEvent.click(byTestId("dataset-source-review-button"));
      await waitFor(() => expect(document.activeElement?.getAttribute("role")).toBe("alert"));
      const summary = document.activeElement as HTMLElement;
      const links = Array.from(summary.querySelectorAll("a")).map((a) => [
        a.getAttribute("href"),
        a.textContent,
      ]);
      expect(links).toContainEqual([
        "#dataset-source-setting-db_host",
        locale === "ar"
          ? "أدخل اسم مضيف أو عنوان IP، دون بروتوكول أو منفذ."
          : "Enter a host name or IP address, without a scheme or port.",
      ]);
      expect(links).toContainEqual([
        "#dataset-source-setting-db_table",
        locale === "ar" ? "أدخل الجدول." : "Enter the Table.",
      ]);
      expect(screen.queryByTestId("dataset-source-preview")).toBeNull();
      expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
      // Every message is in the page's language.
      const arabic = /[؀-ۿ]/;
      for (const [, text] of links)
        expect(arabic.test(text ?? ""), text ?? "").toBe(locale === "ar");
    });
  }

  test("filters: added, typed, refused off the exported columns, and removed", async () => {
    const { posts } = mount();
    await waitFor(() => expect(screen.getByTestId("dataset-source-form")).toBeTruthy());
    fillBase("database");
    const v = VECTORS.find((x) => x.valid && x.type === "database" && x.filters.length > 0)!;
    fillVector({ ...v, filters: [] });
    fireEvent.click(byTestId("dataset-source-add-filter"));
    fireEvent.change(setting("filter-0-column"), { target: { value: "id" } });
    fireEvent.change(setting("filter-0-type"), { target: { value: "integer" } });
    fireEvent.change(setting("filter-0-value"), { target: { value: "x1" } });
    fireEvent.click(byTestId("dataset-source-review-button"));
    await waitFor(() =>
      expect(document.getElementById("dataset-source-setting-filter-0-value-error")).toBeTruthy(),
    );
    fireEvent.change(setting("filter-0-value"), { target: { value: "-7" } });
    fireEvent.click(byTestId("dataset-source-add-filter"));
    fireEvent.change(setting("filter-1-type"), { target: { value: "boolean" } });
    fireEvent.click(byTestId("dataset-source-filter-1-remove"));
    expect(screen.queryByTestId("dataset-source-filter-1")).toBeNull();
    fireEvent.click(byTestId("dataset-source-review-button"));
    await waitFor(() => expect(screen.getByTestId("dataset-source-preview")).toBeTruthy());
    fireEvent.click(byTestId("dataset-source-confirm-button"));
    await waitFor(() => expect(posts).toHaveLength(1));
    const config = (posts[0] as { connection_config: { filters: unknown[] } }).connection_config;
    expect(config.filters).toEqual([{ column: "id", op: "eq", value: -7 }]);
  });

  test("traces: the schema offers each exported field's types and fixes the time field to text", async () => {
    mount("ar");
    await waitFor(() => expect(screen.getByTestId("dataset-source-form")).toBeTruthy());
    fillBase("agent_traces");
    fireEvent.change(setting("rest_fields"), { target: { value: "id, at" } });
    fireEvent.change(setting("trace_time_field"), { target: { value: "at" } });
    expect(screen.getByTestId("dataset-source-schema-id")).toBeTruthy();
    expect(screen.queryByTestId("dataset-source-schema-at")).toBeNull();
    expect(screen.getByTestId("dataset-source-schema-time-field").textContent).toBe(
      "at: نص (حقل الوقت)",
    );
    const problems = validateSettings("agent_traces", {
      ...initialSettings(),
      values: { ...initialSettings().values, rest_fields: "id, at", trace_time_field: "at" },
    });
    expect(problemText(problems.schema!, "en")).toBe(
      "Check at least one type for every exported field.",
    );
  });
});
