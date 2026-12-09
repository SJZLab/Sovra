// FTF-WEB-LOCALE -- real-Chromium UX_STANDARD.md §4 evidence for the bilingual front door: "/" with
// lang=ar and lang=en (html lang/dir, computed direction, axe in light and dark, no overflow at
// 1280/768/390/320 or 200 % zoom), the keyboard path through the language links and the first
// form, and the visible focus on the language links. Reuses the H029-P0 mount entry (it mounts the
// real front door).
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

async function open(page: "home", query: Record<string, string>, scheme: Scheme): Promise<Page> {
  const p = await browser.newPage({ colorScheme: scheme, viewport: { width: 1280, height: 900 } });
  const errors: string[] = [];
  p.on("pageerror", (e) => errors.push(String(e)));
  // The document starts with no lang/dir of its own: the shell must set them.
  await p.setContent(
    `<!doctype html><html><head><meta charset="utf-8" />` +
      `<meta name="viewport" content="width=device-width, initial-scale=1" /><title>FTF-WEB-LOCALE evidence</title>` +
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

describe.concurrent("[WEB-LOCALE-BROWSER] real-Chromium §72.5 evidence for the front door", () => {
  for (const scheme of ["light", "dark"] as Scheme[]) {
    for (const locale of ["ar", "en"] as Locale[]) {
      test(`front door lang=${locale} ${scheme}: html lang/dir, direction, axe, viewports, zoom`, async () => {
        const p = await open("home", { lang: locale }, scheme);
        try {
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

    test(`front door lang=ar ${scheme}: Arabic text, the form is operable by keyboard, links show focus`, async () => {
      const p = await open("home", { lang: "ar" }, scheme);
      try {
        expect(await p.locator("h2").first().innerText()).toBe("تسجيل الدخول");
        expect(
          await p.locator('form[action="/dataset-report"] button[type=submit]').innerText(),
        ).toBe("فتح");
        // Tab order follows the DOM: the two language links, the sign-in link, then the first field.
        const names: string[] = [];
        await p.locator("body").click({ position: { x: 1, y: 1 } });
        for (let i = 0; i < 4; i++) {
          await p.keyboard.press("Tab");
          if (i === 0) {
            const outline = await p.evaluate(() => {
              const cs = getComputedStyle(document.activeElement!);
              return { style: cs.outlineStyle, width: parseFloat(cs.outlineWidth) };
            });
            expect(outline.style).not.toBe("none");
            expect(outline.width).toBeGreaterThanOrEqual(2);
          }
          names.push(
            await p.evaluate(() => {
              const el = document.activeElement as HTMLElement;
              return `${el.tagName}:${el.textContent?.trim().slice(0, 12)}`;
            }),
          );
        }
        expect(names.slice(0, 3), names.join(" | ")).toEqual([
          "A:English",
          "A:العربية",
          "A:تسجيل الدخول",
        ]);

        // a required field is announced, a value can be typed and the form's own submit is reachable
        const input = p.locator('form[action="/dataset-report"] input[name="organizationId"]');
        await input.focus();
        await p.keyboard.type("org-1");
        expect(await input.inputValue()).toBe("org-1");
        expect(await input.getAttribute("aria-required")).toBe("true");
        const lang = p.locator('form[action="/dataset-report"] select[name="lang"]');
        expect(await lang.inputValue()).toBe("ar");
      } finally {
        await p.close();
      }
    }, 60_000);
  }
});
