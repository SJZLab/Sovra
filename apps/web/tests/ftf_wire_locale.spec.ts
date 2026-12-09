// @vitest-environment jsdom
//
// FTF-WEB-LOCALE: Arabic is reachable from "/" and stays reachable all the way to each journey's
// component. The front door itself is bilingual (title, headings, labels, button, sign-in), its
// language travels in the URL as `lang`, and every wired journey page receives it.
// Faults this reddens: the door ignoring `lang` (hardcoded English), the door dropping the chosen
// language from what a form submits, a field label or heading not translated, the Open button
// left English, <html lang dir> not following the door, "Start again" losing the language, and a
// journey page that does not hand the language to its component.
import { createElement } from "react";

import { cleanup, fireEvent, render, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { PHRASES } from "../components/ui/phrases";
import { JOURNEYS, LANG_PARAM, PARAM_LABELS_AR, journeyLocales } from "../lib/journeys";
import Home from "../pages/index";

type Query = Record<string, string | string[] | undefined>;
const router = vi.hoisted(() => ({ isReady: true, query: {} as Query }));

vi.mock("next/router", () => ({ useRouter: () => router }));
vi.mock("next/head", () => ({
  default: ({ children }: { children?: unknown }) =>
    createElement("div", { "data-testid": "head" }, children as never),
}));

const HOST = "http://api-a.test.invalid:8123";
const ARABIC = /[؀-ۿ]/;
const VALUE = "aaaaaaaa-0000-4000-8000-000000000001";

beforeEach(() => {
  router.isReady = true;
  router.query = {};
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", HOST);
  // Components fetch on mount; a request that never answers leaves their static, localized text.
  vi.stubGlobal("fetch", () => new Promise(() => undefined));
});
afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  document.documentElement.lang = "";
  document.documentElement.dir = "";
});

async function openPage(slug: string) {
  const mod = await import(`../pages/${slug}.tsx`);
  return render(createElement(mod.default));
}

test("[LOCALE-DOOR-EN] with no lang the door is English, left-to-right, and offers both languages", () => {
  const { container } = render(createElement(Home));
  expect(document.documentElement.lang).toBe("en");
  expect(document.documentElement.dir).toBe("ltr");
  const main = container.querySelector("main")!;
  expect(main.getAttribute("lang")).toBe("en");
  expect(main.getAttribute("dir")).toBe("ltr");
  const links = Array.from(container.querySelectorAll("nav a")).map((a) => [
    a.getAttribute("href"),
    a.getAttribute("lang"),
    a.textContent,
  ]);
  expect(links).toEqual([
    [`/?${LANG_PARAM}=en`, "en", "English"],
    [`/?${LANG_PARAM}=ar`, "ar", "العربية"],
  ]);
  expect(within(main).getByRole("heading", { name: "Sign in" })).toBeTruthy();
  for (const form of Array.from(container.querySelectorAll("form"))) {
    expect(form.querySelector("button[type=submit]")!.textContent).toBe("Open");
    expect((form.querySelector(`select[name=${LANG_PARAM}]`) as HTMLSelectElement).value).toBe(
      "en",
    );
  }
});

test("[LOCALE-DOOR-AR] lang=ar: <html> and <main> are Arabic and right-to-left, and every visible string is translated", () => {
  router.query = { [LANG_PARAM]: "ar" };
  const { container } = render(createElement(Home));
  expect(document.documentElement.lang).toBe("ar");
  expect(document.documentElement.dir).toBe("rtl");
  const main = container.querySelector("main")!;
  expect(main.getAttribute("lang")).toBe("ar");
  expect(main.getAttribute("dir")).toBe("rtl");
  expect(within(main).getByRole("heading", { name: PHRASES.shellSignIn.ar })).toBeTruthy();
  expect(container.querySelector("nav")!.getAttribute("aria-label")).toBe(PHRASES.shellLanguage.ar);
  for (const j of JOURNEYS) {
    const form = container.querySelector(`form[action="/${j.slug}"]`) as HTMLFormElement;
    expect(form.getAttribute("lang"), j.slug).toBe("ar");
    expect(form.getAttribute("dir"), j.slug).toBe("rtl");
    const heading = form.closest("section")!.querySelector("h2")!;
    expect(heading.textContent, j.slug).toBe(j.titleAr);
    expect(heading.getAttribute("lang"), j.slug).toBe("ar");
    for (const p of j.params) {
      const arLabel = PARAM_LABELS_AR[p.name];
      expect(arLabel, `${p.name} has an Arabic label`).toBeTruthy();
      const input = within(form).getByLabelText(
        `${arLabel} ${PHRASES.fieldRequired.ar}`,
      ) as HTMLInputElement;
      expect(input.name).toBe(p.name);
      expect(input.required).toBe(true);
    }
    expect(form.querySelector("button[type=submit]")!.textContent, j.slug).toBe(
      PHRASES.shellOpen.ar,
    );
    expect(
      (form.querySelector(`select[name=${LANG_PARAM}]`) as HTMLSelectElement).value,
      j.slug,
    ).toBe("ar");
  }
});

test("[LOCALE-DOOR-AR] the Arabic door never shows an English field label, heading or button", () => {
  router.query = { [LANG_PARAM]: "ar" };
  const { container } = render(createElement(Home));
  const english = new Set(JOURNEYS.flatMap((j) => j.params.map((p) => p.label)));
  for (const label of Array.from(container.querySelectorAll("label"))) {
    const text = label.textContent ?? "";
    for (const en of english) expect(text, text).not.toContain(en);
  }
  for (const j of JOURNEYS) {
    const h2 = container
      .querySelector(`form[action="/${j.slug}"]`)!
      .closest("section")!
      .querySelector("h2")!;
    expect(h2.textContent).not.toBe(j.title);
  }
  expect(container.textContent).not.toContain("Open");
});

