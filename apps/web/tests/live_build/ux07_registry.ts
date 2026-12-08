// FTF-UX07 PR B: every journey's request-making actions on its first screen, for the real-build
// sweep. Fail-closed: the sweep asserts the registry's slugs are exactly JOURNEYS' slugs and that
// every journey registers at least one action -- a new journey without an entry turns it RED.
// There is no exempt list.
import type { Page } from "@playwright/test";

import { ORG_UX, PROJECT_UX } from "../support/ux07_stub";

export interface SweepAction {
  /** A label for the report. */
  name: string;
  /** CSS selector of the trigger (the first match is pressed). */
  trigger: string;
  /** Preparation before pressing (fill a required field, pick a file). */
  setup?: (page: Page) => Promise<void>;
}

const ID = (n: number) => `70000000-0000-4000-8000-0000000002${String(n).padStart(2, "0")}`;

/** Query parameters for a journey: the stub's organization and project, a fresh id otherwise. */
export function sweepParams(names: readonly string[]): string {
  return names
    .map((name, i) =>
      name === "organizationId"
        ? `organizationId=${ORG_UX}`
        : name === "projectId"
          ? `projectId=${PROJECT_UX}`
          : name === "modelName"
            ? "modelName=gpt-sweep"
            : name === "securityProfile"
              ? "securityProfile=standard"
              : `${name}=${ID(i)}`,
    )
    .join("&");
}

const token = (page: Page) => page.getByTestId("github-credential-input").fill("ghs_sweep");

export const UX07_REGISTRY: Record<string, readonly SweepAction[]> = {
  "artifact-mapping": [
    { name: "Load mapping", trigger: '[data-testid="load-mapping-button"]' },
    { name: "Load artifacts", trigger: '[data-testid="load-artifacts-button"]' },
    { name: "Load change history", trigger: '[data-testid="load-changes-button"]' },
  ],
  "model-catalog": [{ name: "Load projects", trigger: '[data-testid="load-projects-button"]' }],
  "capability-compatibility": [
    { name: "Check compatibility", trigger: '[data-testid="capability-compatibility-ui"] button' },
  ],
  "dataset-upload": [
    {
      name: "Start upload",
      trigger: '[data-testid="upload-start-button"]',
      setup: (page) =>
        page.getByTestId("upload-file-input").setInputFiles({
          name: "sweep.jsonl",
          mimeType: "application/jsonl",
          buffer: Buffer.from('{"a":1}\n'),
        }),
    },
  ],
  requirements: [
    { name: "Retry requirements", trigger: '[data-testid="requirements-retry-button"]' },
  ],
  "project-setup": [
    {
      name: "Create project",
      trigger: '[data-testid="project-submit-button"]',
      setup: (page) => page.locator("main input").first().fill("Sweep project"),
    },
  ],
  "cost-profile": [
    { name: "Cheapest rate retry", trigger: '[data-testid="cheapest-rate-retry-button"]' },
  ],
  "github-repositories": [
    {
      name: "Load repositories",
      trigger: '[data-testid="github-load-repositories-button"]',
      setup: token,
    },
  ],
  "candidate-selection": [{ name: "Load", trigger: '[data-testid="candidate-load-button"]' }],
  "manifest-review": [{ name: "Retry", trigger: '[data-testid="manifest-retry-button"]' }],
  "mandate-editor": [{ name: "Retry", trigger: '[data-testid="mandate-load-retry"]' }],
  "dataset-issues": [{ name: "Load quality report", trigger: "main section > button" }],
  "dataset-report": [{ name: "Reload all", trigger: '[data-testid="reload-all"]' }],
  "dataset-review": [
    { name: "Reload queue", trigger: '[data-testid^="queue-"][data-testid$="-reload"]' },
  ],
  "dataset-mapping": [
    { name: "Reload versions", trigger: '[data-testid="mapping-versions-reload"]' },
    {
      name: "Read file",
      trigger: '[data-testid="probe-button"]',
      setup: (page) => page.locator('main input[type="radio"]').first().check(),
    },
  ],
  "dataset-source": [
    { name: "Retry list", trigger: '[data-testid="dataset-source-list-retry-button"]' },
  ],
  "evaluation-cases": [{ name: "Load cases", trigger: '[data-testid="load-cases-button"]' }],
  "suite-validation": [{ name: "Load suite", trigger: '[data-testid="suite-lock-load-button"]' }],
  "model-version": [
    { name: "Load lineage again", trigger: '[data-testid="lineage-section"] button' },
  ],
  "github-branch": [
    {
      name: "Load repositories",
      trigger: '[data-testid="github-load-repositories-button"]',
      setup: token,
    },
  ],
};
