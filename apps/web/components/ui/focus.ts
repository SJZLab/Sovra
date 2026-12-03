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
 * FTF-0516-F2: when an action replaces what was focused (a report loaded, issues appended, an
 * outcome shown), focus moves to the new content. `focusNext(resolve)` is called when the action
 * settles; after the next render(s) `resolve()` is asked for the element and it is focused. It
 * gives up after a few renders if the element never appears.
 */
export function useFocusNext() {
  const pending = useRef<{ resolve: () => HTMLElement | null; tries: number } | null>(null);
  const [tick, setTick] = useState(0);
  useEffect(() => {
    const next = pending.current;
    if (!next) return;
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
    pending.current = { resolve, tries: 0 };
    setTick((t) => t + 1);
    void tick;
  };
}