test("[LOCALE-DOOR-AR] an unset API base URL is announced in Arabic with the variable kept as data", () => {
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", "");
  router.query = { [LANG_PARAM]: "ar" };
  const { container } = render(createElement(Home));
  const alert = container.querySelector('[role="alert"]')!;
  expect(alert.textContent).toBe(
    PHRASES.shellDoorApiUnset.ar.replace("{name}", "NEXT_PUBLIC_API_BASE_URL"),
  );
  expect(alert.querySelector("bdi")!.textContent).toBe("NEXT_PUBLIC_API_BASE_URL");
});

test("[LOCALE-DOOR] other values of lang keep the door English (only ar selects Arabic), and the language is still stated on <html>", () => {
  for (const lang of ["fr", "AR", "", "ar-SA"]) {
    router.query = { [LANG_PARAM]: lang };
    const { container } = render(createElement(Home));
    expect(container.querySelector("main")!.getAttribute("lang"), lang).toBe("en");
    expect(document.documentElement.lang, lang).toBe("en");
    cleanup();
  }
});

test("[LOCALE-DOOR] before the router is ready the door is English", () => {
  router.isReady = false;
  router.query = { [LANG_PARAM]: "ar" };
  const { container } = render(createElement(Home));
  expect(container.querySelector("main")!.getAttribute("lang")).toBe("en");
});

// The round trip: the Arabic door, filled and submitted the way a browser does, then the real
// journey page with exactly that query.
for (const j of JOURNEYS) {
  test(`[LOCALE-ROUNDTRIP] ${j.slug}: "/?lang=ar" submits lang=ar and the page renders Arabic, right-to-left`, async () => {
    router.query = { [LANG_PARAM]: "ar" };
    const door = render(createElement(Home));
    const form = door.container.querySelector(`form[action="/${j.slug}"]`) as HTMLFormElement;
    for (const p of j.params) {
      const input = within(form).getByLabelText(
        `${PARAM_LABELS_AR[p.name]} ${PHRASES.fieldRequired.ar}`,
      ) as HTMLInputElement;
      fireEvent.change(input, { target: { value: `${VALUE}-${p.name}` } });
    }
    const query: Query = {};
    new FormData(form).forEach((value, key) => {
      query[key] = String(value);
    });
    expect(query[LANG_PARAM], `${j.slug}: the form carries the door's language`).toBe("ar");
    expect(Object.keys(query).sort()).toEqual([...j.params.map((p) => p.name), LANG_PARAM].sort());
    cleanup();

    router.query = query;
    const { container } = await openPage(j.slug);
    const main = container.querySelector("main")!;
    const bilingual = journeyLocales(j).includes("ar");
    expect(main.getAttribute("lang"), j.slug).toBe(bilingual ? "ar" : "en");
    expect(main.getAttribute("dir"), j.slug).toBe(bilingual ? "rtl" : "ltr");
    expect(document.documentElement.lang, j.slug).toBe(bilingual ? "ar" : "en");
    expect(document.documentElement.dir, j.slug).toBe(bilingual ? "rtl" : "ltr");
    if (bilingual) {
      expect(container.querySelector('[data-testid="head"]')!.textContent, j.slug).toContain(
        j.titleAr,
      );
      // The component's own text, not only the shell's: nothing is missing, so the shell renders
      // no alert, and the component is the only thing in <main>.
      expect(container.querySelector('[role="alert"] a'), j.slug).toBeNull();
      // The page handed the language to its component: the component's own root says ar / rtl
      // (inside <main>, so not the shell's attributes).
      expect(
        main.querySelectorAll('[lang="ar"][dir="rtl"]').length,
        `${j.slug}: the component root is Arabic`,
      ).toBeGreaterThan(0);
      expect(
        ARABIC.test(main.textContent ?? ""),
        `${j.slug}: an Arabic string from the component`,
      ).toBe(true);
    }
  });
}

test('[LOCALE-ROUNDTRIP] "Start again" returns to the door in the same language', async () => {
  for (const lang of ["ar", "en"]) {
    router.query = { organizationId: VALUE, [LANG_PARAM]: lang };
    const { container } = await openPage("dataset-issues");
    const link = container.querySelector('[role="alert"] a') as HTMLAnchorElement;
    expect(link.getAttribute("href"), lang).toBe(`/?${LANG_PARAM}=${lang}`);
    cleanup();
  }
});

test("[LOCALE-DOOR-AR] the English halves of bilingual strings are marked lang=en inside the Arabic form (WCAG 3.1.2)", () => {
  router.query = { [LANG_PARAM]: "ar" };
  const { container } = render(createElement(Home));
  const label = container.querySelector(`select[name=${LANG_PARAM}]`)!.closest("label")!;
  const en = label.querySelector('span[lang="en"][dir="ltr"]')!;
  expect(en.textContent).toBe(PHRASES.shellLanguage.en);
});

test('[LOCALE-ROUNDTRIP] "Start again" keeps the language that was asked for', async () => {
  router.query = { organizationId: VALUE, [LANG_PARAM]: "ar" };
  const { container } = await openPage("dataset-issues");
  expect(container.querySelector('[role="alert"] a')!.getAttribute("href")).toBe(
    `/?${LANG_PARAM}=ar`,
  );
});
