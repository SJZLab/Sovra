// @vitest-environment jsdom
//
// FTF-0516-F1 -- the dataset issue resolution screen in Arabic (locale="ar"), against the same
// route-table fixtures as the certified ftf_0516.spec.ts (which still runs the English screen,
// unchanged). Every label, button, validation and error message is Arabic; server data (ids,
// hashes, detector / category / reason codes, actors, timestamps, the disclosure) is shown as sent,
// isolated in <bdi>; the closed vocabularies get Arabic labels; an unknown error code reads as the
// localized "unexpected answer" with the code once, as data.
import { createElement } from "react";

import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import { DatasetIssueResolutionUI } from "../components/dataset-factory/dataset_issue_resolution_ui";
import { ERRORS_0516, M0516, VOCAB_0516 } from "../components/dataset-factory/strings_0516";
import { serverFailureText } from "../components/ui";

const API_BASE = "http://localhost:8000";
const ORG = "11111111-1111-1111-1111-111111111111";
const PROJECT = "22222222-2222-2222-2222-222222222222";
const DATASET = "33333333-3333-3333-3333-333333333333";
const REPORT = "44444444-4444-4444-4444-444444444444";
const SUCCESSOR = "55555555-5555-5555-5555-555555555555";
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
  | "hold";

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
      const reply = replies[`${init.method} ${routeOf(url)}`];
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

/** Latin words outside <bdi> (server data): there must be none under Arabic. */
function latinOutsideData(el: HTMLElement = document.body): string[] {
  const clone = el.cloneNode(true) as HTMLElement;
  // <bdi> is server data; a textarea holds what the user typed
  clone.querySelectorAll("bdi, textarea").forEach((b) => b.remove());
  // "UUID" is the name of an identifier format, kept as is in both languages
  return (clone.textContent?.match(/[A-Za-z]{2,}/g) ?? []).filter((w) => w !== "UUID");
}
const ARABIC = /[\u0600-\u06FF]/;
// Numbers are formatted by Intl for "ar" (the digits are whatever the platform's ICU uses).
const ar = (n: number) => new Intl.NumberFormat("ar").format(n);

test("AR-1 the loaded screen is Arabic, right to left; data stays as sent, isolated", async () => {
  await loaded();
  const region = screen.getByRole("region", { name: M0516.region.ar });
  expect(region.getAttribute("lang")).toBe("ar");
  expect(region.getAttribute("dir")).toBe("rtl");
  expect(screen.getByRole("heading", { level: 2 }).textContent).toBe(M0516.heading.ar);
  const report = screen.getByTestId("report");
  for (const k of [
    "datasetVersion",
    "report",
    "issues",
    "blocksSplit",
    "blocksTraining",
    "resolutionVersion",
  ] as const)
    expect(report.textContent).toContain(M0516[k].ar);
  expect(report.textContent).toContain(ar(3)); // the resolution version, formatted for ar
  // the issue line: Arabic severity and state, detector/category/reason as data
  const line = screen.getByTestId(`issue-${ISSUE_OPEN}`);
  expect(line.textContent).toContain(VOCAB_0516.blocking!.ar);
  expect(line.textContent).toContain(VOCAB_0516.open!.ar);
  // positions [0, 2, 5]: Arabic numbers joined with the Arabic comma
  expect(line.textContent).toContain(` المواضع ${[0, 2, 5].map(ar).join("، ")}`);
  expect([...line.querySelectorAll("bdi")].map((b) => b.textContent)).toEqual(
    expect.arrayContaining(["pii", "personal_data", "pii_detected"]),
  );
  // a decided issue's evidence: hashes and actor as data, role in Arabic
  const decided = screen.getByTestId(`evidence-${ISSUE_DONE}`);
  expect(decided.textContent).toContain(EVIDENCE);
  expect(decided.textContent).toContain(VOCAB_0516.ml_engineer!.ar);
  expect(latinOutsideData()).toEqual([]);
});

test("AR-2 the decision form is Arabic: action labels (values stay codes), positions, rationale, problems", async () => {
  await loaded();
  review(ISSUE_OPEN);
  const select = screen.getByLabelText(M0516.action.ar) as HTMLSelectElement;
  expect([...select.options].map((o) => [o.value, o.textContent])).toEqual([
    ["exclude", VOCAB_0516.exclude!.ar],
    ["correct", VOCAB_0516.correct!.ar],
    ["new_version", VOCAB_0516.new_version!.ar],
  ]);
  expect(screen.getByText(M0516.positionsToExclude.ar)).toBeTruthy();
  expect(screen.getByLabelText(`الموضع ${ar(0)}`)).toBeTruthy();
  // problems, all Arabic
  expect(screen.getByText(M0516.rationaleRequired.ar)).toBeTruthy();
  expect(screen.getByText(M0516.selectPosition.ar)).toBeTruthy();
  type(reasonBox(), "x".repeat(2001));
  expect(screen.getByText(`يجب ألا يتجاوز المبرر ${ar(2000)} حرف.`)).toBeTruthy();
  fireEvent.change(select, { target: { value: "correct" } });
  expect(screen.getByText(M0516.successorRequired.ar)).toBeTruthy();
  expect(screen.getByLabelText(M0516.successorId.ar)).toBeTruthy();
  expect(screen.getByRole("list", { name: M0516.whyNot.ar })).toBeTruthy();
  expect(screen.getByRole("form", { name: M0516.resolveForm.ar })).toBeTruthy();
  expect(latinOutsideData()).toEqual([]);
});

