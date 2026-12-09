// @vitest-environment jsdom
//
// FTF-H029-P0-F1 (F-A): the dataset-source journey is declared bilingual, so under Arabic its three
// closed vocabularies (source type, security classification, purpose) read as Arabic labels, with
// the option values still the API codes. English stays the raw code, byte-identical to the
// certified FTF-0500 proofs.
import { createElement } from "react";

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, test, vi } from "vitest";

import {
  DATASET_SOURCE_PURPOSES,
  DATASET_SOURCE_SECURITY_CLASSIFICATIONS,
  DATASET_SOURCE_TYPES,
  DatasetSourceSelectorPurposeAuthorizationUi,
  datasetSourceConnectionsUrl,
  type DatasetSourceConnectionSummary,
} from "../components/dataset-factory/dataset_source_selector_purpose_authorization_ui";

const API = "http://localhost:8000";
const ORG = "11111111-1111-1111-1111-111111111111";
const PROJ = "22222222-2222-2222-2222-222222222222";
const ARABIC = /[؀-ۿ]/;

const existing: DatasetSourceConnectionSummary = {
  id: "33333333-3333-3333-3333-333333333333",
  organization_id: ORG,
  project_id: PROJ,
  source_type: "database",
  display_name: "Support tickets export",
  has_credential: true,
  has_connection_config: false,
  allowed_purposes: ["training"],
  security_classification: "confidential",
  connection_status: "active",
  last_validated_at: null,
  created_by: "user-1",
  created_at: "2026-09-01T00:00:00+00:00",
  updated_at: "2026-09-01T00:00:00+00:00",
  revoked_at: null,
};

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

async function mount(locale: "en" | "ar"): Promise<void> {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string) => {
      if (url === datasetSourceConnectionsUrl(API, ORG, PROJ))
        return { ok: true, status: 200, json: async () => [existing] };
      throw new Error(`unexpected fetch ${url}`);
    }),
  );
  render(
    createElement(DatasetSourceSelectorPurposeAuthorizationUi, {
      apiBaseUrl: API,
      organizationId: ORG,
      projectId: PROJ,
      locale,
    }),
  );
  await waitFor(() =>
    expect(screen.getByTestId(`dataset-source-option-${existing.id}`)).toBeTruthy(),
  );
}

const optionTexts = (testId: string): Array<[string, string]> =>
  Array.from(screen.getByTestId(testId).querySelectorAll("option"))
    .filter((o) => o.value !== "")
    .map((o) => [o.value, o.textContent ?? ""]);

test("F-A under ar the source-type, classification and purpose labels are Arabic; values stay the API codes", async () => {
  await mount("ar");
  const types = optionTexts("dataset-source-type-select");
  // FTF-H012-P5: grouped (sources the Factory reads from, then direct upload); the same set.
  expect(types.map(([v]) => v).sort()).toEqual([...DATASET_SOURCE_TYPES].sort());
  for (const [v, text] of types) {
    // s3 and minio are product names, kept as written.
    if (v === "s3" || v === "minio") expect(text, v).toBe(v === "s3" ? "S3" : "MinIO");
    else expect(ARABIC.test(text), `${v}: ${text}`).toBe(true);
  }
  const classes = optionTexts("dataset-source-security-classification-select");
  expect(classes.map(([v]) => v)).toEqual([...DATASET_SOURCE_SECURITY_CLASSIFICATIONS]);
  for (const [v, text] of classes) expect(ARABIC.test(text), `${v}: ${text}`).toBe(true);
  // The purpose terms are the mapping wizard's.
  const want: Record<string, string> = {
    training: "التدريب",
    validation: "التحقق",
    held_out_evaluation: "التقييم المحجوز",
    candidate_development: "تطوير المرشحين",
    baseline_only: "خط الأساس فقط",
  };
  for (const p of DATASET_SOURCE_PURPOSES)
    expect(screen.getByTestId(`dataset-source-purpose-${p}`).parentElement?.textContent).toBe(
      want[p],
    );
  // The connection list entry and the authorization purpose select.
  const option = screen.getByTestId(`dataset-source-option-${existing.id}`).textContent ?? "";
  expect(option).toContain("قاعدة بيانات");
  expect(option).toContain("سري");
  expect(option).not.toMatch(/database|confidential/);
  fireEvent.click(screen.getByTestId(`dataset-source-option-${existing.id}`));
  await waitFor(() =>
    expect(screen.getByTestId("dataset-source-purpose-to-check-select")).toBeTruthy(),
  );
  expect(optionTexts("dataset-source-purpose-to-check-select")).toEqual(
    DATASET_SOURCE_PURPOSES.map((p) => [p, want[p]]),
  );
  // The preview shows the same labels.
  fireEvent.change(screen.getByTestId("dataset-source-display-name-input"), {
    target: { value: "x" },
  });
  fireEvent.click(screen.getByTestId("dataset-source-purpose-training"));
  fireEvent.click(screen.getByTestId("dataset-source-purpose-validation"));
  fireEvent.change(screen.getByTestId("dataset-source-security-classification-select"), {
    target: { value: "restricted" },
  });
  fireEvent.click(screen.getByTestId("dataset-source-review-button"));
  await waitFor(() => expect(screen.getByTestId("dataset-source-preview")).toBeTruthy());
  expect(screen.getByTestId("dataset-source-preview-source-type").textContent).toBe("رفع ملف");
  expect(screen.getByTestId("dataset-source-preview-purposes").textContent).toBe("التدريب، التحقق");
  expect(screen.getByTestId("dataset-source-preview-security-classification").textContent).toBe(
    "مقيد",
  );
});

test("F-A under en every label is still the raw API code", async () => {
  await mount("en");
  for (const [v, text] of optionTexts("dataset-source-type-select")) expect(text).toBe(v);
  for (const [v, text] of optionTexts("dataset-source-security-classification-select"))
    expect(text).toBe(v);
  for (const p of DATASET_SOURCE_PURPOSES)
    expect(screen.getByTestId(`dataset-source-purpose-${p}`).parentElement?.textContent).toBe(p);
  expect(screen.getByTestId(`dataset-source-option-${existing.id}`).textContent).toContain(
    "(database, confidential, ",
  );
  // The preview, exactly as before: raw codes, purposes joined with ", ".
  fireEvent.change(screen.getByTestId("dataset-source-display-name-input"), {
    target: { value: "x" },
  });
  fireEvent.click(screen.getByTestId("dataset-source-purpose-training"));
  fireEvent.click(screen.getByTestId("dataset-source-purpose-validation"));
  fireEvent.change(screen.getByTestId("dataset-source-security-classification-select"), {
    target: { value: "restricted" },
  });
  fireEvent.click(screen.getByTestId("dataset-source-review-button"));
  await waitFor(() => expect(screen.getByTestId("dataset-source-preview")).toBeTruthy());
  expect(screen.getByTestId("dataset-source-preview-source-type").textContent).toBe("upload");
  expect(screen.getByTestId("dataset-source-preview-purposes").textContent).toBe(
    "training, validation",
  );
  expect(screen.getByTestId("dataset-source-preview-security-classification").textContent).toBe(
    "restricted",
  );
});
