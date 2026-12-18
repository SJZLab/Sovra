// @vitest-environment jsdom
//
// FTF-0516-F2: the issues screen's actions keep keyboard focus while they run (the shared Button's
// `busy`), move it to the new content when they settle (useFocusNext), and announce start (after
// 1 s) and outcome (useRequestAnnouncer). Plus the certifier's I7 / I11 pins, the residual-risk
// label, English error text by cause, and the empty list. Harness copied from ftf_0516_f1.spec.ts.
import { createElement } from "react";

import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { DatasetIssueResolutionUI } from "../components/dataset-factory/dataset_issue_resolution_ui";
import { M0516 } from "../components/dataset-factory/strings_0516";
import { serverFailureText } from "../components/ui/errors";

const API_BASE = "http://localhost:8000";
const ORG = "11111111-1111-1111-1111-111111111111";
const PROJECT = "22222222-2222-2222-2222-222222222222";
const DATASET = "33333333-3333-3333-3333-333333333333";
const REPORT = "44444444-4444-4444-4444-444444444444";
const BASE = `${API_BASE}/api/v1/organizations/${ORG}/projects/${PROJECT}/datasets/${DATASET}`;
const sha = (c: string) => c.repeat(64);
const ISSUE_OPEN = sha("a");
const ISSUE_WARN = sha("b");
const ISSUE_FAIL = sha("c");
const ISSUE_DONE = sha("d");
const EVIDENCE = sha("e");
const AFTER = sha("f");

function report(extra: Record<string, unknown> = {}) {
  return {
    id: REPORT,
    dataset_id: DATASET,
    dataset_version: 2,
    dataset_sha256: sha("1"),
    report_seq: 1,
    report_sha256: sha("2"),
    detector_versions: { pii: "1" },
    detectors_reported: ["pii"],
    issue_count: 4,
    blocking_count: 2,
    warning_count: 2,
    resolution_version: 3,
    is_clean: false,
    blocks_split: true,
    blocks_training: true,
    residual_risk_disclosure: "A clean report is not proof the data has no personal data.",
    created_at: "2026-10-09T08:00:00+00:00",
    updated_at: "2026-10-09T08:00:00+00:00",
    ...extra,
  };
}

function resolution(extra: Record<string, unknown> = {}) {
  return {
    id: "66666666-6666-6666-6666-666666666666",
    quality_report_id: REPORT,
    issue_id: ISSUE_DONE,
    action: "exclude",
    engine_decision: "resolved",
    excluded_batch_positions: [1],
    successor_dataset_id: null,
    before_evidence_sha256: EVIDENCE,
    after_evidence_sha256: AFTER,
    reason: "removed the leaked row",
    actor_id: "user-1",
    actor_role: "ml_engineer",
    resolution_version_after: 3,
    created_at: "2026-10-09T09:00:00+00:00",
    ...extra,
  };
}

function issue(id: string, extra: Record<string, unknown> = {}) {
  return {
    issue_id: id,
    report_id: REPORT,
    detector: "pii",
    category: "personal_data",
    severity: "blocking",
    reason_code: "pii_detected",
    message_sha256: sha("9"),
    batch_positions: [0, 2, 5],
    record_indices: [10, null, 12],
    evidence_digest: null,
    is_detector_failure: false,
    evidence_sha256: EVIDENCE,
    state: "open",
    resolution: null,
    ...extra,
  };
}

const ISSUES = [
  issue(ISSUE_OPEN),
  issue(ISSUE_WARN, { severity: "warning" }),
  issue(ISSUE_FAIL, { is_detector_failure: true }),
  issue(ISSUE_DONE, { state: "resolved", resolution: resolution() }),
];

type Reply =
  | { ok: boolean; status: number; body: unknown }
  | "network"
  | "unreachable"
  | "html"
  | "non-error"
  | "hold"
  | { gate: Promise<void>; then: { ok: boolean; status: number; body: unknown } };

