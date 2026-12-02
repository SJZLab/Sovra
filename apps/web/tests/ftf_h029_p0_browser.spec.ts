// FTF-H029-P0 -- real-Chromium UX_STANDARD.md §4 evidence for the shared shell's language selection:
// the front door's language select (axe, keyboard, viewports, zoom) and a journey page opened with
// lang=ar / lang=en (html lang/dir, computed direction, axe in light and dark, no overflow at
// 1280/768/390/320 or 200 % zoom), including the shell's own "missing value" message.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { chromium, type Browser, type Page } from "@playwright/test";
import { build } from "vite";
import { afterAll, beforeAll, describe, expect, test } from "vitest";

import { axeProblems, overflowProblems, type Locale, type Scheme } from "./browser/page_checks";
import { browserLaunchOptions } from "./support/browser_launch";

const TOKENS_CSS = readFileSync(resolve(__dirname, "../styles/tokens.css"), "utf8");
const AXE_SOURCE = readFileSync(resolve(__dirname, "../node_modules/axe-core/axe.min.js"), "utf8");
const ENTRY = resolve(__dirname, "browser/h029_p0_entry.tsx");
const SHIMS = resolve(__dirname, "browser/next_shims.tsx");
const IDS = {
  organizationId: "aaaaaaaa-0000-4000-8000-000000000001",
  projectId: "bbbbbbbb-0000-4000-8000-000000000002",
  datasetId: "dddddddd-0000-4000-8000-000000000004",
};

let browser: Browser;
let bundle = "";

