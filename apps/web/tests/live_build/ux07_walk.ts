// FTF-UX07: the one walk every action pin runs, in one of three stub modes (see ux07_stub.ts).
//
// - slow (1.5 s): focus stays on the pressed trigger while it is busy (aria-busy, never native
//   disabled), the start phrase is said once the 1 s delay passes, then focus lands on the
//   expected new content and the status region carries the RESULT phrase.
// - fast (~300 ms): the same landing and the same result phrase (never only "Loading…").
// - refuse (4xx): focus lands on the error, which is connected and named as an alert.
// In every case the focused element is connected and is not <body>, and the status region is not
// inside an aria-hidden or inert subtree.
import type { Locator, Page } from "@playwright/test";
import { expect } from "vitest";

import { ux07, type Ux07Mode } from "../support/ux07_stub";

export interface Ux07Action {
  where: string;
  mode: Ux07Mode;
  /** Locates the trigger. Focused, then pressed with Enter. */
  trigger: Locator;
  /** data-testid of the polite status region the screen announces through. */
  status: string;
  /** The start phrase (said once, by an exposed live region, only on the slow run). */
  start: string;
  /** The result phrase on success. */
  result: string;
  /** data-testid that should hold focus after success. */
  focusOk: string;
  /** data-testid that should hold focus after a refusal. */
  focusRefused: string;
  /**
   * data-testid that holds focus while busy when it is not the trigger itself (a dialog's Confirm
   * closes the dialog and returns focus to the button that opened it, which then shows busy).
   */
  busyOn?: string;
}

export async function activeId(page: Page): Promise<string> {
  return page.evaluate(() => {
    const el = document.activeElement;
    if (!el || el === document.body) return "BODY";
    if (!el.isConnected) return "DETACHED";
    return (
      el.getAttribute("data-testid") ??
      `${el.tagName}${el.getAttribute("aria-busy") === "true" ? "[busy]" : ""}`
    );
  });
}

export async function walkAction(page: Page, a: Ux07Action): Promise<void> {
  ux07.mode = a.mode;
  const where = (step: string) => `${a.where} [${a.mode}]: ${step}`;
  const region = page.getByTestId(a.status);
  const said = () => region.textContent();
  await a.trigger.focus();
  const triggerId = a.busyOn ?? (await activeId(page));
  await page.keyboard.press("Enter");
  if (a.mode === "slow") {
    await expect
      .poll(
        () =>
          page.evaluate(() => {
            const el = document.activeElement as HTMLButtonElement | null;
            if (!el || el === document.body) return "BODY";
            return `${el.getAttribute("aria-busy")}|${el.disabled}`;
          }),
        { message: where("busy, focusable, not disabled"), timeout: 1000, interval: 25 },
      )
      .toBe("true|false");
    expect(await activeId(page), where("focus stays on the trigger")).toBe(triggerId);
    // The start phrase is said by an exposed live region: the screen's announcer, or its Pending
    // (role=status) where that already says it (never both, so it is not said twice).
    const saying = () =>
      page.evaluate(() =>
        Array.from(document.querySelectorAll('[role="status"],[aria-live]'))
          .filter((el) => el.closest('[aria-hidden="true"],[inert]') === null)
          .filter((el) => el.getAttribute("aria-live") !== "off")
          .map((el) => (el.textContent ?? "").trim()),
      );
    await expect
      .poll(async () => (await saying()).filter((t) => t.includes(a.start)).length, {
        message: where("start said"),
        timeout: 1400,
        interval: 50,
      })
      .toBeGreaterThan(0);
    // Once both 1 s timers have had time to fire, it is said by exactly one region.
    await page.waitForTimeout(250);
    expect(
      (await saying()).filter((t) => t.includes(a.start)).length,
      where("start said once"),
    ).toBe(1);
    expect(await activeId(page), where("still on the trigger after the start")).toBe(triggerId);
  }
  const target = a.mode === "refuse" ? a.focusRefused : a.focusOk;
  await expect
    .poll(() => activeId(page), { message: where("focus after settling"), timeout: 5000 })
    .toBe(target);
  if (a.mode === "refuse") {
    expect(
      await page
        .getByTestId(a.focusRefused)
        .evaluate((el) => el.matches('[role="alert"]') || !!el.querySelector('[role="alert"]')),
      where("the error is an alert"),
    ).toBe(true);
    expect(await said(), where("a refusal never leaves the start phrase")).not.toBe(a.start);
  } else {
    expect(await said(), where("result phrase")).toBe(a.result);
  }
  expect(
    await region.evaluate((el) =>
      [
        el.getAttribute("role"),
        el.getAttribute("aria-live"),
        el.closest('[aria-hidden="true"],[inert]') === null,
      ].join("|"),
    ),
    where("status region is a polite live region, exposed"),
  ).toBe("status|polite|true");
}