test("AR-3 a recorded decision reads in Arabic, with the server's evidence and actor as data", async () => {
  await loaded();
  review(ISSUE_OPEN);
  type(reasonBox(), "because");
  fireEvent.click(screen.getByLabelText(`الموضع ${ar(0)}`));
  await submit();
  const status = screen.getByTestId("recorded-decision");
  expect(status.textContent).toContain(
    "سُجّل القرار: استبعاد (محلولة) بواسطة user-1 بصفة مهندس تعلم آلي.",
  );
  expect(status.textContent).toContain(EVIDENCE);
  expect(status.textContent).toContain(AFTER);
  expect(latinOutsideData(status)).toEqual([]);
});

test("AR-4 every known error code reads in Arabic; an unknown code is the localized unexpected answer with the code once, as data", async () => {
  for (const [code, msg] of Object.entries(ERRORS_0516)) {
    cleanup();
    replies = defaults();
    calls = [];
    await loaded();
    review(ISSUE_OPEN);
    type(reasonBox(), "because");
    fireEvent.click(screen.getByLabelText(`الموضع ${ar(0)}`));
    replies["POST resolve-issue"] = { ok: false, status: 409, body: { detail: code } };
    await submit();
    expect(screen.getByRole("alert").textContent, code).toBe(msg.ar);
  }
  cleanup();
  replies = defaults();
  await loaded();
  review(ISSUE_OPEN);
  type(reasonBox(), "because");
  fireEvent.click(screen.getByLabelText(`الموضع ${ar(0)}`));
  // FTF-LOOP-2-T-W2: the unknown-code sentence is pinned on a non-5xx answer (409); a 5xx is the
  // shared server text (below).
  replies["POST resolve-issue"] = { ok: false, status: 409, body: { detail: "brand_new_code" } };
  await submit();
  const alert = screen.getByRole("alert");
  // FTF-0516-F2: the code inside the sentence, before its full stop.
  expect(alert.textContent).toBe(
    `${M0516.unexpectedAnswer.ar.replace(/\.$/, "")} (brand_new_code).`,
  );
  expect(alert.querySelector("bdi")?.textContent).toBe("brand_new_code");
  expect(screen.queryByTestId("recorded-decision")).toBeNull();
  replies["POST resolve-issue"] = { ok: false, status: 500, body: { detail: "brand_new_code" } };
  await submit();
  expect(screen.getByRole("alert").textContent).toBe(
    serverFailureText(500, "brand_new_code", "ar"),
  );
  expect(screen.getByRole("alert").textContent).not.toContain("brand_new_code");
  expect(screen.queryByTestId("recorded-decision")).toBeNull();
});

test("AR-5 the screen's own errors (no body, network, malformed, mismatch) read in Arabic", async () => {
  replies["GET quality-report"] = { ok: false, status: 404, body: "x" };
  await loaded();
  expect(screen.getByRole("alert").textContent).toBe("فشل الطلب (404)");
  cleanup();
  // FTF-LOOP-2-T-W2: a 5xx with no readable code is the shared Arabic server text.
  replies = defaults();
  replies["GET quality-report"] = { ok: false, status: 502, body: "x" };
  await loaded();
  expect(screen.getByRole("alert").textContent).toBe(serverFailureText(502, null, "ar"));
  cleanup();
  replies = defaults();
  replies["GET quality-report"] = "network";
  await loaded();
  // r1: never the browser's English exception text under Arabic.
  expect(screen.getByRole("alert").textContent).toBe("خطأ في الشبكة: خطأ غير معروف");
  cleanup();
  replies = defaults();
  replies["GET quality-report"] = "unreachable";
  await loaded();
  expect(screen.getByRole("alert").textContent).toBe("خطأ في الشبكة: تعذّر الوصول إلى الخادم");
  cleanup();
  replies = defaults();
  replies["GET quality-report"] = "html";
  await loaded();
  expect(screen.getByRole("alert").textContent).toBe(M0516.unreadableReply.ar);
  cleanup();
  replies = defaults();
  replies["GET quality-report"] = "non-error";
  await loaded();
  expect(screen.getByRole("alert").textContent).toBe("خطأ في الشبكة: خطأ غير معروف");
  cleanup();
  replies = defaults();
  replies["GET quality-report"] = { ok: true, status: 200, body: {} };
  await loaded();
  expect(screen.getByRole("alert").textContent).toBe(M0516.malformed.ar);
  cleanup();
  replies = defaults();
  replies["GET quality-report"] = {
    ok: true,
    status: 200,
    body: report({ dataset_id: SUCCESSOR }),
  };
  await loaded();
  expect(screen.getByRole("alert").textContent).toBe(M0516.qualityMismatch.ar);
});

