// FTF-LOOP-2-T-W and FTF-LOOP-2-T-W2 (UX_STANDARD.md §4 / FINE_TUNING_FACTORY_RELEASE_1.md §72.5):
// the real-Chromium evidence, done once for the shared component, for the busy / unavailable /
// server-failure state every screen now renders for a 5xx it does not map itself -- the shared
// `AlertMessage` fed by `serverError(...)` (its message, and its own next step as the recovery line)
// followed by the screen's Try again button. en/ar x light/dark x 1280/768/390/320: no horizontal
// overflow, the alert and its next step visible, axe wcag2a..22aa zero violations; keyboard-only Tab
// reaches the button with a visible focus outline; 200 % zoom without overflow; the alert is
// announced (role=alert, described by its next step) and never shows the raw `database_busy` code.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { chromium, type Browser, type Page } from "@playwright/test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterAll, beforeAll, describe, expect, test } from "vitest";

import { AlertMessage } from "../components/ui/AlertMessage";
import { Button } from "../components/ui/Button";
import { serverError } from "../components/ui/errors";
import { browserLaunchOptions } from "./support/browser_launch";

const TOKENS_CSS = readFileSync(resolve(__dirname, "../styles/tokens.css"), "utf8");
const AXE_SOURCE = readFileSync(resolve(__dirname, "../node_modules/axe-core/axe.min.js"), "utf8");

const LOCALES = ["en", "ar"] as const;
const SCHEMES = ["light", "dark"] as const;
const VIEWPORTS = [
  { width: 1280, height: 900 },
  { width: 768, height: 1024 },
  { width: 390, height: 844 },
  { width: 320, height: 640 },
] as const;
const CASES = [
  { name: "busy", status: 503, detail: "database_busy" },
  { name: "server", status: 500, detail: "unexpected_code_xyz" },
  // FTF-LOOP-2-T-W2: the shared text for a database the API cannot reach (FTF-LOOP-0-F1 A5).
  { name: "unavailable", status: 503, detail: "database_unavailable" },
  // FTF-LOOP0-F2: a connection lost during COMMIT -- check the state before retrying.
  { name: "outcome", status: 503, detail: "database_outcome_unknown" },
] as const;
const TRY_AGAIN = { en: "Try again", ar: "حاول مرة أخرى" } as const;

function html(locale: "en" | "ar", status: number, detail: string): string {
  const body = renderToStaticMarkup(
    createElement(
      "main",
      { style: { padding: "16px" } },
      createElement("h1", null, locale === "ar" ? "الاستيرادات" : "Imports"),
      createElement(AlertMessage, { error: serverError(status, detail, locale), locale }),
      createElement(Button, { variant: "primary" }, TRY_AGAIN[locale]),
    ),
  );
  return `<!doctype html>
<html lang="${locale}" dir="${locale === "ar" ? "rtl" : "ltr"}">
<head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>FTF-LOOP-2-T-W evidence page</title><style>${TOKENS_CSS}</style></head>
<body>${body}</body></html>`;
}

