// @vitest-environment jsdom
//
// FTF-0501-F3: the upload screen's focus and announcements (certifier, severity 3): after every
// action focus moves to the new step's outcome, never <body>; progress, "All parts uploaded" and
// "Finalizing..." are live regions (progress throttled); no final state is a dead end; an unknown
// rejection reason names the next step. Harness copied from ftf_0501_f1.spec.ts.
import { createElement } from "react";

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import {
  draftStorageKey,
  finalizeUrl,
  partsUrl,
  partUrlsUrl,
  ResumableDatasetUploadUI,
  sessionsUrl,
  sessionUrl,
} from "../components/dataset-factory/resumable_dataset_upload_ui";

const API_BASE = "http://localhost:8000";
const ORG_ID = "11111111-1111-1111-1111-111111111111";
const PROJECT_ID = "22222222-2222-2222-2222-222222222222";
const CONNECTION_ID = "33333333-3333-3333-3333-333333333333";
const SESSION_ID = "44444444-4444-4444-4444-444444444444";
const DATASET_ID = "55555555-5555-5555-5555-555555555555";

const SESSIONS_URL = sessionsUrl(API_BASE, ORG_ID, PROJECT_ID);
const SESSION_URL = sessionUrl(API_BASE, ORG_ID, PROJECT_ID, SESSION_ID);
const PARTS_URL = partsUrl(API_BASE, ORG_ID, PROJECT_ID, SESSION_ID);
const PART_URLS_URL = partUrlsUrl(API_BASE, ORG_ID, PROJECT_ID, SESSION_ID);
const FINALIZE_URL = finalizeUrl(API_BASE, ORG_ID, PROJECT_ID, SESSION_ID);
const PART1_URL = "https://storage.example/part1";
const PART2_URL = "https://storage.example/part2";

const DRAFT_KEY = draftStorageKey(ORG_ID, PROJECT_ID, CONNECTION_ID);

// 5 bytes, split as part_size_bytes=3/part_count=2 -> parts of 3 and 2 bytes.
const FILE_BYTES = new Uint8Array([10, 20, 30, 40, 50]);
// SHA-256 of FILE_BYTES, fixed at module load: the generated case tables below are built
// when this file is collected, before any beforeAll hook could fill a variable in. A test
// further down proves the constant is the real digest of those bytes.
const HASH = "6ef53a6408ec4429791fa808e4fbe7843f936316950a20ba5fbbbdd01cd29899";

function testFile(bytes: Uint8Array, name = "data.jsonl"): File {
  return new File([bytes as BlobPart], name, { type: "application/jsonl" });
}

type Json = Record<string, unknown>;

function session(overrides: Json = {}): Json {
  return {
    id: SESSION_ID,
    project_id: PROJECT_ID,
    dataset_source_connection_id: CONNECTION_ID,
    purpose: "training",
    status: "open",
    declared_size_bytes: 5,
    declared_sha256: HASH,
    declared_content_type: "application/json",
    rejection_reason: null,
    created_at: "2026-10-09T00:00:00+00:00",
    expires_at: "2026-10-09T01:00:00+00:00",
    finalized_at: null,
    part_size_bytes: 3,
    part_count: 2,
    ...overrides,
  };
}

function listing(partNumbers: number[] = [], overrides: Json = {}): Json {
  return {
    part_size_bytes: 3,
    part_count: 2,
    parts: partNumbers.map((n) => ({ part_number: n, size_bytes: n === 2 ? 2 : 3 })),
    ...overrides,
  };
}

function grant(partNumber: number, overrides: Json = {}): Json {
  return {
    part_number: partNumber,
    method: "PUT",
    url: partNumber === 1 ? PART1_URL : PART2_URL,
    content_length: partNumber === 1 ? 3 : 2,
    expires_at: "2026-10-09T00:05:00+00:00",
    ...overrides,
  };
}

function grants(numbers: number[]): Json {
  return { parts: numbers.map((n) => grant(n)) };
}

