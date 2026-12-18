// @vitest-environment jsdom
//
// FTF-LOOP-2-T-F3: a sign-in that met a busy database comes back to the front door ("/") as
// `?login=database_busy` (the API callback's 303, tests/tasks/test_ftf_loop2t.py part F). The door
// shows the shared busy text (FTF-LOOP-2-T-W's `serverFailureText(503, "database_busy")`) in the
// design-system error Banner inside the sign-in section, above the sign-in button, in the door's
// language; it reads `login` through a closed list (any other value shows nothing and is never
// echoed); and it drops the parameter from the address with a shallow replace (Next's own
// history.replaceState) so a refresh or a bookmark does not show a stale error.
// Faults this reddens: the banner not rendered, a hardcoded English text, the raw code shown, an
// open list (any value shown or echoed), the parameter left in the address, other parameters (lang)
// dropped with it, the notice lost once the address is cleaned, and a replace when there is nothing
// to clean.
import { createElement } from "react";

import { act, cleanup, render } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { serverFailureText } from "../components/ui/errors";
import { PHRASES } from "../components/ui/phrases";
import Home from "../pages/index";

type Query = Record<string, string | string[] | undefined>;
const router = vi.hoisted(() => ({
  isReady: true,
  query: {} as Query,
  replace: vi.fn(),
}));

vi.mock("next/router", () => ({ useRouter: () => router }));
vi.mock("next/head", () => ({
  default: ({ children }: { children?: unknown }) =>
    createElement("div", { "data-testid": "head" }, children as never),
}));

const HOST = "http://api-a.test.invalid:8123";
const BUSY = {
  en: `${PHRASES.databaseBusy.en} ${PHRASES.databaseBusyNext.en}`,
  ar: `${PHRASES.databaseBusy.ar} ${PHRASES.databaseBusyNext.ar}`,
} as const;

beforeEach(() => {
  router.isReady = true;
  router.query = {};
  router.replace = vi.fn(() => Promise.resolve(true));
  vi.stubEnv("NEXT_PUBLIC_API_BASE_URL", HOST);
  vi.stubGlobal("fetch", () => new Promise(() => undefined));
});
afterEach(() => {
  cleanup();
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  document.documentElement.lang = "";
  document.documentElement.dir = "";
});

function signInSection(container: HTMLElement): HTMLElement {
  const link = container.querySelector('[data-testid="oidc-login-link"]');
  expect(link).not.toBeNull();
  return link!.closest("section")!;
}

test("[LOOP2TF3-BUSY-EN] login=database_busy shows the shared busy text as an error banner above sign-in", () => {
  router.query = { login: "database_busy" };
  const { container } = render(createElement(Home));
  const alerts = container.querySelectorAll('[role="alert"]');
  expect(alerts).toHaveLength(1);
  const banner = alerts[0] as HTMLElement;
  expect(banner.getAttribute("data-kind")).toBe("error");
  expect(banner.getAttribute("lang")).toBe("en");
  expect(banner.getAttribute("dir")).toBe("ltr");
  expect(banner.textContent).toContain(BUSY.en);
  expect(container.textContent).not.toContain("database_busy");
  const section = signInSection(container);
  expect(section.contains(banner)).toBe(true);
  const link = section.querySelector('[data-testid="oidc-login-link"]')!;
  // The banner comes before the button it asks the user to use again.
  expect(banner.compareDocumentPosition(link) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
});

test("[LOOP2TF3-BUSY-AR] in Arabic the banner says it in Arabic, right-to-left", () => {
  router.query = { login: "database_busy", lang: "ar" };
  const { container } = render(createElement(Home));
  const banner = container.querySelector('[role="alert"]') as HTMLElement;
  expect(banner).not.toBeNull();
  expect(banner.getAttribute("lang")).toBe("ar");
  expect(banner.getAttribute("dir")).toBe("rtl");
  expect(banner.textContent).toContain(BUSY.ar);
  expect(banner.textContent).not.toContain(BUSY.en);
});

// FTF-LOOP0-F2: a sign-in that met a database the API cannot reach lands with
// login=database_unavailable: the same banner, with the shared server text for that code.
test.each(["en", "ar"] as const)(
  "[LOOP2TF3-UNAVAILABLE] login=database_unavailable shows the shared unavailable text (%s)",
  (locale) => {
    router.query =
      locale === "ar"
        ? { login: "database_unavailable", lang: "ar" }
        : { login: "database_unavailable" };
    const { container } = render(createElement(Home));
    const banner = container.querySelector('[role="alert"]') as HTMLElement;
    expect(banner).not.toBeNull();
    expect(banner.getAttribute("data-kind")).toBe("error");
    expect(banner.textContent).toContain(serverFailureText(503, "database_unavailable", locale));
    expect(banner.textContent).not.toContain(BUSY[locale]);
    expect(container.textContent).not.toContain("database_unavailable");
    expect(router.replace).toHaveBeenCalledTimes(1);
  },
);

test.each([
  ["an unknown value", "membership_not_active"],
  ["a near miss", "database_busy_x"],
  ["a differently-cased value", "DATABASE_BUSY"],
  ["crafted markup", '<img src=x onerror="alert(1)">'],
  ["an empty value", ""],
])("[LOOP2TF3-CLOSED] %s renders no banner and is never echoed", (_label, value) => {
  router.query = { login: value };
  const { container } = render(createElement(Home));
  expect(container.querySelector('[role="alert"]')).toBeNull();
  expect(container.querySelector("img")).toBeNull();
  if (value) expect(container.innerHTML).not.toContain(value);
  expect(container.textContent).not.toContain(BUSY.en);
});

test("[LOOP2TF3-DROP] the parameter leaves the address (lang kept) and the notice stays", () => {
  router.query = { login: "database_busy", lang: "ar" };
  const view = render(createElement(Home));
  expect(router.replace).toHaveBeenCalledTimes(1);
  expect(router.replace).toHaveBeenCalledWith({ pathname: "/", query: { lang: "ar" } }, undefined, {
    shallow: true,
  });
  // Next answers the replace with the cleaned query; the notice is state, not the address.
  act(() => {
    router.query = { lang: "ar" };
    view.rerender(createElement(Home));
  });
  const banner = view.container.querySelector('[role="alert"]') as HTMLElement;
  expect(banner).not.toBeNull();
  expect(banner.textContent).toContain(BUSY.ar);
  expect(router.replace).toHaveBeenCalledTimes(1);
});

test("[LOOP2TF3-DROP-UNKNOWN] an unknown value is dropped from the address too", () => {
  router.query = { login: "something_else" };
  render(createElement(Home));
  expect(router.replace).toHaveBeenCalledWith({ pathname: "/", query: {} }, undefined, {
    shallow: true,
  });
});

test("[LOOP2TF3-NONE] with no login parameter there is no banner and no replace", () => {
  router.query = { lang: "ar" };
  const { container } = render(createElement(Home));
  expect(container.querySelector('[role="alert"]')).toBeNull();
  expect(router.replace).not.toHaveBeenCalled();
});

test("[LOOP2TF3-NOT-READY] before the router is ready nothing is shown or replaced", () => {
  router.isReady = false;
  router.query = { login: "database_busy" };
  const { container } = render(createElement(Home));
  expect(container.querySelector('[role="alert"]')).toBeNull();
  expect(router.replace).not.toHaveBeenCalled();
});