describe("[LOOP2TW-BROWSER] real-Chromium §72.5 evidence for the shared busy state", () => {
  let browser: Browser;

  beforeAll(async () => {
    browser = await chromium.launch(browserLaunchOptions());
  }, 60_000);

  afterAll(async () => {
    await browser.close();
  });

  async function open(
    locale: "en" | "ar",
    scheme: "light" | "dark",
    vp: { width: number; height: number },
    status: number,
    detail: string,
  ): Promise<Page> {
    const page = await browser.newPage({ viewport: vp, colorScheme: scheme });
    await page.setContent(html(locale, status, detail), { waitUntil: "load" });
    return page;
  }

  const overflow = (page: Page) =>
    page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );

  for (const c of CASES) {
    for (const locale of LOCALES) {
      for (const scheme of SCHEMES) {
        for (const vp of VIEWPORTS) {
          const name = `${c.name}/${locale}/${scheme}/${vp.width}`;
          test(`[${name}] no overflow; the alert and its next step are visible; axe zero violations`, async () => {
            const page = await open(locale, scheme, vp, c.status, c.detail);
            try {
              expect(await overflow(page)).toBeLessThanOrEqual(0);
              const alert = page.locator('[role="alert"]');
              await expect.poll(() => alert.count()).toBe(1);
              expect(await alert.isVisible()).toBe(true);
              const describedBy = await alert.getAttribute("aria-describedby");
              expect(describedBy).toBeTruthy();
              const next = page.locator(`[id="${describedBy}"]`);
              expect(await next.isVisible()).toBe(true);
              const text = await page.locator("main").innerText();
              expect(text).not.toContain("database_busy");
              expect(text).not.toContain("unexpected_code_xyz");
              expect(text).not.toContain("database_unavailable");
              expect(text).not.toContain("database_outcome_unknown");
              if (c.name === "busy") {
                expect(await alert.innerText()).toBe(
                  locale === "ar"
                    ? "الخدمة مشغولة الآن ولم تتمكن من إكمال هذا."
                    : "The service is busy right now and could not finish this.",
                );
                expect(await next.innerText()).toContain(
                  locale === "ar"
                    ? "انتظر بضع ثوانٍ ثم حاول مرة أخرى."
                    : "Wait a few seconds, then try again.",
                );
              } else if (c.name === "outcome") {
                expect(await alert.innerText()).toBe(
                  locale === "ar"
                    ? "فقدت الخدمة اتصالها بقاعدة البيانات أثناء الحفظ، لذا لا يمكنها التأكد من حفظ تغييرك."
                    : "The service lost its database connection while saving, so it cannot tell whether your change was saved.",
                );
                expect(await next.innerText()).toContain(
                  locale === "ar"
                    ? "تحقّق من الحالة الحالية قبل أن تحاول مرة أخرى."
                    : "Check the current state before you try again.",
                );
              } else if (c.name === "unavailable") {
                expect(await alert.innerText()).toBe(
                  locale === "ar"
                    ? "لا تستطيع الخدمة الوصول إلى قاعدة بياناتها الآن."
                    : "The service cannot reach its database right now.",
                );
                expect(await next.innerText()).toContain(
                  locale === "ar"
                    ? "انتظر دقيقة ثم حاول مرة أخرى."
                    : "Wait a minute, then try again.",
                );
              } else {
                expect(await alert.innerText()).toBe(
                  locale === "ar"
                    ? "واجهت الخدمة مشكلة (500)."
                    : "The service had a problem (500).",
                );
              }
              await page.addScriptTag({ content: AXE_SOURCE });
              const violations = await page.evaluate(async () => {
                // @ts-expect-error axe is injected into the page above
                const result = await window.axe.run(document, {
                  runOnly: {
                    type: "tag",
                    values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"],
                  },
                });
                return result.violations.map((v: { id: string }) => v.id);
              });
              expect(violations).toEqual([]);
            } finally {
              await page.close();
            }
          });
        }
        test(`[${c.name}/${locale}/${scheme}] keyboard-only: Tab reaches Try again with a visible focus outline`, async () => {
          const page = await open(locale, scheme, VIEWPORTS[2], c.status, c.detail);
          try {
            await page.keyboard.press("Tab");
            const focused = await page.evaluate(() => {
              const el = document.activeElement as HTMLElement | null;
              if (!el) return null;
              const style = getComputedStyle(el);
              return {
                tag: el.tagName,
                text: el.textContent,
                outline: style.outlineStyle !== "none" && parseFloat(style.outlineWidth) > 0,
                focusVisible: el.matches(":focus-visible"),
              };
            });
            expect(focused?.tag).toBe("BUTTON");
            expect(focused?.text).toContain(TRY_AGAIN[locale]);
            expect(focused?.focusVisible).toBe(true);
            expect(focused?.outline).toBe(true);
          } finally {
            await page.close();
          }
        });
        test(`[${c.name}/${locale}/${scheme}] 200 % zoom: no horizontal overflow, the alert fully visible`, async () => {
          const page = await open(locale, scheme, { width: 640, height: 900 }, c.status, c.detail);
          try {
            await page.evaluate(() => {
              document.documentElement.style.zoom = "2";
            });
            expect(await overflow(page)).toBeLessThanOrEqual(0);
            const box = await page.locator('[role="alert"]').boundingBox();
            expect(box).not.toBeNull();
            expect(box!.x).toBeGreaterThanOrEqual(0);
          } finally {
            await page.close();
          }
        });
      }
    }
  }
});
