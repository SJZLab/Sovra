import { useEffect, useRef, useState } from "react";

/**
 * A control that disables itself while its request is in flight loses keyboard focus to `<body>`
 * (Chromium blurs a disabled element), on success and on failure alike. `arm()` is called at the
 * start of the handler; when `busy` returns to false, focus goes back to the control that had it,
 * or, if that control was unmounted meanwhile, to `fallback()`. It never steals focus: nothing
 * happens unless focus is on `<body>` at that moment.
 */
export function useRefocusAfter(busy: boolean) {
  const target = useRef<HTMLElement | null>(null);
  const fallback = useRef<(() => HTMLElement | null) | null>(null);
  useEffect(() => {
    if (busy || !target.current) return;
    const armed = target.current;
    const backup = fallback.current;
    target.current = null;
    fallback.current = null;
    const active = document.activeElement;
    if (active && active !== document.body) return;
    (armed.isConnected ? armed : backup?.())?.focus();
  }, [busy]);
  return (backupFocus?: () => HTMLElement | null) => {
    const active = document.activeElement;
    target.current = active instanceof HTMLElement && active !== document.body ? active : null;
    fallback.current = backupFocus ?? null;
  };
}

/**
 * FTF-0516-F2: move focus to what a finished request produced (new content, an outcome, an error).
 *
 * Only when the user is still where the request left them (NN/g H3, WCAG 3.2). When the new content
 * renders, focus moves if the focused element is <body> or was removed (the action replaced what
 * was focused), or if it is still the element that was focused when the request settled and that
 * element was the busy trigger (or a field of the form whose submit is busy). Anywhere else the user
 * has gone since, focus stays with them.
 */
export function useFocusNext() {
  const pending = useRef<{
    resolve: () => HTMLElement | null;
    from: Element | null;
    atTrigger: boolean;
    tries: number;
  } | null>(null);
  const [, setTick] = useState(0);
  useEffect(() => {
    const next = pending.current;
    if (!next) return;
    const now = document.activeElement;
    const lost = !now || now === document.body || !now.isConnected;
    if (!lost && !(next.atTrigger && now === next.from)) {
      // The user moved on: leave focus with them.
      pending.current = null;
      return;
    }
    const el = next.resolve();
    if (el) {
      pending.current = null;
      if (document.activeElement !== el) el.focus();
    } else if (next.tries < 5) {
      next.tries += 1;
      setTick((t) => t + 1);
    } else {
      pending.current = null;
    }
  });
  return (resolve: () => HTMLElement | null) => {
    const from = document.activeElement;
    pending.current = { resolve, from, atTrigger: stillAtTrigger(from), tries: 0 };
    setTick((t) => t + 1);
  };
}

// FTF-UX07: the elements that had focus when a busy Button started its request (the button itself,
// or the field Enter was pressed in). Only these count as "still at the trigger" -- a field the
// user moved into after the request started does not, even inside the same form.
const requestStartedFrom = new Set<Element>();

/** Called by `Button` while `busy`: remembers where focus was when the request started. */
export function useNoteRequestStart(busy: boolean) {
  useEffect(() => {
    if (!busy) return;
    const el = document.activeElement;
    if (!el || el === document.body) return;
    requestStartedFrom.add(el);
    return () => {
      requestStartedFrom.delete(el);
    };
  }, [busy]);
}

function stillAtTrigger(el: Element | null): boolean {
  if (!el || el === document.body || !el.isConnected) return true;
  if (el.getAttribute("aria-busy") === "true") return true;
  // Enter in a field submits its form: that field is where the request started.
  return requestStartedFrom.has(el);
}

/**
 * FTF-UX07 PR B: true when focus is in a field the user types or chooses in. An outcome that
 * mounts later (an error, a notice) must not pull focus out of it; it is announced instead.
 */
export function userIsTyping(active: Element | null = document.activeElement): boolean {
  return (
    active instanceof HTMLElement &&
    active.isConnected &&
    (active.isContentEditable ||
      active instanceof HTMLTextAreaElement ||
      active instanceof HTMLSelectElement ||
      (active instanceof HTMLInputElement &&
        !["button", "submit", "reset", "checkbox", "radio", "file"].includes(active.type)))
  );
}

/**
 * FTF-UX07 PR B1 (F1, F2): may an outcome that mounts after a request (an error, a notice) take
 * focus? Only from <body> (or a removed element), or from a control inside the action's own area
 * (`scope`) that is not a field being typed in. Anywhere else the user has gone, focus stays with
 * them; the outcome is still announced (role=alert / role=status).
 */
export function mayTakeFocus(scope: Element | null | undefined): boolean {
  const active = document.activeElement;
  if (!active || active === document.body || !active.isConnected) return true;
  if (userIsTyping(active)) return false;
  return !!scope && scope.contains(active);
}