beforeAll(async () => {
  const result = await build({
    configFile: false,
    mode: "production",
    oxc: { jsx: { runtime: "automatic", development: false } },
    logLevel: "silent",
    root: resolve(__dirname, "../../.."),
    resolve: { alias: { "next/router": SHIMS, "next/head": SHIMS } },
    define: {
      "process.env.NODE_ENV": JSON.stringify("production"),
      "process.env.NEXT_PUBLIC_API_BASE_URL": JSON.stringify("http://api.test.invalid:8123"),
    },
    build: {
      write: false,
      minify: false,
      lib: { entry: ENTRY, name: "H029Bundle", formats: ["iife"], fileName: "h029" },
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

async function open(
  page: "home" | "dataset-report" | "dataset-review" | "dataset-issues" | "dataset-upload",
  query: Record<string, string>,
  scheme: Scheme,
): Promise<Page> {
  const p = await browser.newPage({ colorScheme: scheme, viewport: { width: 1280, height: 900 } });
  const errors: string[] = [];
  p.on("pageerror", (e) => errors.push(String(e)));
  // The document starts with no lang/dir of its own: the shell must set them.
  await p.setContent(
    `<!doctype html><html><head><meta charset="utf-8" />` +
      `<meta name="viewport" content="width=device-width, initial-scale=1" /><title>FTF-H029-P0 evidence</title>` +
      `<style>${TOKENS_CSS}</style></head><body><div id="root"></div></body></html>`,
    { waitUntil: "load" },
  );
  await p.addScriptTag({ content: AXE_SOURCE });
  await p.addScriptTag({ content: bundle });
  await p.evaluate(
    ({ page, query }) =>
      (window as unknown as { H029: { mount: (a: string, b: unknown) => void } }).H029.mount(
        page,
        query,
      ),
    { page, query },
  );
  await p.waitForSelector("main", { state: "attached", timeout: 10_000 });
  if (errors.length) throw new Error(errors.join(" | "));
  return p;
}

const html = (p: Page) =>
  p.evaluate(() => ({
    lang: document.documentElement.lang,
    dir: document.documentElement.dir,
    direction: getComputedStyle(document.querySelector("main")!).direction,
  }));

describe.concurrent("[H029-P0-BROWSER] real-Chromium §72.5 evidence", () => {
  for (const scheme of ["light", "dark"] as Scheme[]) {
    test(`front door ${scheme}: axe, viewports, zoom; the language select is keyboard-operable`, async () => {
      const p = await open("home", {}, scheme);
      try {
        const problems = [...(await axeProblems(p)), ...(await overflowProblems(p))];
        expect(problems, problems.join("\n")).toEqual([]);
        const select = p.locator('form[action="/dataset-report"] select[name="lang"]');
        expect(await select.inputValue()).toBe("en");
        // reached by Tab from the form's last input, with a visible focus outline, and changed
        // with the keyboard alone
        await p.locator('form[action="/dataset-report"] input[name="datasetId"]').focus();
        await p.keyboard.press("Tab");
        expect(await p.evaluate(() => (document.activeElement as HTMLSelectElement).name)).toBe(
          "lang",
        );
        const outline = await select.evaluate((el) => {
          const cs = getComputedStyle(el);
          return { style: cs.outlineStyle, width: parseFloat(cs.outlineWidth) };
        });
        expect(outline.style).not.toBe("none");
        expect(outline.width).toBeGreaterThanOrEqual(2);
        await p.keyboard.press("ArrowDown");
        expect(await select.inputValue()).toBe("ar");
        const label = await select.evaluate(
          (el) => (el as HTMLSelectElement).labels?.[0]?.textContent,
        );
        expect(label).toContain("Language");
        expect(label).toContain("اللغة");
      } finally {
        await p.close();
      }
    }, 60_000);

    for (const [slug, locale] of [
      ["dataset-report", "ar"],
      ["dataset-report", "en"],
      ["dataset-review", "ar"],
      // FTF-0516-F1: the issues screen is bilingual now; its page-level checks run through the shell.
      ["dataset-issues", "ar"],
    ] as Array<["dataset-report" | "dataset-review" | "dataset-issues", Locale]>) {
      test(`${slug} lang=${locale} ${scheme}: html lang/dir, direction, axe, viewports, zoom`, async () => {
        const p = await open(slug, { ...IDS, lang: locale }, scheme);
        try {
          await p.waitForSelector(
            slug === "dataset-issues" ? "main section[lang]" : `[data-testid="${slug}"]`,
            { timeout: 10_000 },
          );
          expect(await html(p)).toEqual({
            lang: locale,
            dir: locale === "ar" ? "rtl" : "ltr",
            direction: locale === "ar" ? "rtl" : "ltr",
          });
          const problems = [...(await axeProblems(p)), ...(await overflowProblems(p))];
          expect(problems, problems.join("\n")).toEqual([]);
        } finally {
          await p.close();
        }
      }, 60_000);
    }

    test(`an English-only journey asked for lang=ar ${scheme}: stays en/ltr`, async () => {
      // dataset-upload is the remaining English-only journey (dataset-issues: FTF-0516-F1)
      const p = await open(
        "dataset-upload",
        { ...IDS, datasetSourceConnectionId: IDS.datasetId, lang: "ar" },
        scheme,
      );
      try {
        expect(await html(p)).toEqual({ lang: "en", dir: "ltr", direction: "ltr" });
        // The upload form's own axe finding (an unlabelled file input) and its 390/320 px overflow
        // are known FTF-0501 defects, fixed with its localization in FTF-0501-F1. This test is
        // about the shell keeping an English-only journey en/ltr.
      } finally {
        await p.close();
      }
    }, 60_000);

    test(`shell message lang=ar ${scheme}: Arabic, right to left, axe clean`, async () => {
      const { datasetId: _omit, ...partial } = IDS;
      void _omit;
      const p = await open("dataset-report", { ...partial, lang: "ar" }, scheme);
      try {
        const alert = p.getByRole("alert");
        expect(await alert.innerText()).toContain("قيم ناقصة: معرّف مجموعة البيانات.");
        expect(await html(p)).toEqual({ lang: "ar", dir: "rtl", direction: "rtl" });
        const problems = [...(await axeProblems(p)), ...(await overflowProblems(p))];
        expect(problems, problems.join("\n")).toEqual([]);
      } finally {
        await p.close();
      }
    }, 60_000);
  }
});
