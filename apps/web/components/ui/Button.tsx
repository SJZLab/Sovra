import { useId, type ButtonHTMLAttributes, type CSSProperties } from "react";

import { useNoteRequestStart } from "./focus";
import { cleanText } from "./text";

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: "primary" | "secondary" | "danger";
  /** NN/g H5: an impossible action stays visible but disabled WITH the reason shown. */
  disabledReason?: string;
  /**
   * FTF-0516-F2: the action is running. The button stays focusable (never native-disabled, which
   * would drop keyboard focus to <body>): aria-disabled + aria-busy, activation suppressed, the
   * disabled look. `disabled` keeps its meaning for an impossible action.
   */
  busy?: boolean;
}

/** Each variant is visibly distinct (NN/g H4): primary fills with the action colour, danger
 * fills with the danger colour, secondary is an outline — never colour-only (the border/fill
 * difference itself, not hue alone, carries the distinction for colour-blind users). */
const VARIANT_STYLE: Record<NonNullable<ButtonProps["variant"]>, CSSProperties> = {
  primary: {
    background: "var(--color-action)",
    color: "var(--color-action-text)",
    borderWidth: "2px",
    borderStyle: "solid",
    borderColor: "var(--color-action)",
  },
  danger: {
    background: "var(--color-danger)",
    color: "var(--color-action-text)",
    borderWidth: "2px",
    borderStyle: "solid",
    borderColor: "var(--color-danger)",
  },
  secondary: {
    background: "transparent",
    color: "var(--color-text)",
    borderWidth: "2px",
    borderStyle: "solid",
    borderColor: "var(--color-muted)",
  },
};

/** A disabled button is visibly different without relying on colour or opacity alone (H4/H5):
 * a dashed border, the not-allowed cursor and a flat surface in place of the variant fill. */
const DISABLED_STYLE: CSSProperties = {
  background: "var(--color-surface-2)",
  color: "var(--color-muted)",
  borderStyle: "dashed",
  borderColor: "var(--color-muted)",
  cursor: "not-allowed",
};

/** Primary actions name the result ("Create dataset"), never "Submit" (UX_STANDARD 3.2). */
export function Button({
  variant = "secondary",
  disabledReason,
  disabled,
  busy = false,
  children,
  id,
  "aria-describedby": callerDescribedBy,
  style,
  onClick,
  ...rest
}: ButtonProps) {
  const autoId = useId();
  const reason = cleanText(disabledReason);
  useNoteRequestStart(busy);
  const isDisabled = Boolean(disabled || reason) && !busy;
  const reasonId = reason ? `${id ?? autoId}-reason` : undefined;
  const describedBy = [callerDescribedBy, reasonId].filter(Boolean).join(" ") || undefined;
  return (
    <>
      <button
        type="button"
        {...rest}
        id={id}
        data-variant={variant}
        disabled={isDisabled}
        // A caller's own aria-busy / aria-disabled stand unless `busy` is set.
        aria-disabled={busy ? true : rest["aria-disabled"]}
        aria-busy={busy ? true : rest["aria-busy"]}
        aria-describedby={describedBy}
        onClick={(event) => {
          // A busy button keeps focus but does nothing (a form's implicit submit included).
          if (busy) {
            event.preventDefault();
            return;
          }
          onClick?.(event);
        }}
        style={{
          minBlockSize: "var(--target-min)",
          minInlineSize: "var(--target-min)",
          ...VARIANT_STYLE[variant],
          ...(isDisabled || busy ? DISABLED_STYLE : null),
          ...style,
        }}
      >
        {children}
      </button>
      {reason ? (
        <span id={reasonId} data-testid="disabled-reason">
          {reason}
        </span>
      ) : null}
    </>
  );
}
