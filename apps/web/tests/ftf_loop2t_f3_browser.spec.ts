// FTF-LOOP-2-T-F3 (UX_STANDARD.md §4 / FINE_TUNING_FACTORY_RELEASE_1.md §72.5): real-Chromium evidence
// for the front door's sign-in section after a sign-in met a busy database -- the design-system
// error Banner with the shared busy text (`serverFailureText(503, "database_busy")`) above the real
// OidcLoginButton, exactly as pages/index.tsx composes them. en/ar x light/dark x 1280/768/390/320:
// no horizontal overflow, the banner and the sign-in link visible with the banner first, axe
// wcag2a..22aa zero violations; keyboard-only Tab reaches the sign-in link with a visible focus
// outline; 200 % zoom without overflow; the banner is announced (role=alert) and never shows the raw
// `database_busy` code.
import { readFileSync } from "node:fs";
import { resolve } from "node:path";

import { chromium, type Browser, type Page } from "@playwright/test";
import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterAll, beforeAll, describe, expect, test } from "vitest";

import { OidcLoginButton } from "../components/identity-and-tenancy/oidc_login";
import { Banner } from "../components/ui/Banner";
import { DATABASE_BUSY, serverFailureText } from "../components/ui/errors";
import { phrase } from "../components/ui/phrases";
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
const BUSY = {
  en: "The service is busy right now and could not finish this. Wait a few seconds, then try again.",
  ar: "الخدمة مشغولة الآن ولم تتمكن من إكمال هذا. انتظر بضع ثوانٍ ثم حاول مرة أخرى.",
} as const;

function html(locale: "en" | "ar"): string {
  const body = renderToStaticMarkup(
    createElement(
      "main",
      { style: { padding: "16px" }, lang: locale, dir: locale === "ar" ? "rtl" : "ltr" },
      createElement("h1", null, "Sovra Factory"),
      createElement(
        "section",
        null,
        createElement("h2", null, phrase("shellSignIn", locale)),
        createElement(Banner, {
          kind: "error",
          locale,
          children: serverFailureText(503, DATABASE_BUSY, locale),
        }),
        createElement(OidcLoginButton, { apiBaseUrl: "https://api.example.test", locale }),
      ),
    ),
  );
  return `<!doctype html>
<html lang="${locale}" dir="${locale === "ar" ? "rtl" : "ltr"}">
<head><meta charset="utf-8" /><meta name="viewport" content="width=device-width, initial-scale=1" />
<title>FTF-LOOP-2-T-F3 evidence page</title><style>${TOKENS_CSS}</style></head>
<body>${body}</body></html>`;
}

describe("[LOOP2TF3-BROWSER] real-Chromium §72.5 evidence for the busy sign-in notice", () => {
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
  ): Promise<Page> {
    const page = await browser.newPage({ viewport: vp, colorScheme: scheme });
    await page.setContent(html(locale), { waitUntil: "load" });
    return page;
  }

  const overflow = (page: Page) =>
    page.evaluate(
      () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
    );

  for (const locale of LOCALES) {
    for (const scheme of SCHEMES) {
      for (const vp of VIEWPORTS) {
        const name = `${locale}/${scheme}/${vp.width}`;
        test(`[${name}] no overflow; the banner then the sign-in link visible; axe zero violations`, async () => {
          const page = await open(locale, scheme, vp);
          try {
            expect(await overflow(page)).toBeLessThanOrEqual(0);
            const alert = page.locator('[role="alert"]');
            await expect.poll(() => alert.count()).toBe(1);
            expect(await alert.isVisible()).toBe(true);
            expect(await alert.getAttribute("lang")).toBe(locale);
            expect(await alert.innerText()).toContain(BUSY[locale]);
            const link = page.locator('[data-testid="oidc-login-link"]');
            expect(await link.isVisible()).toBe(true);
            const a = (await alert.boundingBox())!;
            const l = (await link.boundingBox())!;
            expect(a.y + a.height).toBeLessThanOrEqual(l.y);
            expect(await page.locator("main").innerText()).not.toContain("database_busy");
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
      test(`[${locale}/${scheme}] keyboard-only: Tab reaches the sign-in link with a visible focus outline`, async () => {
        const page = await open(locale, scheme, VIEWPORTS[2]);
        try {
          await page.keyboard.press("Tab");
          const focused = await page.evaluate(() => {
            const el = document.activeElement as HTMLElement | null;
            if (!el) return null;
            const style = getComputedStyle(el);
            return {
              testid: el.getAttribute("data-testid"),
              outline: style.outlineStyle !== "none" && parseFloat(style.outlineWidth) > 0,
              focusVisible: el.matches(":focus-visible"),
            };
          });
          expect(focused?.testid).toBe("oidc-login-link");
          expect(focused?.focusVisible).toBe(true);
          expect(focused?.outline).toBe(true);
        } finally {
          await page.close();
        }
      });
      test(`[${locale}/${scheme}] 200 % zoom: no horizontal overflow, the banner fully visible`, async () => {
        const page = await open(locale, scheme, { width: 640, height: 900 });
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
});
