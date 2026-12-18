// @vitest-environment jsdom
//
// FTF-0501-F1: the resumable dataset upload screen in Arabic. The harness (fixtures, fetch mock,
// flows) is copied from the certified ftf_0501_ui.spec.ts, which stays unchanged and pins the
// English text. Here: every label, button, status line and error reads in Arabic and right to
// left under locale="ar"; server data and unknown codes stay data, isolated in <bdi>; the file
// inputs have an accessible name in both languages.
import { createElement } from "react";

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";

import {
  ALLOWED_PURPOSES,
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
const OTHER_BYTES = new Uint8Array([9, 9, 9, 9, 9]);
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

// ---------------------------------------------------------------------------
// FTF-0501-F1 Arabic
// ---------------------------------------------------------------------------
import { ERRORS_0501, M0501, PURPOSES_AR } from "../components/dataset-factory/strings_0501";
import { serverFailureText } from "../components/ui/errors";

const ARABIC = /[؀-ۿ]/;

function renderAr() {
  return render(createElement(ResumableDatasetUploadUI, { ...PROPS, locale: "ar" }));
}

async function uploadToReadyAr() {
  renderAr();
  seedFreshUpload();
  await selectFileAndStart(testFile(FILE_BYTES));
  await waitFor(() => expect(screen.getByTestId("upload-all-parts-uploaded")).toBeTruthy());
}

/** Latin words outside <bdi> and outside the content-type options (MIME types are format names). */
function latinOutsideData(root: HTMLElement = screen.getByTestId("resumable-dataset-upload-ui")) {
  const clone = root.cloneNode(true) as HTMLElement;
  clone
    .querySelectorAll("bdi, [data-testid='upload-content-type-select']")
    .forEach((n) => n.remove());
  return (clone.textContent ?? "").match(/[A-Za-z]{2,}/g) ?? [];
}

test("AR-1 the form is Arabic and right to left; purposes are Arabic, values stay the codes", () => {
  renderAr();
  const root = screen.getByTestId("resumable-dataset-upload-ui");
  expect(root.getAttribute("lang")).toBe("ar");
  expect(root.getAttribute("dir")).toBe("rtl");
  expect(root.getAttribute("aria-label")).toBe(M0501.region.ar);
  expect(screen.getByLabelText(M0501.purpose.ar)).toBe(screen.getByTestId("upload-purpose-select"));
  expect(screen.getByLabelText(M0501.contentType.ar)).toBe(
    screen.getByTestId("upload-content-type-select"),
  );
  expect(screen.getByLabelText(M0501.file.ar)).toBe(screen.getByTestId("upload-file-input"));
  const options = Array.from(
    screen.getByTestId("upload-purpose-select").querySelectorAll("option"),
  ).map((o) => [o.value, o.textContent]);
  expect(options).toEqual(ALLOWED_PURPOSES.map((p) => [p, PURPOSES_AR[p]]));
  expect(screen.getByTestId("upload-start-button").textContent).toBe(M0501.start.ar);
  expect(latinOutsideData()).toEqual([]);
});

test("EN-1 English: the file inputs gain an accessible name; everything else is as certified", () => {
  renderUI();
  expect(screen.getByTestId("resumable-dataset-upload-ui").getAttribute("lang")).toBe("en");
  expect(screen.getByLabelText("File")).toBe(screen.getByTestId("upload-file-input"));
  expect(screen.getByLabelText("Purpose")).toBe(screen.getByTestId("upload-purpose-select"));
  expect(
    Array.from(screen.getByTestId("upload-purpose-select").querySelectorAll("option")).map(
      (o) => o.textContent,
    ),
  ).toEqual([...ALLOWED_PURPOSES]);
  expect(screen.getByTestId("upload-start-button").textContent).toBe("Start upload");
  cleanup();
  seedDraft();
  renderUI();
  expect(screen.getByLabelText("Original file")).toBe(
    screen.getByTestId("upload-resume-file-input"),
  );
  cleanup();
  seedDraft();
  renderAr();
  expect(screen.getByLabelText(M0501.originalFile.ar)).toBe(
    screen.getByTestId("upload-resume-file-input"),
  );
});

test("AR-2 a full upload reads in Arabic: progress, all parts, name, finalize, created; the id is data", async () => {
  await uploadToReadyAr();
  expect(screen.getByTestId("upload-all-parts-uploaded").textContent).toBe(M0501.allUploaded.ar);
  expect(screen.getByLabelText(M0501.datasetName.ar)).toBe(
    screen.getByTestId("upload-dataset-name-input"),
  );
  expect(screen.getByTestId("upload-finalize-button").textContent).toBe(M0501.finalize.ar);
  expect(latinOutsideData()).toEqual([]);
  await finalizeWith("my-dataset", ok(datasetBody(), 201));
  await waitFor(() => expect(screen.getByTestId("upload-accepted")).toBeTruthy());
  expect(screen.getByTestId("upload-accepted-text").textContent).toBe(M0501.created.ar);
  expect(screen.getByTestId("upload-accepted-dataset-id").querySelector("bdi")?.textContent).toBe(
    DATASET_ID,
  );
  expect(latinOutsideData()).toEqual([]);
});

test("AR-3 a held part PUT shows Arabic progress; a dropped connection is the Arabic interrupted line", async () => {
  renderAr();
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
  enqueue("PUT", PART2_URL, "throw");
  await selectFileAndStart(testFile(FILE_BYTES));
  const fmt = (n: number) => new Intl.NumberFormat("ar").format(n);
  await waitFor(() =>
    expect(screen.getByTestId("upload-progress-text").textContent).toBe(
      M0501.progress.ar.replace("{done}", fmt(0)).replace("{total}", fmt(2)),
    ),
  );
  release();
  await waitFor(() => expect(screen.getByTestId("upload-interrupted")).toBeTruthy());
  expect(screen.getByTestId("upload-interrupted-text").textContent).toBe(
    M0501.interrupted.ar.replace("{done}", fmt(1)).replace("{total}", fmt(2)),
  );
  expect(screen.getByTestId("upload-interrupted-reason").textContent).toBe(
    M0501.networkError.ar.replace("{reason}", M0501.unknownError.ar),
  );
  expect(screen.getByTestId("upload-resume-button").textContent).toBe(M0501.resume.ar);
  expect(latinOutsideData()).toEqual([]);
});

test("AR-4 every typed code the screen knows is shown in Arabic (finalize refusals)", async () => {
  for (const [status, code] of [
    [409, "dataset_version_conflict"],
    [409, "upload_incomplete"],
    [503, "storage_unavailable"],
    [422, "unsafe_archive"],
    [410, "upload_expired"],
    [400, "invalid_body"],
  ] as const) {
    cleanup();
    replies = {};
    window.localStorage.clear();
    await uploadToReadyAr();
    await finalizeWith("my-dataset", fail(status, code));
    await waitFor(() =>
      expect(
        screen.getAllByRole("alert").some((a) => a.textContent === ERRORS_0501[code]!.ar),
        code,
      ).toBe(true),
    );
    expect(latinOutsideData(), code).toEqual([]);
  }
});

test("AR-5 an unknown code: the Arabic retry line and the unexpected answer, the code once, as data; English unchanged", async () => {
  await uploadToReadyAr();
  await finalizeWith("my-dataset", fail(400, "brand_new_code"));
  await waitFor(() => expect(screen.getByTestId("upload-finalize-retry-text")).toBeTruthy());
  const alert = screen.getByTestId("upload-finalize-retry-text");
  // FTF-0501-F3: two sentences, the code inside the second before its full stop.
  expect(alert.textContent).toBe(
    `${M0501.requestFailed.ar.replace("{status}", new Intl.NumberFormat("ar").format(400))}. ${M0501.unexpectedAnswer.ar.replace(/\.$/, "")} (brand_new_code).`,
  );
  expect(alert.textContent!.split("brand_new_code")).toHaveLength(2);
  expect(alert.querySelector("bdi")?.textContent).toBe("brand_new_code");
  expect(latinOutsideData()).toEqual([]);
  cleanup();
  replies = {};
  window.localStorage.clear();
  await uploadToReadyToFinalize();
  await finalizeWith("my-dataset", fail(400, "brand_new_code"));
  await waitFor(() => expect(screen.getByTestId("upload-finalize-retry-text")).toBeTruthy());
  expect(screen.getByTestId("upload-finalize-retry-text").textContent).toBe(
    "request failed (400); this can be retried",
  );
});

test("AR-6 network failures in Arabic: unreachable, unknown, and an unreadable write reply never says nothing changed", async () => {
  for (const [thrown, want] of [
    [
      new TypeError("Failed to fetch"),
      M0501.networkError.ar.replace("{reason}", M0501.unreachable.ar),
    ],
    [new Error("socket hang up"), M0501.networkError.ar.replace("{reason}", M0501.unknownError.ar)],
    [new SyntaxError("Unexpected token '<'"), M0501.unreadableWrite.ar],
  ] as const) {
    cleanup();
    replies = {};
    window.localStorage.clear();
    await uploadToReadyAr();
    await finalizeWith("my-dataset", () => {
      throw thrown;
    });
    await waitFor(() => expect(screen.getByTestId("upload-finalize-retry-text")).toBeTruthy());
    const text = screen.getByTestId("upload-finalize-retry-text").textContent!;
    expect(text, thrown.name).toBe(want);
    expect(text).not.toContain("لم يتم تغيير");
  }
});

test("EN-2 English network failures are the certified text, the raw reason as before", async () => {
  await uploadToReadyToFinalize();
  await finalizeWith("my-dataset", () => {
    throw new TypeError("Failed to fetch");
  });
  await waitFor(() => expect(screen.getByTestId("upload-finalize-retry-text")).toBeTruthy());
  expect(screen.getByTestId("upload-finalize-retry-text").textContent).toBe(
    // FTF-0501-F3: English names the cause, never the browser's raw text.
    "network error: could not reach the server",
  );
});

test("AR-7 the catalogue is complete: every message and code has Arabic, with the same placeholders", () => {
  const holes = (s: string) => (s.match(/\{\w+\}/g) ?? []).sort();
  for (const [k, m] of [...Object.entries(M0501), ...Object.entries(ERRORS_0501)]) {
    expect(ARABIC.test(m.ar), k).toBe(true);
    expect(holes(m.ar), k).toEqual(holes(m.en));
  }
  for (const p of ALLOWED_PURPOSES) expect(ARABIC.test(PURPOSES_AR[p] ?? ""), p).toBe(true);
});

// ---------------------------------------------------------------------------
// Pre-review r1: every remaining Arabic state pinned
// ---------------------------------------------------------------------------

async function resumeArWith(reply: Reply, bytes = FILE_BYTES) {
  seedDraft();
  renderAr();
  enqueue("GET", SESSION_URL, reply);
  fireEvent.change(screen.getByTestId("upload-resume-file-input"), {
    target: { files: [testFile(bytes)] },
  });
}

test("AR-8 rejected: a known reason is its Arabic text; an unknown one says rejected and the unexpected answer, the code once in <bdi>; none says rejected", async () => {
  await resumeArWith(ok(session({ status: "rejected", rejection_reason: "sha256_mismatch" })));
  await waitFor(() => expect(screen.getByTestId("upload-rejected-text")).toBeTruthy());
  expect(screen.getByTestId("upload-rejected-text").textContent).toBe(
    ERRORS_0501.sha256_mismatch!.ar,
  );
  cleanup();
  replies = {};
  window.localStorage.clear();
  await resumeArWith(ok(session({ status: "rejected", rejection_reason: "brand_new_reason" })));
  await waitFor(() => expect(screen.getByTestId("upload-rejected-text")).toBeTruthy());
  const alert = screen.getByTestId("upload-rejected-text");
  // FTF-0501-F3: the next step, with the code once as the reference.
  expect(alert.textContent).toBe(M0501.rejectedUnknown.ar.replace("{code}", "brand_new_reason"));
  expect(alert.querySelector("bdi")?.textContent).toBe("brand_new_reason");
  expect(latinOutsideData()).toEqual([]);
  cleanup();
  replies = {};
  window.localStorage.clear();
  await resumeArWith(ok(session({ status: "rejected", rejection_reason: null })));
  await waitFor(() => expect(screen.getByTestId("upload-rejected-text")).toBeTruthy());
  // FTF-0501-F4: no reason still names the next step (was the bare "rejected", the defect).
  expect(screen.getByTestId("upload-rejected-text").textContent).toBe(
    "رُفض الرفع. ابدأ رفعًا جديدًا؛ وإن تكرر ذلك فاطلب المساعدة من مسؤول النظام.",
  );
});

test("AR-9 already verified, and a resume read that fails, read in Arabic", async () => {
  await resumeArWith(
    ok(session({ status: "verified", finalized_at: "2026-10-09T00:03:00+00:00" })),
  );
  await waitFor(() => expect(screen.getByTestId("upload-already-verified-text")).toBeTruthy());
  expect(screen.getByTestId("upload-already-verified-text").textContent).toBe(
    M0501.alreadyVerified.ar,
  );
  cleanup();
  replies = {};
  window.localStorage.clear();
  await resumeArWith(fail(404, null));
  await waitFor(() => expect(screen.getByTestId("upload-resume-error")).toBeTruthy());
  expect(screen.getByTestId("upload-resume-error").textContent).toBe(
    M0501.requestFailed.ar.replace("{status}", new Intl.NumberFormat("ar").format(404)),
  );
  expect(latinOutsideData()).toEqual([]);
  // FTF-LOOP-2-T-W2: a 5xx with no code is the shared Arabic server text.
  cleanup();
  replies = {};
  window.localStorage.clear();
  await resumeArWith(fail(500, null));
  await waitFor(() => expect(screen.getByTestId("upload-resume-error")).toBeTruthy());
  expect(screen.getByTestId("upload-resume-error").textContent).toBe(
    serverFailureText(500, null, "ar"),
  );
  expect(latinOutsideData()).toEqual([]);
});

test("AR-10 the file mismatch on resume is Arabic", async () => {
  seedDraft();
  renderAr();
  fireEvent.change(screen.getByTestId("upload-resume-file-input"), {
    target: { files: [testFile(OTHER_BYTES)] },
  });
  await waitFor(() => expect(screen.getByTestId("upload-resume-error")).toBeTruthy());
  expect(screen.getByTestId("upload-resume-error").textContent).toBe(M0501.fileMismatch.ar);
});

test("AR-11 a refused part PUT is the Arabic part-failed line", async () => {
  renderAr();
  enqueue("POST", SESSIONS_URL, ok(session(), 201));
  enqueue("GET", PARTS_URL, ok(listing()));
  enqueue("POST", PART_URLS_URL, ok(grants([1, 2])));
  enqueue("PUT", PART1_URL, ok({}));
  enqueue("PUT", PART2_URL, { status: 403, body: {} });
  await selectFileAndStart(testFile(FILE_BYTES));
  await waitFor(() => expect(screen.getByTestId("upload-interrupted")).toBeTruthy());
  const fmt = (n: number) => new Intl.NumberFormat("ar").format(n);
  expect(screen.getByTestId("upload-interrupted-reason").textContent).toBe(
    M0501.partFailed.ar.replace("{part}", fmt(2)).replace("{status}", fmt(403)),
  );
  expect(latinOutsideData()).toEqual([]);
});

test("AR-12 malformed: the alert, Check status and Back are Arabic; Finalizing is Arabic", async () => {
  await uploadToReadyAr();
  let release!: () => void;
  fireEvent.change(screen.getByTestId("upload-dataset-name-input"), {
    target: { value: "my-dataset" },
  });
  enqueue(
    "POST",
    FINALIZE_URL,
    new Promise<Plain>((r) => {
      release = () => r(ok({}, 201));
    }),
  );
  fireEvent.click(screen.getByTestId("upload-finalize-button"));
  await waitFor(() => expect(screen.getByTestId("upload-finalizing-text")).toBeTruthy());
  expect(screen.getByTestId("upload-finalizing-text").textContent).toBe(M0501.finalizing.ar);
  release();
  await waitFor(() => expect(screen.getByTestId("upload-malformed-text")).toBeTruthy());
  expect(screen.getByTestId("upload-malformed-text").textContent).toBe(M0501.malformed.ar);
  expect(screen.getByTestId("upload-check-status-button").textContent).toBe(M0501.checkStatus.ar);
  expect(screen.getByTestId("upload-malformed-back-button").textContent).toBe(M0501.back.ar);
  expect(latinOutsideData()).toEqual([]);
});

test("AR-13 progress before the part count is known reads in Arabic with a question mark", async () => {
  renderAr();
  enqueue("POST", SESSIONS_URL, new Promise<Plain>(() => undefined));
  await selectFileAndStart(testFile(FILE_BYTES));
  await waitFor(() => expect(screen.getByTestId("upload-progress-text")).toBeTruthy());
  expect(screen.getByTestId("upload-progress-text").textContent).toBe(
    M0501.progress.ar
      .replace("{done}", new Intl.NumberFormat("ar").format(0))
      .replace("{total}", "?"),
  );
});

test("EN-3 the certified English text of every code and message is unchanged", () => {
  // The certified FTF-0501 literals (resumable_dataset_upload_ui.tsx before FTF-0501-F1).
  expect(ERRORS_0501.upload_session_not_open!.en).toBe("This upload session is no longer open.");
  expect(ERRORS_0501.dataset_version_conflict!.en).toBe(
    "A dataset with this name and version already exists; choose another name. The upload is kept.",
  );
  expect(ERRORS_0501.storage_not_configured!.en).toBe(
    "Storage is not configured; this upload can be retried once it is.",
  );
  expect(M0501.malformed.en).toBe(
    "The server's reply could not be verified against what was requested, so it was not used.",
  );
  expect(M0501.interrupted.en).toBe(
    "Upload interrupted after {done} of {total} parts. The session is still open; resuming only re-uploads the parts storage does not already have.",
  );
  expect(M0501.alreadyVerified.en).toBe(
    "This upload session was already finalized and verified; its Dataset exists. Nothing more to upload.",
  );
});
