import { useEffect, useRef, useState, type CSSProperties, type ReactElement } from "react";

import { BUSY_AFTER_MS } from "./Pending";

/** Visually hidden, still read by assistive technology. */
const SR_ONLY: CSSProperties = {
  position: "absolute",
  inlineSize: "1px",
  blockSize: "1px",
  overflow: "hidden",
  clipPath: "inset(50%)",
  whiteSpace: "nowrap",
};

/**
 * FTF-0516-F2: one polite announcer per screen for request start and completion (WCAG 4.1.3).
 * `start(text)` says `text` only if the request is still running after BUSY_AFTER_MS (NN/g: no
 * feedback before 1 s); `finish(text)` cancels that and says the outcome (or nothing). Failures are
 * not announced here: they are role="alert" regions of their own.
 */
export function useRequestAnnouncer(testId = "request-status"): {
  region: ReactElement;
  start: (text?: string) => void;
  finish: (text: string | null) => void;
} {
  const [text, setText] = useState("");
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  useEffect(
    () => () => {
      if (timer.current) clearTimeout(timer.current);
    },
    [],
  );
  // With no text, start only clears the region (a screen whose Pending already says the start
  // phrase): the result that follows is then spoken even when it repeats the previous one.
  const start = (busyText?: string) => {
    if (timer.current) clearTimeout(timer.current);
    timer.current = null;
    setText("");
    if (busyText !== undefined) timer.current = setTimeout(() => setText(busyText), BUSY_AFTER_MS);
  };
  const finish = (doneText: string | null) => {
    if (timer.current) clearTimeout(timer.current);
    timer.current = null;
    setText(doneText ?? "");
  };
  const region = (
    <p role="status" aria-live="polite" data-testid={testId} style={SR_ONLY}>
      {text}
    </p>
  );
  return { region, start, finish };
}
