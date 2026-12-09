// @vitest-environment node
//
// CI-SELECT-1 -- every UI real-API job runs when a shared web module changes.
//
// scripts/ci_policy.py `select_jobs` selects an integration job on a pull request when a test file
// its ci.yml block runs names a changed source module in dotted form. A UI real-API harness drives
// the component through Vitest (or a browser) and imports no web module itself, so unless it names
// what it exercises, a change to components/ui, a strings table or a sibling module selects none of
// these jobs and they wait for the nightly run. This guard fails when such a harness has no
// `EXERCISES` constant naming the web components package.
//
// Scope: every `*-ui-real-api-integration` job, and every other job whose harness runs the
// real-API Vitest config (the Argilla review-export job runs the FTF-0520-P2 UI spec that way).
import { existsSync, readFileSync } from "node:fs";
import { resolve } from "node:path";

import { describe, expect, test } from "vitest";

const ROOT = resolve(__dirname, "../../..");
const CI = readFileSync(resolve(ROOT, ".github/workflows/ci.yml"), "utf8");

function jobBlocks(text: string): Map<string, string> {
  const blocks = new Map<string, string>();
  let name: string | null = null;
  let lines: string[] = [];
  for (const line of text.split("\n")) {
    const header = /^ {2}([A-Za-z0-9_-]+):\s*$/.exec(line);
    if (header) {
      if (name) blocks.set(name, lines.join("\n"));
      name = header[1]!;
      lines = [];
    } else if (name) {
      lines.push(line);
    }
  }
  if (name) blocks.set(name, lines.join("\n"));
  return blocks;
}

const HARNESS = /tests\/integration\/[\w./-]+\.py/g;
const EXERCISES = /^EXERCISES = \(([^)]*)\)/m;

function uiRealApiJobs(): { job: string; harnesses: string[] }[] {
  const out: { job: string; harnesses: string[] }[] = [];
  for (const [job, block] of jobBlocks(CI)) {
    const harnesses = [...new Set(block.match(HARNESS) ?? [])].filter((h) =>
      existsSync(resolve(ROOT, h)),
    );
    const realApiUi = harnesses.filter((h) =>
      readFileSync(resolve(ROOT, h), "utf8").includes("vitest.real-api.config.ts"),
    );
    if (job.endsWith("-ui-real-api-integration") || realApiUi.length > 0) {
      out.push({
        job,
        harnesses:
          job.endsWith("-ui-real-api-integration") && !realApiUi.length ? harnesses : realApiUi,
      });
    }
  }
  return out;
}

describe("FTF-H012-P5-F2: the live-build job names the whole web app", () => {
  test("web-live-build-integration runs a spec whose EXERCISES names apps.web", () => {
    const block = jobBlocks(CI).get("web-live-build-integration") ?? "";
    const specs = [
      ...new Set(block.match(/apps\/web\/tests\/[\w./-]+\.livebuild\.ts/g) ?? []),
    ].filter((s) => existsSync(resolve(ROOT, s)));
    expect(specs.length, "the job runs no live-build spec").toBeGreaterThan(0);
    const named = specs.filter((s) =>
      /^export const EXERCISES = \[[^\]]*"apps\.web"[^\]]*\]/m.test(
        readFileSync(resolve(ROOT, s), "utf8"),
      ),
    );
    expect(named, `${specs} have no EXERCISES naming "apps.web"`).not.toEqual([]);
  });
});

describe("CI-SELECT-1: UI real-API harnesses name what they exercise", () => {
  const jobs = uiRealApiJobs();

  test("the guard finds the UI real-API jobs (it cannot pass by finding none)", () => {
    expect(jobs.length).toBeGreaterThanOrEqual(10);
    for (const name of [
      "dataset-ingestion-panel-ui-real-api-integration",
      "dataset-mapping-ui-real-api-integration",
      "argilla-review-export-integration",
    ]) {
      expect(jobs.map((j) => j.job)).toContain(name);
    }
  });

  for (const { job, harnesses } of jobs) {
    test(`${job}: its harness names apps.web.components in EXERCISES`, () => {
      expect(harnesses.length, `${job} runs no harness file`).toBeGreaterThan(0);
      for (const harness of harnesses) {
        const found = EXERCISES.exec(readFileSync(resolve(ROOT, harness), "utf8"));
        expect(found, `${harness} has no module-level EXERCISES = (...)`).not.toBeNull();
        expect(found![1], `${harness}: EXERCISES does not name apps.web.components`).toContain(
          '"apps.web.components"',
        );
      }
    });
  }
});