test("AR-6 an issue that offers no decision says why, in Arabic", async () => {
  await loaded();
  review(ISSUE_DONE);
  expect(screen.getByRole("note").textContent).toBe(
    "الحالة محلولة بالفعل؛ لا يمكن تغيير القرار هنا.",
  );
  review(ISSUE_FAIL);
  expect(screen.getByRole("note").textContent).toBe(M0516.detectorFailure.ar);
});

test("AR-7 the catalogue is complete: every message and code has en and ar, with the same placeholders", () => {
  const holes = (s: string) => (s.match(/\{\w+\}/g) ?? []).sort();
  for (const [k, m] of [
    ...Object.entries(M0516),
    ...Object.entries(ERRORS_0516),
    ...Object.entries(VOCAB_0516),
  ]) {
    expect(m.en.trim(), k).not.toBe("");
    expect(m.ar.trim(), k).not.toBe("");
    // a message with words of its own (beyond placeholders and punctuation) is Arabic
    if (/[A-Za-z]/.test(m.en.replace(/\{\w+\}/g, ""))) expect(ARABIC.test(m.ar), k).toBe(true);
    expect(holes(m.ar), k).toEqual(holes(m.en));
  }
});

test("AR-8 (r1 pins) not recorded, Load more, Submitting and the Recent decisions list name are Arabic", async () => {
  replies["GET issues"] = {
    ok: true,
    status: 200,
    body: { items: ISSUES, next_after: "a".repeat(64) },
  };
  replies["GET issue-resolutions"] = {
    ok: true,
    status: 200,
    body: { items: [resolution({ after_evidence_sha256: null })] },
  };
  await loaded();
  expect(screen.getByRole("button", { name: M0516.loadMore.ar })).toBeTruthy();
  const recent = screen.getByRole("list", { name: M0516.recentDecisions.ar });
  expect(recent.textContent).toContain(M0516.notRecorded.ar);
  review(ISSUE_OPEN);
  type(reasonBox(), "because");
  fireEvent.click(screen.getByLabelText(`الموضع ${ar(0)}`));
  replies["POST resolve-issue"] = "hold";
  await act(async () => {
    fireEvent.click(submitButton());
  });
  expect(submitButton().textContent).toBe(M0516.submitting.ar);
});

// FTF-0516-F2 r1: English says what kind of failure it was, as Arabic does; the browser's own
// error text (e.g. "Failed to fetch") is never shown in either language.
test("EN-r1 English network errors say the kind of failure in words, never the raw message", async () => {
  for (const [reply, want] of [
    ["network", "network error: unknown error"],
    ["unreachable", "network error: could not reach the server"],
    ["non-error", "network error: unknown error"],
  ] as const) {
    cleanup();
    replies = defaults();
    replies["GET quality-report"] = reply;
    mount({ locale: "en" });
    fireEvent.click(screen.getByRole("button", { name: M0516.loadReport.en }));
    await waitFor(() => expect(screen.getByRole("alert").textContent).toBe(want));
  }
});

test("AR-9 (r2) an unreadable reply to the decision never says nothing was changed", async () => {
  await loaded();
  review(ISSUE_OPEN);
  type(reasonBox(), "because");
  fireEvent.click(screen.getByLabelText(`الموضع ${ar(0)}`));
  replies["POST resolve-issue"] = "html";
  await submit();
  const alert = screen.getByRole("alert").textContent!;
  expect(alert).toBe(M0516.unreadableWriteReply.ar);
  expect(alert).not.toContain("لم يتم تغيير");
  expect(calls.filter((c) => c.init.method === "POST")).toHaveLength(1);
});

test("AR-10 the Arabic severity words are the report screen's (strings_0520)", async () => {
  const { M0520 } = await import("../components/dataset-factory/strings_0520");
  expect(VOCAB_0516.blocking!.ar).toBe(M0520.blocking.ar);
  expect(M0516.issueCounts.ar).toContain(`{warning} ${M0520.warning.ar}`);
});