// The server's echo of the default exclude flow below (ISSUE_OPEN, position 0, reason "because"
// against resolution_version 3): every field matches what the UI sent, so a test overrides only
// the field it wants to differ.
function posted(
  item: Record<string, unknown> = {},
  top: Record<string, unknown> = {},
): { ok: boolean; status: number; body: { items: unknown[] } & Record<string, unknown> } {
  return {
    ok: true,
    status: 201,
    body: {
      quality_report_id: REPORT,
      resolution_version: 4,
      replayed: false,
      items: [
        resolution({
          issue_id: ISSUE_OPEN,
          action: "exclude",
          engine_decision: "resolved",
          excluded_batch_positions: [0],
          successor_dataset_id: null,
          before_evidence_sha256: EVIDENCE,
          after_evidence_sha256: AFTER,
          reason: "because",
          resolution_version_after: 4,
          ...item,
        }),
      ],
      ...top,
    },
  };
}
let replies: Record<string, Reply>;
let calls: Array<{ url: string; init: RequestInit }>;

function defaults(): Record<string, Reply> {
  return {
    "GET quality-report": { ok: true, status: 200, body: report() },
    "GET issues": { ok: true, status: 200, body: { items: ISSUES, next_after: null } },
    "GET issue-resolutions": { ok: true, status: 200, body: { items: [resolution()] } },
    "POST resolve-issue": posted(),
  };
}