/**
 * FTF-UX07 (the FTF-0516-F2 r1 regression class): the user presses the action, then moves focus
 * elsewhere while it runs. When it settles (its result is announced), focus must still be where
 * the user went. `elsewhere` is either a field on the screen or a control added outside it.
 */
export async function walkMovedOn(
  page: Page,
  a: {
    where: string;
    trigger: Locator;
    status: string;
    result: string;
    elsewhere?: Locator;
    /** data-testid of the element that shows busy (defaults to the trigger). */
    busyOn?: string;
  },
): Promise<void> {
  ux07.mode = "slow";
  const where = (step: string) => `${a.where} [moved on]: ${step}`;
  let target = a.elsewhere;
  if (!target) {
    await page.evaluate(() => {
      if (document.querySelector('[data-testid="ux07-elsewhere"]')) return;
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = "elsewhere";
      b.setAttribute("data-testid", "ux07-elsewhere");
      document.body.appendChild(b);
    });
    target = page.getByTestId("ux07-elsewhere");
  }
  await a.trigger.focus();
  await page.keyboard.press("Enter");
  const busy = a.busyOn ? page.getByTestId(a.busyOn) : a.trigger;
  await expect
    .poll(() => busy.getAttribute("aria-busy"), {
      message: where("busy"),
      timeout: 1000,
      interval: 25,
    })
    .toBe("true");
  await target.focus();
  const mark = await target.evaluate((el) => {
    el.setAttribute("data-ux07-moved", "1");
    return true;
  });
  expect(mark).toBe(true);
  // Settled: the busy element is no longer busy (a stale identical result cannot pass early).
  await expect
    .poll(() => busy.getAttribute("aria-busy"), { message: where("settled"), timeout: 5000 })
    .not.toBe("true");
  expect(await page.getByTestId(a.status).textContent(), where("result said")).toBe(a.result);
  await page.waitForTimeout(200);
  expect(
    await page.evaluate(() => document.activeElement?.getAttribute("data-ux07-moved") ?? "OTHER"),
    where("focus stays where the user moved it"),
  ).toBe("1");
  await target.evaluate((el) => el.removeAttribute("data-ux07-moved"));
  // The control added outside the screen is test scaffolding: remove it (it sits outside landmarks).
  if (!a.elsewhere)
    await page.evaluate(() => document.querySelector('[data-testid="ux07-elsewhere"]')?.remove());
}

/**
 * FTF-UX07 PR B (F1, F2, A5): the refusal path of the moved-on case. The user presses the action,
 * moves into a field while it runs, and the request is refused: the error is announced (it is or
 * holds a role=alert) and focus stays in the field. With no `elsewhere`, a text field is added
 * outside the screen for the move.
 */
export async function walkMovedOnRefused(
  page: Page,
  a: { where: string; trigger: Locator; alert: string; elsewhere?: Locator; busyOn?: string },
): Promise<void> {
  ux07.mode = "slowrefuse";
  const where = (step: string) => `${a.where} [moved on, refused]: ${step}`;
  let target = a.elsewhere;
  if (!target) {
    await page.evaluate(() => {
      if (document.querySelector('[data-testid="ux07-elsewhere-field"]')) return;
      const input = document.createElement("input");
      input.setAttribute("aria-label", "elsewhere");
      input.setAttribute("data-testid", "ux07-elsewhere-field");
      document.body.appendChild(input);
    });
    target = page.getByTestId("ux07-elsewhere-field");
  }
  await a.trigger.focus();
  await page.keyboard.press("Enter");
  const busy = a.busyOn ? page.getByTestId(a.busyOn) : a.trigger;
  await expect
    .poll(() => busy.getAttribute("aria-busy"), {
      message: where("busy"),
      timeout: 1000,
      interval: 25,
    })
    .toBe("true");
  await target.focus();
  await target.evaluate((el) => el.setAttribute("data-ux07-moved", "1"));
  await expect
    .poll(() => page.getByTestId(a.alert).count(), { message: where("refused"), timeout: 5000 })
    .toBeGreaterThan(0);
  await page.waitForTimeout(300);
  expect(
    await page
      .getByTestId(a.alert)
      .first()
      .evaluate((el) => el.matches('[role="alert"]') || !!el.querySelector('[role="alert"]')),
    where("the error is an alert"),
  ).toBe(true);
  expect(
    await page.evaluate(() => document.activeElement?.getAttribute("data-ux07-moved") ?? "OTHER"),
    where("focus stays in the field the user moved into"),
  ).toBe("1");
  await target.evaluate((el) => el.removeAttribute("data-ux07-moved"));
  if (!a.elsewhere) {
    await page.evaluate(() =>
      document.querySelector('[data-testid="ux07-elsewhere-field"]')?.remove(),
    );
  }
}