function datasetBody(overrides: Json = {}): Json {
  return {
    id: DATASET_ID,
    organization_id: ORG_ID,
    project_id: PROJECT_ID,
    name: "my-dataset",
    version: 1,
    purpose: "training",
    upload_session_id: SESSION_ID,
    verified_sha256: HASH,
    verified_size_bytes: 5,
    created_by: "user:jane",
    created_at: "2026-10-09T00:02:00+00:00",
    ...overrides,
  };
}

type Plain = { status?: number; body?: unknown; jsonThrows?: boolean; jsonGate?: Promise<void> };
type Reply = Plain | "throw" | ((init?: { body?: unknown }) => Plain | "throw") | Promise<Plain>;
let replies: Record<string, Reply[]>;
let unexpected: string[];

function enqueue(method: string, url: string, ...queued: Reply[]) {
  const key = `${method} ${url}`;
  replies[key] = [...(replies[key] ?? []), ...queued];
}

function ok(body: unknown, status = 200): Plain {
  return { status, body };
}

function fail(status: number, detail: string | null): Plain {
  return { status, body: detail === null ? {} : { detail } };
}

beforeEach(() => {
  replies = {};
  unexpected = [];
  window.localStorage.clear();
  vi.stubGlobal(
    "fetch",
    vi.fn(async (url: string, init?: { method?: string; body?: unknown }) => {
      const key = `${init?.method ?? "GET"} ${url}`;
      let next: Reply | undefined = replies[key]?.shift();
      if (!next) {
        unexpected.push(key);
        throw new Error(`unexpected request ${key}`);
      }
      if (typeof next === "function") next = next(init);
      const settled: Plain | "throw" = await next;
      if (settled === "throw") throw new Error("network drop");
      const status = settled.status ?? 200;
      return {
        ok: status >= 200 && status < 300,
        status,
        json: async () => {
          if (settled.jsonGate) await settled.jsonGate;
          if (settled.jsonThrows) throw new SyntaxError("Unexpected token < in JSON");
          return settled.body;
        },
      };
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  window.localStorage.clear();
});

const PROPS = {
  apiBaseUrl: API_BASE,
  organizationId: ORG_ID,
  projectId: PROJECT_ID,
  datasetSourceConnectionId: CONNECTION_ID,
};

function renderUI(props: Partial<typeof PROPS> = {}) {
  return render(createElement(ResumableDatasetUploadUI, { ...PROPS, ...props }));
}

async function selectFileAndStart(file: File) {
  fireEvent.change(screen.getByTestId("upload-file-input"), { target: { files: [file] } });
  fireEvent.click(screen.getByTestId("upload-start-button"));
}

function seedFreshUpload(partsListing: Json = listing()) {
  enqueue("POST", SESSIONS_URL, ok(session(), 201));
  enqueue("GET", PARTS_URL, ok(partsListing));
  enqueue("POST", PART_URLS_URL, (init) => {
    const requested = (JSON.parse(String(init?.body)) as { part_numbers: number[] }).part_numbers;
    return ok(grants(requested));
  });
  enqueue("PUT", PART1_URL, ok({}));
  enqueue("PUT", PART2_URL, ok({}));
}

async function uploadToReadyToFinalize() {
  const view = renderUI();
  seedFreshUpload();
  await selectFileAndStart(testFile(FILE_BYTES));
  await waitFor(() => expect(screen.getByTestId("upload-all-parts-uploaded")).toBeTruthy());
  return view;
}

async function finalizeWith(name: string, reply: Reply) {
  fireEvent.change(screen.getByTestId("upload-dataset-name-input"), { target: { value: name } });
  enqueue("POST", FINALIZE_URL, reply);
  fireEvent.click(screen.getByTestId("upload-finalize-button"));
}

function seedDraft(overrides: Json = {}) {
  window.localStorage.setItem(
    DRAFT_KEY,
    JSON.stringify({
      organizationId: ORG_ID,
      projectId: PROJECT_ID,
      datasetSourceConnectionId: CONNECTION_ID,
      uploadSessionId: SESSION_ID,
      purpose: "training",
      declaredSizeBytes: 5,
      declaredSha256: HASH,
      declaredContentType: "application/json",
      fileName: "data.jsonl",
      ...overrides,
    }),
  );
}

import { M0501 } from "../components/dataset-factory/strings_0501";

const focused = () => document.activeElement?.getAttribute("data-testid");

test("F3-1 Start moves focus to the progress line, then to the all-parts status; Finalize to Finalizing..., then to Dataset created", async () => {
  renderUI();
  enqueue("POST", SESSIONS_URL, ok(session(), 201));
  enqueue("GET", PARTS_URL, ok(listing()));
  enqueue("POST", PART_URLS_URL, ok(grants([1, 2])));
  let release!: () => void;
  enqueue(
    "PUT",
    PART1_URL,
    new Promise<Plain>((r) => {
      release = () => r(ok({}));
    }),
  );
  enqueue("PUT", PART2_URL, ok({}));
  screen.getByTestId("upload-start-button").focus();
  await selectFileAndStart(testFile(FILE_BYTES));
  await waitFor(() => expect(focused()).toBe("upload-progress-text"));
  expect(screen.getByTestId("upload-progress").getAttribute("aria-busy")).toBe("true");
  release();
  await waitFor(() => expect(focused()).toBe("upload-all-parts-uploaded"));
  expect(screen.getByTestId("upload-all-parts-uploaded").getAttribute("role")).toBe("status");
  fireEvent.change(screen.getByTestId("upload-dataset-name-input"), {
    target: { value: "my-dataset" },
  });
  let finish!: () => void;
  enqueue(
    "POST",
    FINALIZE_URL,
    new Promise<Plain>((r) => {
      finish = () => r(ok(datasetBody(), 201));
    }),
  );
  fireEvent.click(screen.getByTestId("upload-finalize-button"));
  await waitFor(() => expect(focused()).toBe("upload-finalizing-text"));
  expect(screen.getByTestId("upload-finalizing-text").getAttribute("role")).toBe("status");
  finish();
  await waitFor(() => expect(focused()).toBe("upload-accepted-text"));
});

test("F3-2 a refused create, a dropped part, a finalize retry, Check status and Back each move focus to their outcome", async () => {
  // refused create -> the error line
  renderUI();
  enqueue("POST", SESSIONS_URL, fail(403, "purpose_forbidden"));
  await selectFileAndStart(testFile(FILE_BYTES));
  await waitFor(() => expect(focused()).toBe("upload-error-text"));
  cleanup();
  replies = {};
  window.localStorage.clear();
  // dropped part -> the interrupted line; Resume -> progress / all parts
  renderUI();
  enqueue("POST", SESSIONS_URL, ok(session(), 201));
  enqueue("GET", PARTS_URL, ok(listing()));
  enqueue("POST", PART_URLS_URL, ok(grants([1, 2])));
  enqueue("PUT", PART1_URL, ok({}));
  enqueue("PUT", PART2_URL, "throw");
  await selectFileAndStart(testFile(FILE_BYTES));
  await waitFor(() => expect(focused()).toBe("upload-interrupted-text"));
  enqueue("GET", PARTS_URL, ok(listing([1])));
  enqueue("POST", PART_URLS_URL, ok(grants([2])));
  enqueue("PUT", PART2_URL, ok({}));
  fireEvent.click(screen.getByTestId("upload-resume-button"));
  await waitFor(() => expect(focused()).toBe("upload-all-parts-uploaded"));
  // finalize 500 -> the retry alert; Check status -> verified
  fireEvent.change(screen.getByTestId("upload-dataset-name-input"), {
    target: { value: "my-dataset" },
  });
  enqueue("POST", FINALIZE_URL, fail(500, null));
  fireEvent.click(screen.getByTestId("upload-finalize-button"));
  await waitFor(() => expect(focused()).toBe("upload-finalize-retry-text"));
  enqueue(
    "GET",
    SESSION_URL,
    ok(session({ status: "verified", finalized_at: "2026-10-09T00:03:00+00:00" })),
  );
  fireEvent.click(screen.getByTestId("upload-check-status-button"));
  await waitFor(() => expect(focused()).toBe("upload-already-verified-text"));
  cleanup();
  replies = {};
  window.localStorage.clear();
  // malformed -> its alert; Back -> the resume banner
  await uploadToReadyToFinalize();
  await finalizeWith("my-dataset", ok({}, 201));
  await waitFor(() => expect(focused()).toBe("upload-malformed-text"));
  fireEvent.click(screen.getByTestId("upload-malformed-back-button"));
  await waitFor(() => expect(focused()).toBe("upload-resume-text"));
  // choosing the resume file -> the next step
  enqueue("GET", SESSION_URL, ok(session()));
  enqueue("GET", PARTS_URL, ok(listing([1, 2])));
  fireEvent.change(screen.getByTestId("upload-resume-file-input"), {
    target: { files: [testFile(FILE_BYTES)] },
  });
  await waitFor(() => expect(focused()).toBe("upload-all-parts-uploaded"));
});

test("F3-3 nothing moves focus before the user acts", () => {
  seedDraft();
  renderUI();
  expect(document.activeElement).toBe(document.body);
});

test("F3-4 the progress announcement is throttled: the start and each further quarter (the end is 'All parts uploaded')", async () => {
  const TEN = new Uint8Array(Array.from({ length: 10 }, (_, i) => i + 1));
  const digest = Array.from(
    new Uint8Array(await crypto.subtle.digest("SHA-256", TEN as BufferSource)),
  )
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
  const tenParts = {
    declared_size_bytes: 10,
    declared_sha256: digest,
    part_size_bytes: 1,
    part_count: 10,
  };
  renderUI();
  enqueue("POST", SESSIONS_URL, ok(session(tenParts), 201));
  enqueue("GET", PARTS_URL, ok({ part_size_bytes: 1, part_count: 10, parts: [] }));
  enqueue("POST", PART_URLS_URL, (init) => {
    const nums = (JSON.parse(String(init?.body)) as { part_numbers: number[] }).part_numbers;
    return ok({
      parts: nums.map((n) => ({
        part_number: n,
        method: "PUT",
        url: `https://storage.example/p${n}`,
        content_length: 1,
        expires_at: "2026-10-09T00:05:00+00:00",
      })),
    });
  });
  // Each part's PUT is released by hand once the screen shows the previous count, so the
  // sequence of announcements is the throttle's, not the test machine's timing.
  const releases: Array<() => void> = [];
  for (let n = 1; n <= 10; n++)
    enqueue(
      "PUT",
      `https://storage.example/p${n}`,
      new Promise<Plain>((r) => {
        releases[n] = () => r(ok({}));
      }),
    );
  const seen: string[] = [];
  let announcerRole: string | null = null;
  let announcerInBusy = false;
  const observer = new MutationObserver(() => {
    const el = document.querySelector('[data-testid="upload-progress-announce"]');
    if (el) announcerRole = el.getAttribute("role");
    if (el?.closest('[aria-busy="true"]')) announcerInBusy = true;
    const t = el?.textContent;
    if (t && seen[seen.length - 1] !== t) seen.push(t);
  });
  observer.observe(document.body, { subtree: true, childList: true, characterData: true });
  fireEvent.change(screen.getByTestId("upload-file-input"), {
    target: { files: [new File([TEN as BlobPart], "ten.jsonl", { type: "application/jsonl" })] },
  });
  fireEvent.click(screen.getByTestId("upload-start-button"));
  for (let n = 1; n <= 10; n++) {
    await waitFor(() =>
      expect(screen.getByTestId("upload-progress-text").textContent).toBe(
        `Uploaded ${n - 1} of 10 parts.`,
      ),
    );
    releases[n]!();
  }
  await waitFor(() => expect(screen.getByTestId("upload-all-parts-uploaded")).toBeTruthy());
  observer.disconnect();
  // FTF-UX07: the region stays mounted (shared announcer, at body level); it no longer says progress.
  expect(screen.getByTestId("upload-progress-announce").textContent).toBe("");
  const done = seen.map((t) => Number(/Uploaded (\d+) of 10/.exec(t)?.[1]));
  expect(announcerRole).toBe("status");
  // Not inside the aria-busy section: assistive technology may hold back a busy subtree.
  expect(announcerInBusy).toBe(false);
  expect(done.length, seen.join(" | ")).toBeLessThanOrEqual(5);
  // Start, then each further quarter of the parts (the end is "All parts uploaded", role=status).
  expect(done.slice(0, 4), seen.join(" | ")).toEqual([0, 3, 5, 8]);
  for (const d of done) expect([0, 3, 5, 8, 10]).toContain(d);
  expect(screen.getByTestId("upload-all-parts-uploaded").getAttribute("role")).toBe("status");
});

test("F3-5 no final state is a dead end: Start a new upload on accepted, verified, expired and rejected; accepted links to the dataset report", async () => {
  await uploadToReadyToFinalize();
  await finalizeWith("my-dataset", ok(datasetBody(), 201));
  await waitFor(() => expect(screen.getByTestId("upload-accepted")).toBeTruthy());
  const link = screen.getByTestId("upload-open-report") as HTMLAnchorElement;
  expect(link.textContent).toBe(M0501.openReport.en);
  expect(link.getAttribute("href")).toBe(
    `/dataset-report?organizationId=${ORG_ID}&projectId=${PROJECT_ID}&datasetId=${DATASET_ID}`,
  );
  fireEvent.click(screen.getByTestId("upload-new-button"));
  await waitFor(() => expect(focused()).toBe("upload-purpose-select"));
  expect(screen.getByTestId("upload-form")).toBeTruthy();
  for (const [status, testId] of [
    ["verified", "upload-already-verified-text"],
    ["expired", "upload-expired-text"],
    ["rejected", "upload-rejected-text"],
  ] as const) {
    cleanup();
    replies = {};
    window.localStorage.clear();
    seedDraft();
    renderUI();
    enqueue(
      "GET",
      SESSION_URL,
      ok(
        session({
          status,
          rejection_reason: status === "rejected" ? "sha256_mismatch" : null,
          finalized_at: status === "verified" ? "2026-10-09T00:03:00+00:00" : null,
        }),
      ),
    );
    fireEvent.change(screen.getByTestId("upload-resume-file-input"), {
      target: { files: [testFile(FILE_BYTES)] },
    });
    await waitFor(() => expect(screen.getByTestId(testId)).toBeTruthy());
    expect(screen.getByTestId("upload-new-button").textContent, status).toBe(M0501.newUpload.en);
    fireEvent.click(screen.getByTestId("upload-new-button"));
    await waitFor(() => expect(focused(), status).toBe("upload-purpose-select"));
  }
  // unsafe_archive on finalize is a rejection too
  cleanup();
  replies = {};
  window.localStorage.clear();
  await uploadToReadyToFinalize();
  await finalizeWith("my-dataset", fail(422, "unsafe_archive"));
  await waitFor(() => expect(screen.getByTestId("upload-rejected-text")).toBeTruthy());
  expect(screen.getByTestId("upload-new-button")).toBeTruthy();
});

test("F3-6 an unknown rejection reason names the next step in English too, the code once in <bdi>; the report link keeps Arabic", async () => {
  seedDraft();
  renderUI();
  enqueue("GET", SESSION_URL, ok(session({ status: "rejected", rejection_reason: "brand_new" })));
  fireEvent.change(screen.getByTestId("upload-resume-file-input"), {
    target: { files: [testFile(FILE_BYTES)] },
  });
  await waitFor(() => expect(screen.getByTestId("upload-rejected-text")).toBeTruthy());
  const alert = screen.getByTestId("upload-rejected-text");
  // FTF-0501-F4 (F9): the English next-step sentence itself, as a literal.
  expect(alert.textContent).toBe(
    "The upload was rejected for a reason this screen does not recognise (brand_new). Start a new upload; if this happens again, give this reference to an administrator.",
  );
  expect(alert.querySelectorAll("bdi")).toHaveLength(1);
  expect(alert.textContent!.split("brand_new")).toHaveLength(2);
  cleanup();
  replies = {};
  window.localStorage.clear();
  render(createElement(ResumableDatasetUploadUI, { ...PROPS, locale: "ar" }));
  seedFreshUpload();
  await selectFileAndStart(testFile(FILE_BYTES));
  await waitFor(() => expect(screen.getByTestId("upload-all-parts-uploaded")).toBeTruthy());
  await finalizeWith("my-dataset", ok(datasetBody(), 201));
  await waitFor(() => expect(screen.getByTestId("upload-open-report")).toBeTruthy());
  expect(screen.getByTestId("upload-open-report").getAttribute("href")).toContain("lang=ar");
});

// FTF-0501-F4 (N1): a refused start for who the user is never reads as retryable; it names the
// recovery that applies (permission, or signing in again), in English and Arabic.
import { phrase } from "../components/ui/phrases";

test("F4-1 role_not_authorized, tenant_mismatch and not_authenticated name their recovery, never 'can be retried' (en and ar)", async () => {
  const cases = [
    [403, "role_not_authorized", "recoveryPermission"],
    [403, "tenant_mismatch", "recoveryPermission"],
    [401, "not_authenticated", "recoverySignIn"],
  ] as const;
  for (const locale of ["en", "ar"] as const) {
    for (const [status, code, key] of cases) {
      cleanup();
      replies = {};
      window.localStorage.clear();
      render(createElement(ResumableDatasetUploadUI, { ...PROPS, locale }));
      enqueue("POST", SESSIONS_URL, fail(status, code));
      await selectFileAndStart(testFile(FILE_BYTES));
      await waitFor(() => expect(focused()).toBe("upload-error-text"));
      const text = screen.getByTestId("upload-error-text").textContent ?? "";
      expect(text, `${locale} ${code}`).toContain(phrase(key, locale));
      expect(text, `${locale} ${code}`).not.toMatch(/retried|إعادة المحاولة/);
    }
  }
});

test("F4-2 a rejection with no reason names the next step (en and ar)", async () => {
  for (const [locale, want] of [
    [
      "en",
      "The upload was rejected. Start a new upload; if this happens again, ask an administrator.",
    ],
    ["ar", "رُفض الرفع. ابدأ رفعًا جديدًا؛ وإن تكرر ذلك فاطلب المساعدة من مسؤول النظام."],
  ] as const) {
    cleanup();
    replies = {};
    window.localStorage.clear();
    seedDraft();
    render(createElement(ResumableDatasetUploadUI, { ...PROPS, locale }));
    enqueue("GET", SESSION_URL, ok(session({ status: "rejected", rejection_reason: null })));
    fireEvent.change(screen.getByTestId("upload-resume-file-input"), {
      target: { files: [testFile(FILE_BYTES)] },
    });
    await waitFor(() => expect(screen.getByTestId("upload-rejected-text").textContent).toBe(want));
    expect(screen.getByTestId("upload-new-button")).toBeTruthy();
  }
});

test("F4-3 the accepted status region holds only the outcome: the report link and New upload sit outside it", async () => {
  renderUI();
  seedFreshUpload();
  await selectFileAndStart(testFile(FILE_BYTES));
  await waitFor(() => expect(screen.getByTestId("upload-all-parts-uploaded")).toBeTruthy());
  await finalizeWith("my-dataset", ok(datasetBody(), 201));
  await waitFor(() => expect(screen.getByTestId("upload-open-report")).toBeTruthy());
  const statuses = Array.from(
    screen.getByTestId("upload-accepted").querySelectorAll('[role="status"]'),
  );
  expect(statuses.length).toBeGreaterThan(0);
  for (const region of statuses) {
    expect(region.querySelector("a, button")).toBeNull();
  }
  expect(screen.getByTestId("upload-accepted").closest('[role="status"]')).toBeNull();
  expect(screen.getByTestId("upload-accepted-text").closest('[role="status"]')).not.toBeNull();
});

test("F4-4 after a finalize 5xx, 'All parts uploaded' is not said again beside the retry alert", async () => {
  await uploadToReadyToFinalize();
  expect(screen.getByTestId("upload-all-parts-uploaded").getAttribute("role")).toBe("status");
  await finalizeWith("my-dataset", fail(500, null));
  await waitFor(() => expect(screen.getByTestId("upload-finalize-retry-text")).toBeTruthy());
  const allParts = screen.queryByTestId("upload-all-parts-uploaded");
  if (allParts) {
    expect(allParts.closest('[role="status"],[aria-live]:not([aria-live="off"])')).toBeNull();
  }
});