function routeOf(url: string): string {
  return url.replace(BASE, "").replace(/^\//, "").split("?")[0] as string;
}

beforeEach(() => {
  replies = defaults();
  calls = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init: RequestInit) => {
      calls.push({ url, init });
      let reply = replies[`${init.method} ${routeOf(url)}`];
      if (typeof reply === "object" && "gate" in reply) {
        const held = reply;
        await held.gate;
        reply = held.then;
      }
      if (reply === undefined) throw new Error(`unmocked ${init.method} ${url}`);
      if (reply === "network") throw new Error("connection reset");
      if (reply === "unreachable") throw new TypeError("Failed to fetch");
      if (reply === "non-error") throw "boom";
      if (reply === "hold") return new Promise(() => undefined);
      if (reply === "html")
        return {
          ok: true,
          status: 200,
          json: async () => JSON.parse("<!doctype html>"),
        };
      return { ok: reply.ok, status: reply.status, json: async () => reply.body };
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function mount(overrides: Record<string, string> = {}) {
  return render(
    createElement(DatasetIssueResolutionUI, {
      locale: "ar",
      apiBaseUrl: API_BASE,
      organizationId: ORG,
      projectId: PROJECT,
      datasetId: DATASET,
      ...overrides,
    }),
  );
}

async function load() {
  fireEvent.click(screen.getByRole("button", { name: M0516.loadReport.ar }));
  await waitFor(() => expect(screen.queryByText(M0516.loading.ar)).toBeNull());
}

async function loaded() {
  const view = mount();
  await load();
  return view;
}

function review(issueId: string) {
  fireEvent.click(screen.getByRole("button", { name: `مراجعة ${issueId.slice(0, 8)}` }));
}
function reasonBox() {
  return screen.getByLabelText(M0516.rationale.ar) as HTMLTextAreaElement;
}
function type(box: HTMLElement, value: string) {
  fireEvent.change(box, { target: { value } });
}
function submitButton() {
  return screen.getByRole("button", {
    name: new RegExp(`${M0516.recordDecision.ar}|${M0516.submitting.ar}`),
  }) as HTMLButtonElement;
}
async function submit() {
  await act(async () => {
    fireEvent.click(submitButton());
  });
  await waitFor(() => expect(screen.queryByText(M0516.submitting.ar)).toBeNull());
}

// Numbers are formatted by Intl for "ar" (the digits are whatever the platform's ICU uses).
const ar = (n: number) => new Intl.NumberFormat("ar").format(n);

import { Button } from "../components/ui";

const active = () => document.activeElement?.getAttribute("data-testid") ?? document.activeElement;
function gated(then: { ok: boolean; status: number; body: unknown }) {
  let release!: () => void;
  const gate = new Promise<void>((r) => {
    release = r;
  });
  return { reply: { gate, then }, release };
}
const loadButton = () => screen.getByRole("button", { name: /Load quality report|Loading/ });

test("B1 a busy Button keeps focus and is inert: aria-disabled + aria-busy, not native-disabled, activation suppressed", () => {
  const onClick = vi.fn();
  const onSubmit = vi.fn((e: Event) => e.preventDefault());
  render(
    createElement(
      "form",
      { onSubmit },
      createElement(Button, { busy: true, type: "submit", onClick }, "Save"),
    ),
  );
  const button = screen.getByRole("button", { name: "Save" }) as HTMLButtonElement;
  button.focus();
  expect(document.activeElement).toBe(button);
  expect(button.disabled).toBe(false);
  expect(button.getAttribute("aria-disabled")).toBe("true");
  expect(button.getAttribute("aria-busy")).toBe("true");
  fireEvent.click(button);
  expect(onClick).not.toHaveBeenCalled();
  expect(onSubmit).not.toHaveBeenCalled();
  expect(document.activeElement).toBe(button);
});

test("F2-1 Load keeps focus on the busy button, then moves it to the report heading and announces it (en)", async () => {
  const { reply, release } = gated({ ok: true, status: 200, body: report() });
  replies["GET quality-report"] = reply;
  mount({ locale: "en" });
  loadButton().focus();
  fireEvent.click(loadButton());
  await waitFor(() => expect(loadButton().getAttribute("aria-busy")).toBe("true"));
  expect(document.activeElement).toBe(loadButton());
  expect(screen.getByTestId("issues-status").textContent).toBe("");
  // The start is announced only once the request has run for a second.
  await waitFor(() => expect(screen.getByTestId("issues-status").textContent).toBe("Loading..."), {
    timeout: 2_000,
  });
  release();
  await waitFor(() => expect(active()).toBe("report-heading"));
  // The success is said with its result, at any speed.
  expect(screen.getByTestId("issues-status").textContent).toBe(
    "Quality report loaded. Issues shown: 4.",
  );
});

test("F2-2 a failed load moves focus to its alert; nothing is announced as loaded", async () => {
  replies["GET quality-report"] = { ok: false, status: 500, body: { detail: "down" } };
  mount({ locale: "en" });
  loadButton().focus();
  fireEvent.click(loadButton());
  await waitFor(() => expect(active()).toBe("issues-error"));
  // FTF-LOOP-2-T-W2: a 5xx with an unknown code is the shared server text, never the code.
  expect(screen.getByRole("alert").textContent).toBe(serverFailureText(500, "down", "en"));
  expect(screen.getByRole("alert").textContent).not.toContain("down");
  expect(screen.getByTestId("issues-status").textContent).toBe("");
});

test("F2-3 Load more moves focus to the first appended issue and says how many", async () => {
  replies["GET issues"] = {
    ok: true,
    status: 200,
    body: { items: [ISSUES[0]], next_after: "a".repeat(64) },
  };
  mount({ locale: "en" });
  fireEvent.click(loadButton());
  await waitFor(() => expect(active()).toBe("report-heading"));
  replies["GET issues"] = { ok: true, status: 200, body: { items: [ISSUES[1]], next_after: null } };
  const more = screen.getByRole("button", { name: M0516.loadMore.en });
  more.focus();
  fireEvent.click(more);
  await waitFor(() => expect(active()).toBe(`issue-${ISSUE_WARN}`));
  expect(screen.getByTestId("issues-status").textContent).toBe("More issues loaded: 1.");
});

test("F2-4 Record decision keeps focus while busy, then moves it to the recorded outcome (role=status, I11); a refusal to its alert", async () => {
  await loaded();
  review(ISSUE_OPEN);
  type(reasonBox(), "because");
  fireEvent.click(screen.getByLabelText(`الموضع ${ar(0)}`));
  const { reply, release } = gated(posted() as { ok: boolean; status: number; body: unknown });
  replies["POST resolve-issue"] = reply;
  submitButton().focus();
  await act(async () => {
    fireEvent.click(submitButton());
  });
  expect(submitButton().getAttribute("aria-busy")).toBe("true");
  expect(submitButton().disabled).toBe(false);
  expect(document.activeElement).toBe(submitButton());
  release();
  await waitFor(() => expect(active()).toBe("recorded-decision"));
  expect(screen.getByTestId("recorded-decision").getAttribute("role")).toBe("status");
  // A refusal: focus to the alert.
  review(ISSUE_OPEN);
  type(reasonBox(), "because");
  fireEvent.click(screen.getByLabelText(`الموضع ${ar(0)}`));
  replies["POST resolve-issue"] = {
    ok: false,
    status: 409,
    body: { detail: "stale_resolution_version" },
  };
  await submit();
  await waitFor(() => expect(active()).toBe("issues-error"));
});

test("F2-5 (I7) a code that is an object-prototype name is an unknown code, in both languages", async () => {
  // FTF-LOOP-2-T-W2: the code lookup runs on a non-5xx answer (409); a 5xx is the shared server
  // text whatever its code, so the prototype name never reaches the lookup or the screen.
  for (const code of ["toString", "constructor", "__proto__"]) {
    for (const locale of ["en", "ar"] as const) {
      for (const status of [409, 500]) {
        cleanup();
        replies = defaults();
        replies["GET quality-report"] = { ok: false, status, body: { detail: code } };
        mount({ locale });
        fireEvent.click(screen.getByRole("button", { name: M0516.loadReport[locale] }));
        await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
        const alert = screen.getByRole("alert");
        const label = `${code} ${locale} ${status}`;
        if (status >= 500) {
          expect(alert.textContent, label).toBe(serverFailureText(status, code, locale));
          expect(alert.textContent, label).not.toContain(code);
          continue;
        }
        expect(alert.textContent, label).toContain(
          M0516.unexpectedAnswer[locale].replace(/\.$/, ""),
        );
        expect(alert.querySelector("bdi")?.textContent, label).toBe(code);
      }
    }
  }
});

test("F2-6 the residual-risk disclosure has a label in the page's language and the server text is marked English", async () => {
  for (const locale of ["en", "ar"] as const) {
    cleanup();
    replies = defaults();
    mount({ locale });
    fireEvent.click(screen.getByRole("button", { name: M0516.loadReport[locale] }));
    await waitFor(() => expect(screen.getByTestId("residual-risk")).toBeTruthy());
    expect(screen.getByTestId("residual-risk").textContent).toContain(
      M0516.residualRiskLabel[locale],
    );
    const text = screen.getByTestId("residual-risk-text");
    expect(text.tagName).toBe("BDI");
    expect(text.getAttribute("lang")).toBe("en");
  }
});

test("F2-7 English names an unreadable decision reply in words: it may or may not be recorded; check the list", async () => {
  mount({ locale: "en" });
  fireEvent.click(loadButton());
  await waitFor(() => expect(active()).toBe("report-heading"));
  fireEvent.click(screen.getByRole("button", { name: `Review ${ISSUE_OPEN.slice(0, 8)}` }));
  type(screen.getByLabelText(M0516.rationale.en), "because");
  fireEvent.click(screen.getByLabelText("position 0"));
  replies["POST resolve-issue"] = "html";
  fireEvent.click(screen.getByRole("button", { name: M0516.recordDecision.en }));
  await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
  const text = screen.getByRole("alert").textContent ?? "";
  expect(text).toBe(M0516.unreadableWriteReply.en);
  // The ruling's three parts, in words: the reply was unreadable, the decision may or may not be
  // recorded, check the list before retrying.
  expect(text).toContain("could not read the reply");
  expect(text).toContain("may or may not have been recorded");
  expect(text).toContain("check the list of decisions before trying again");
  expect(text).not.toMatch(/network error|nothing (was )?changed/i);
});

test("F2-8 an empty issue list is an EmptyState with a way to reload", async () => {
  replies["GET issues"] = { ok: true, status: 200, body: { items: [], next_after: null } };
  mount({ locale: "en" });
  fireEvent.click(loadButton());
  await waitFor(() =>
    expect(screen.getByRole("heading", { name: M0516.noIssuesTitle.en })).toBeTruthy(),
  );
  expect(screen.getByText(M0516.noIssuesWhy.en)).toBeTruthy();
});

test("B2 without `busy` a caller's own aria-busy / aria-disabled stand", () => {
  render(createElement(Button, { "aria-busy": true, "aria-disabled": true }, "Load"));
  const button = screen.getByRole("button", { name: "Load" });
  expect(button.getAttribute("aria-busy")).toBe("true");
  expect(button.getAttribute("aria-disabled")).toBe("true");
});

test("F2-9 a fast load (well under 1 s) is still announced with its result, en and ar", async () => {
  for (const [locale, want] of [
    ["en", "Quality report loaded. Issues shown: 4."],
    [
      "ar",
      `تم تحميل تقرير الجودة. عدد المشكلات المعروضة: ${new Intl.NumberFormat("ar").format(4)}.`,
    ],
  ] as const) {
    cleanup();
    replies = defaults();
    mount({ locale });
    fireEvent.click(screen.getByRole("button", { name: M0516.loadReport[locale] }));
    await waitFor(() => expect(screen.getByTestId("issues-status").textContent).toBe(want));
  }
});

// FTF-0516-F2 r1 (A): a request that settles after the user moved on never takes focus back.
test("F2-10 Load more and Load report leave focus where the user moved it while they ran (typing is never lost)", async () => {
  replies["GET issues"] = {
    ok: true,
    status: 200,
    body: { items: [ISSUES[0]], next_after: "a".repeat(64) },
  };
  await loaded();
  review(ISSUE_OPEN);
  // Load more: pressed, then the user goes to the rationale and types.
  const more = gated({ ok: true, status: 200, body: { items: [ISSUES[1]], next_after: null } });
  replies["GET issues"] = more.reply;
  const moreButton = screen.getByRole("button", { name: M0516.loadMore.ar });
  moreButton.focus();
  fireEvent.click(moreButton);
  await waitFor(() => expect(moreButton.getAttribute("aria-busy")).toBe("true"));
  reasonBox().focus();
  more.release();
  await waitFor(() => expect(screen.getByTestId(`issue-${ISSUE_WARN}`)).toBeTruthy());
  await waitFor(() => expect(screen.getByTestId("issues-status").textContent).toContain(ar(1)));
  expect(document.activeElement, "Load more").toBe(reasonBox());
  // Load report: a control outside the screen keeps focus; it is never pulled to the heading.
  const arLoad = () =>
    screen.getByRole("button", {
      name: new RegExp(`${M0516.loadReport.ar}|${M0516.loading.ar}`),
    }) as HTMLButtonElement;
  const outside = document.body.appendChild(document.createElement("button"));
  const reload = gated({ ok: true, status: 200, body: report() });
  replies["GET quality-report"] = reload.reply;
  arLoad().focus();
  fireEvent.click(arLoad());
  await waitFor(() => expect(arLoad().getAttribute("aria-busy")).toBe("true"));
  outside.focus();
  reload.release();
  await waitFor(() => expect(arLoad().getAttribute("aria-busy")).toBe(null));
  await act(async () => undefined);
  expect(document.activeElement, "Load report").toBe(outside);
  outside.remove();
});

// FTF-0516-F2 r1 (C): the announcer is a live region, hidden only visually, and an early finish
// cancels the pending start phrase for good.
test("F2-11 the announcer is role=status, aria-live=polite, visually hidden but exposed; a finish before 1 s keeps the result past 1 s", async () => {
  mount({ locale: "en" });
  const region = screen.getByTestId("issues-status");
  expect(region.getAttribute("role")).toBe("status");
  expect(region.getAttribute("aria-live")).toBe("polite");
  expect(region.closest('[aria-hidden="true"],[inert]')).toBeNull();
  const style = region.style;
  expect(style.display).not.toBe("none");
  expect(style.visibility).not.toBe("hidden");
  expect(style.position).toBe("absolute");
  expect(style.clipPath).toBe("inset(50%)");
  fireEvent.click(loadButton());
  await waitFor(() => expect(region.textContent).toBe("Quality report loaded. Issues shown: 4."));
  await new Promise((r) => setTimeout(r, 1_200));
  expect(region.textContent).toBe("Quality report loaded. Issues shown: 4.");
});

test("F2-12 switching dataset while a load waits cancels its pending start phrase", async () => {
  const held = gated({ ok: true, status: 200, body: report() });
  replies["GET quality-report"] = held.reply;
  const view = mount({ locale: "en" });
  fireEvent.click(loadButton());
  await act(async () => undefined);
  view.rerender(
    createElement(DatasetIssueResolutionUI, {
      locale: "en",
      apiBaseUrl: API_BASE,
      organizationId: ORG,
      projectId: PROJECT,
      datasetId: "99999999-9999-4999-8999-999999999999",
    }),
  );
  await new Promise((r) => setTimeout(r, 1_200));
  expect(screen.getByTestId("issues-status").textContent).toBe("");
  held.release();
});

// FTF-0516-F2 r2: Enter in a field submits its form; while that submit is busy the field counts as
// "at the trigger", so a refusal still takes focus to the alert (UX_STANDARD: a failed submit
// focuses its error).
test("F2-13 a refused decision submitted with Enter from the successor field moves focus to the alert", async () => {
  await loaded();
  review(ISSUE_OPEN);
  fireEvent.change(screen.getByLabelText(M0516.action.ar), { target: { value: "correct" } });
  type(reasonBox(), "fixed upstream");
  const successor = screen.getByLabelText(M0516.successorId.ar) as HTMLInputElement;
  type(successor, "77777777-7777-4777-8777-777777777777");
  const held = gated({ ok: false, status: 409, body: { detail: "stale_resolution_version" } });
  replies["POST resolve-issue"] = held.reply;
  successor.focus();
  await act(async () => {
    fireEvent.submit(successor.form!);
  });
  await waitFor(() => expect(submitButton().getAttribute("aria-busy")).toBe("true"));
  expect(document.activeElement).toBe(successor);
  held.release();
  await waitFor(() => expect(active()).toBe("issues-error"));
});

// FTF-UX07: only where the request started counts as "at the trigger". A click on Record decision
// followed by a move into a field of the same form leaves focus in that field when the reply lands;
// a refusal is still announced (role=alert) but does not pull focus away.
test("F2-14 a field the user moved into after pressing submit keeps focus when the reply lands", async () => {
  await loaded();
  review(ISSUE_OPEN);
  fireEvent.change(screen.getByLabelText(M0516.action.ar), { target: { value: "correct" } });
  type(reasonBox(), "fixed upstream");
  const successor = screen.getByLabelText(M0516.successorId.ar) as HTMLInputElement;
  type(successor, "77777777-7777-4777-8777-777777777777");
  const held = gated({ ok: false, status: 409, body: { detail: "stale_resolution_version" } });
  replies["POST resolve-issue"] = held.reply;
  submitButton().focus();
  await act(async () => {
    fireEvent.click(submitButton());
  });
  await waitFor(() => expect(submitButton().getAttribute("aria-busy")).toBe("true"));
  successor.focus();
  held.release();
  await waitFor(() => expect(screen.getByTestId("issues-error")).toBeTruthy());
  await act(async () => undefined);
  expect(document.activeElement).toBe(successor);
});

// FTF-UX07 (certifier N1): every access refusal uses the shared map, in both languages, and is
// never worded as retryable.
import { RBAC_CODES, rbacText } from "../components/ui";

test("F2-15 each backend access-refusal code shows the shared recovery text (en and ar), never 'retry'", async () => {
  for (const locale of ["en", "ar"] as const) {
    for (const code of RBAC_CODES) {
      cleanup();
      replies = defaults();
      replies["GET quality-report"] = {
        ok: false,
        status: code === "not_authenticated" ? 401 : 403,
        body: { detail: code },
      };
      mount({ locale });
      fireEvent.click(screen.getByRole("button", { name: M0516.loadReport[locale] }));
      await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
      const text = screen.getByRole("alert").textContent ?? "";
      expect(text, `${locale} ${code}`).toBe(rbacText(code, locale));
      expect(text).not.toMatch(/retried|unexpected|does not recognise|لا تتعرّف/);
    }
  }
});

// FTF-UX07 (PR A advisory A2): start() clears the region, so a result identical to the last one is
// set fresh (and spoken again) rather than left unchanged (which assistive technology ignores).
import { useRequestAnnouncer } from "../components/ui";

test("F2-16 start() empties the region; the same result is then set again", async () => {
  let api: ReturnType<typeof useRequestAnnouncer> | null = null;
  function Probe() {
    api = useRequestAnnouncer("probe-status");
    return api.region;
  }
  render(createElement(Probe));
  await waitFor(() => expect(screen.getByTestId("probe-status")).toBeTruthy());
  const seen: string[] = [];
  const observer = new MutationObserver(() =>
    seen.push(screen.getByTestId("probe-status").textContent ?? ""),
  );
  observer.observe(screen.getByTestId("probe-status"), {
    childList: true,
    characterData: true,
    subtree: true,
  });
  await act(async () => api!.finish("Loaded: 1."));
  await act(async () => api!.start());
  expect(screen.getByTestId("probe-status").textContent).toBe("");
  await act(async () => api!.finish("Loaded: 1."));
  observer.disconnect();
  expect(seen.filter((t) => t === "Loaded: 1.").length).toBe(2);
});
