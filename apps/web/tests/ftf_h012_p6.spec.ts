// @vitest-environment jsdom
//
// FTF-H012-P6 -- the ingestion panel on the source screen (real component, mocked fetch): start
// (validation, the retry key), the panel driving the import through the run route to `completed`
// (never before `not_before`), pause and continue, watching an import it does not drive, cancel
// with a confirm step and the typed 409, a step another tab holds, failed and blocked reasons in
// words, every refusal typed, both languages. The real API proof is
// tests/integration/test_ftf_h012_p6_ingestion_panel.py.
import { createElement } from "react";

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, test, vi } from "vitest";

import {
  DatasetSourceIngestionPanel,
  ingestionsUrl,
  stateText,
  type IngestionView,
} from "../components/dataset-factory/dataset_source_ingestion_panel_ui";
import {
  DatasetSourceSelectorPurposeAuthorizationUi,
  datasetSourceConnectionsUrl,
} from "../components/dataset-factory/dataset_source_selector_purpose_authorization_ui";
import { INGESTION_CODES, MH012P6, codeText } from "../components/dataset-factory/strings_h012_p6";
import { phrase } from "../components/ui/phrases";

const API = "https://api.example";
const ORG = "11111111-1111-1111-1111-111111111111";
const PROJ = "22222222-2222-2222-2222-222222222222";
const CONN = "33333333-3333-3333-3333-333333333333";
const BASE = ingestionsUrl(API, ORG, PROJ, CONN);
const ING = "44444444-4444-4444-4444-444444444444";
const ARABIC = /[؀-ۿ]/;

function view(over: Partial<IngestionView> = {}): IngestionView {
  return {
    id: ING,
    dataset_source_connection_id: CONN,
    source_type: "s3",
    purpose: "training",
    dataset_name: "tickets",
    status: "capturing",
    failure_code: null,
    last_error: null,
    snapshot_object_count: 3,
    snapshot_source_bytes: 1200,
    parts_stored: 0,
    extract_bytes_written: 0,
    stalled_steps: 0,
    not_before: null,
    cancel_requested: false,
    duplicates_dropped: 0,
    dataset_id: null,
    dataset_version: null,
    created_at: "2026-12-09T10:00:00+00:00",
    completed_at: null,
    ...over,
  };
}

interface Call {
  url: string;
  method: string;
  headers: Record<string, string>;
  body: unknown;
  at: number;
}

type Reply = { status: number; body: unknown } | { status: number; notJson: true } | "reject";

function server(routes: {
  list?: () => Reply;
  create?: (body: unknown) => Reply;
  read?: () => Reply;
  run?: (n: number) => Reply;
  cancel?: () => Reply;
}) {
  const calls: Call[] = [];
  let runs = 0;
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    const body = init?.body ? JSON.parse(init.body as string) : undefined;
    calls.push({
      url,
      method,
      headers: (init?.headers ?? {}) as Record<string, string>,
      body,
      at: Date.now(),
    });
    let reply: Reply | undefined;
    if (url === `${BASE}?limit=50` && method === "GET") reply = routes.list?.();
    else if (url === BASE && method === "POST") reply = routes.create?.(body);
    else if (url === `${BASE}/${ING}` && method === "GET") reply = routes.read?.();
    else if (url === `${BASE}/${ING}/run` && method === "POST") reply = routes.run?.(runs++);
    else if (url === `${BASE}/${ING}/cancel` && method === "POST") reply = routes.cancel?.();
    if (!reply) reply = { status: 200, body: { items: [] } };
    if (reply === "reject") throw new TypeError("Failed to fetch");
    const answer = reply;
    const { status } = answer;
    return {
      ok: status >= 200 && status < 300,
      status,
      json: async () => {
        if ("notJson" in answer) throw new SyntaxError("Unexpected token < in JSON");
        return answer.body;
      },
    };
  });
  vi.stubGlobal("fetch", fetchMock);
  return { calls };
}

function mount(locale: "en" | "ar" = "en", purposes = ["training"], stepGapMs = 5) {
  render(
    createElement(DatasetSourceIngestionPanel, {
      apiBaseUrl: API,
      organizationId: ORG,
      projectId: PROJ,
      connectionId: CONN,
      allowedPurposes: purposes,
      locale,
      stepGapMs,
      pollMs: 20,
    }),
  );
}

const byId = (id: string) => screen.getByTestId(id) as HTMLInputElement;
const runs = (calls: Call[]) => calls.filter((c) => c.url.endsWith("/run"));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const MALFORMED: [string, Reply][] = [
  ["{}", { status: 200, body: {} }],
  ["an unknown status", { status: 200, body: { ...view(), status: "x" } }],
  ["not JSON", { status: 200, notJson: true }],
];

async function startImport(name = "tickets") {
  await waitFor(() => expect(screen.getByTestId("ingestion-list-empty")).toBeTruthy());
  fireEvent.change(byId("ingestion-dataset-name"), { target: { value: name } });
  fireEvent.click(byId("ingestion-start"));
}

describe("start", () => {
  test("the name is sent trimmed; a name over the API's limit is refused here, nothing sent", async () => {
    const { calls } = server({
      list: () => ({ status: 200, body: { items: [] } }),
      create: () => ({ status: 201, body: view({ status: "completed", dataset_id: "d" }) }),
    });
    mount();
    await waitFor(() => expect(screen.getByTestId("ingestion-list-empty")).toBeTruthy());
    fireEvent.change(byId("ingestion-dataset-name"), { target: { value: "x".repeat(201) } });
    fireEvent.click(byId("ingestion-start"));
    await waitFor(() =>
      expect(document.body.textContent).toContain("Dataset name must be at most 200 characters."),
    );
    expect(calls.filter((c) => c.method === "POST")).toHaveLength(0);
    fireEvent.change(byId("ingestion-dataset-name"), { target: { value: "  tickets " } });
    fireEvent.click(byId("ingestion-start"));
    await waitFor(() => expect(calls.filter((c) => c.method === "POST")).toHaveLength(1));
    expect(calls.find((c) => c.method === "POST")!.body).toEqual({
      purpose: "training",
      dataset_name: "tickets",
    });
  });

  test("a name and a purpose are required; nothing is sent until both are given", async () => {
    const { calls } = server({ list: () => ({ status: 200, body: { items: [] } }) });
    mount("en", ["training", "validation"]);
    await waitFor(() => expect(screen.getByTestId("ingestion-list-empty")).toBeTruthy());
    fireEvent.click(byId("ingestion-start"));
    await waitFor(() =>
      expect(document.getElementById("ingestion-dataset-name-error")?.textContent).toBe(
        "Enter the Dataset name.",
      ),
    );
    expect(document.getElementById("ingestion-purpose-error")?.textContent).toBe(
      "Enter the Purpose.",
    );
    expect(calls.some((c) => c.method === "POST")).toBe(false);
  });

  test("the start POSTs exactly the API's body with a retry key; a retry after a lost answer reuses it", async () => {
    let attempt = 0;
    const { calls } = server({
      list: () => ({ status: 200, body: { items: [] } }),
      create: () =>
        attempt++ === 0
          ? "reject"
          : {
              status: 201,
              body: view({ status: "completed", dataset_id: "d", dataset_version: 1 }),
            },
    });
    mount();
    await startImport("support tickets");
    await waitFor(() => expect(screen.getByTestId("ingestion-message").textContent).toBeTruthy());
    fireEvent.click(byId("ingestion-start"));
    await waitFor(() =>
      expect(screen.getByTestId("ingestion-state").textContent).toBe("Completed"),
    );
    const posts = calls.filter((c) => c.url === BASE && c.method === "POST");
    expect(posts).toHaveLength(2);
    for (const post of posts) {
      expect(post.body).toEqual({ purpose: "training", dataset_name: "support tickets" });
    }
    expect(posts[0]!.headers["Idempotency-Key"]).toBeTruthy();
    expect(posts[1]!.headers["Idempotency-Key"]).toBe(posts[0]!.headers["Idempotency-Key"]);
  });

  for (const [status, detail, en] of [
    [
      403,
      "purpose_not_granted",
      "This source is not approved for that purpose. Choose one of its approved purposes.",
    ],
    [
      409,
      "not_an_ingestion_source",
      "A direct-upload connection is not imported from; upload files to it instead.",
    ],
    [
      422,
      "source_config_invalid",
      "The source settings are not valid for this source type. Create the source again with corrected settings.",
    ],
    [
      403,
      "role_not_authorized",
      "You do not have permission for this action. Ask an administrator for access.",
    ],
  ] as const) {
    test(`a start refused ${status} ${detail} is shown as a sentence`, async () => {
      server({
        list: () => ({ status: 200, body: { items: [] } }),
        create: () => ({ status, body: { detail } }),
      });
      mount();
      await startImport();
      await waitFor(() => expect(screen.getByTestId("ingestion-message").textContent).toBe(en));
    });
  }
});

describe("drive", () => {
  test("the panel runs steps through the run route until completed, then links the dataset version", async () => {
    const { calls } = server({
      list: () => ({ status: 200, body: { items: [] } }),
      create: () => ({ status: 201, body: view() }),
      run: (n) =>
        n < 2
          ? {
              status: 200,
              body: view({ parts_stored: n + 1, extract_bytes_written: (n + 1) * 100 }),
            }
          : {
              status: 200,
              body: view({
                status: "completed",
                parts_stored: 3,
                extract_bytes_written: 300,
                dataset_id: "55555555-5555-5555-5555-555555555555",
                dataset_version: 2,
              }),
            },
    });
    mount();
    await startImport();
    await waitFor(() =>
      expect(screen.getByTestId("ingestion-state").textContent).toBe("Completed"),
    );
    expect(runs(calls)).toHaveLength(3);
    expect(byId("ingestion-parts").textContent).toBe("3");
    expect(byId("ingestion-bytes").textContent).toBe("300");
    const link = screen.getByTestId("ingestion-open-dataset") as HTMLAnchorElement;
    expect(link.textContent).toBe("Open dataset version 2");
    expect(link.getAttribute("href")).toBe(
      `/dataset-mapping?organizationId=${ORG}&projectId=${PROJ}&datasetId=55555555-5555-5555-5555-555555555555&lang=en`,
    );
    expect(byId("ingestion-last-updated").textContent).toMatch(/UTC$/);
    // Finished: no more steps.
    await new Promise((r) => setTimeout(r, 50));
    expect(runs(calls)).toHaveLength(3);
  });

  test("never runs a step before the source's not_before", async () => {
    const notBefore = new Date(Date.now() + 300).toISOString();
    const { calls } = server({
      list: () => ({ status: 200, body: { items: [] } }),
      create: () => ({ status: 201, body: view() }),
      run: (n) =>
        n === 0
          ? {
              status: 200,
              body: view({
                status: "blocked",
                last_error: "source_rate_limited",
                not_before: notBefore,
              }),
            }
          : {
              status: 200,
              body: view({ status: "completed", dataset_id: "d", dataset_version: 1 }),
            },
    });
    mount();
    await startImport();
    await waitFor(() =>
      expect(screen.getByTestId("ingestion-state").textContent).toMatch(/^Waiting until /),
    );
    await waitFor(
      () => expect(screen.getByTestId("ingestion-state").textContent).toBe("Completed"),
      {
        timeout: 3000,
      },
    );
    const second = runs(calls)[1]!;
    expect(second.at).toBeGreaterThanOrEqual(Date.parse(notBefore));
  });

  test("pause stops the steps; continue resumes them", async () => {
    let n = 0;
    const { calls } = server({
      list: () => ({ status: 200, body: { items: [] } }),
      create: () => ({ status: 201, body: view() }),
      run: () => ({ status: 200, body: view({ parts_stored: ++n }) }),
    });
    mount();
    await startImport();
    await waitFor(() => expect(runs(calls).length).toBeGreaterThan(0));
    fireEvent.click(byId("ingestion-pause"));
    const paused = runs(calls).length;
    await new Promise((r) => setTimeout(r, 60));
    expect(runs(calls).length).toBeLessThanOrEqual(paused + 1);
    expect(screen.getByTestId("ingestion-paused").textContent).toBe(
      "Paused. Nothing is read until you continue.",
    );
    const before = runs(calls).length;
    fireEvent.click(byId("ingestion-continue"));
    await waitFor(() => expect(runs(calls).length).toBeGreaterThan(before));
    fireEvent.click(byId("ingestion-pause"));
  });

  test("a step another tab holds (409 ingestion_in_progress) is said in words; the panel re-reads and goes on", async () => {
    const { calls } = server({
      list: () => ({ status: 200, body: { items: [] } }),
      create: () => ({ status: 201, body: view() }),
      read: () => ({ status: 200, body: view({ parts_stored: 1 }) }),
      run: (n) =>
        n === 0
          ? { status: 409, body: { detail: "ingestion_in_progress" } }
          : {
              status: 200,
              body: view({ status: "completed", dataset_id: "d", dataset_version: 1 }),
            },
    });
    mount("en", ["training"], 300);
    await startImport();
    // Said while the other step runs (the gap is long enough to read it) ...
    await waitFor(() =>
      expect(screen.getByTestId("ingestion-message").textContent).toBe(
        "Another step of this import is running elsewhere; this page will check again.",
      ),
    );
    await waitFor(
      () => expect(screen.getByTestId("ingestion-state").textContent).toBe("Completed"),
      { timeout: 3000 },
    );
    // ... and gone once this panel's own step has gone through: never a stale message.
    expect(screen.queryByTestId("ingestion-message")).toBeNull();
    expect(calls.some((c) => c.url === `${BASE}/${ING}` && c.method === "GET")).toBe(true);
  });

  for (const [status, detail, en] of [
    [404, "not_found", "The source or import could not be found."],
    [503, "storage_not_configured", "Dataset storage is not configured for this deployment."],
    [
      403,
      "role_not_authorized",
      "You do not have permission for this action. Ask an administrator for access.",
    ],
  ] as const) {
    test(`a step refused ${status} ${detail} is said in words and the panel stops`, async () => {
      const { calls } = server({
        list: () => ({ status: 200, body: { items: [] } }),
        create: () => ({ status: 201, body: view() }),
        run: () => ({ status, body: { detail } }),
      });
      mount();
      await startImport();
      await waitFor(() => expect(screen.getByTestId("ingestion-message").textContent).toBe(en));
      await new Promise((r) => setTimeout(r, 40));
      expect(runs(calls)).toHaveLength(1);
      expect(screen.getByTestId("ingestion-continue")).toBeTruthy();
    });
  }

  test("a failed run shows the typed reason and stops", async () => {
    const { calls } = server({
      list: () => ({ status: 200, body: { items: [] } }),
      create: () => ({ status: 201, body: view() }),
      run: () => ({
        status: 200,
        body: view({ status: "failed", failure_code: "source_changed" }),
      }),
    });
    mount("ar");
    await waitFor(() => expect(screen.getByTestId("ingestion-list-empty")).toBeTruthy());
    fireEvent.change(byId("ingestion-dataset-name"), { target: { value: "x" } });
    fireEvent.click(byId("ingestion-start"));
    await waitFor(() =>
      expect(screen.getByTestId("ingestion-state").textContent).toBe(
        "فشل — تغير المصدر أثناء الاستيراد؛ ابدأ استيرادًا جديدًا.",
      ),
    );
    await new Promise((r) => setTimeout(r, 40));
    expect(runs(calls)).toHaveLength(1);
    expect(screen.queryByTestId("ingestion-cancel")).toBeNull();
  });

  for (const [label, reply] of MALFORMED) {
    test(`a step answered 200 with ${label} is said, the steps stop, no further run is sent`, async () => {
      const { calls } = server({
        list: () => ({ status: 200, body: { items: [] } }),
        create: () => ({ status: 201, body: view() }),
        run: () => reply,
      });
      mount();
      await startImport();
      await waitFor(() =>
        expect(screen.getByTestId("ingestion-message").textContent).toBe(
          phrase("responseMalformedRetryable", "en"),
        ),
      );
      await new Promise((r) => setTimeout(r, 100)); // twenty step gaps
      expect(runs(calls)).toHaveLength(1);
      expect(screen.getByTestId("ingestion-continue")).toBeTruthy();
      expect(screen.getByTestId("ingestion-state").textContent).toBe("In progress");
    });

    test(`a start answered 201 with ${label} is said; no import is shown and no step is sent`, async () => {
      const { calls } = server({
        list: () => ({ status: 200, body: { items: [] } }),
        create: () => ({ ...(reply as object), status: 201 }) as Reply,
      });
      mount();
      await startImport();
      await waitFor(() =>
        expect(screen.getByTestId("ingestion-message").textContent).toBe(
          phrase("responseMalformedRetryable", "en"),
        ),
      );
      await new Promise((r) => setTimeout(r, 100));
      expect(runs(calls)).toHaveLength(0);
      expect(screen.queryByTestId("ingestion-detail")).toBeNull();
    });

    test(`a list answered 200 with ${label} items is said as a retryable error`, async () => {
      server({
        list: () =>
          typeof reply === "object" && "notJson" in reply
            ? reply
            : { status: 200, body: { items: [(reply as { body: unknown }).body] } },
      });
      mount();
      await waitFor(() =>
        expect(screen.getByTestId("ingestion-list-error").textContent).toBe(
          phrase("responseMalformedRetryable", "en"),
        ),
      );
    });
  }

  test("no console call carries the request body or the import's name", async () => {
    const seen: string[] = [];
    for (const method of ["log", "info", "warn", "error", "debug", "trace"] as const) {
      vi.spyOn(console, method).mockImplementation((...args: unknown[]) => {
        seen.push(args.map((a) => (typeof a === "string" ? a : JSON.stringify(a))).join(" "));
      });
    }
    const { calls } = server({
      list: () => ({ status: 200, body: { items: [] } }),
      create: () => ({ status: 201, body: view({ dataset_name: "secret-tickets-77" }) }),
      run: () => ({
        status: 200,
        body: view({
          dataset_name: "secret-tickets-77",
          status: "completed",
          dataset_id: "d",
          dataset_version: 1,
        }),
      }),
    });
    mount();
    await startImport("secret-tickets-77");
    await waitFor(() =>
      expect(screen.getByTestId("ingestion-state").textContent).toBe("Completed"),
    );
    const sent = JSON.stringify(calls.find((c) => c.method === "POST" && c.url === BASE)!.body);
    const all = seen.join("\n");
    expect(all).not.toContain(sent);
    expect(all).not.toContain("secret-tickets-77");
  });

  test("a transient block with no time from the source is retried only by Continue, never on a timer", async () => {
    const { calls } = server({
      list: () => ({ status: 200, body: { items: [] } }),
      create: () => ({ status: 201, body: view() }),
      read: () => ({
        status: 200,
        body: view({ status: "blocked", last_error: "source_unavailable" }),
      }),
      run: () => ({
        status: 200,
        body: view({ status: "blocked", last_error: "source_unavailable", stalled_steps: 1 }),
      }),
    });
    mount();
    await startImport();
    await waitFor(() =>
      expect(screen.getByTestId("ingestion-message").textContent).toBe(
        "The import stopped because the source could not be read. Choose Continue import to try again.",
      ),
    );
    expect(screen.getByTestId("ingestion-state").textContent).toBe(
      `Blocked — ${codeText("source_unavailable", "en")}`,
    );
    // 40 step gaps later: still the one step (a tight loop would have made dozens).
    await new Promise((r) => setTimeout(r, 200));
    expect(runs(calls)).toHaveLength(1);
    fireEvent.click(byId("ingestion-continue"));
    await waitFor(() => expect(runs(calls)).toHaveLength(2));
    await new Promise((r) => setTimeout(r, 200));
    expect(runs(calls)).toHaveLength(2);
    expect(screen.getByTestId("ingestion-continue")).toBeTruthy();
  });

  test("a source that names a time is retried at that time and no sooner, each time (bounded call rate)", async () => {
    const waits: number[] = [];
    const { calls } = server({
      list: () => ({ status: 200, body: { items: [] } }),
      create: () => ({ status: 201, body: view() }),
      run: (n) => {
        if (n >= 2) {
          return {
            status: 200,
            body: view({ status: "completed", dataset_id: "d", dataset_version: 1 }),
          };
        }
        const at = Date.now() + 150;
        waits.push(at);
        return {
          status: 200,
          body: view({
            status: "blocked",
            last_error: "source_rate_limited",
            not_before: new Date(at).toISOString(),
          }),
        };
      },
    });
    mount();
    await startImport();
    await waitFor(
      () => expect(screen.getByTestId("ingestion-state").textContent).toBe("Completed"),
      { timeout: 3000 },
    );
    const at = runs(calls).map((c) => c.at);
    expect(at).toHaveLength(3);
    expect(at[1]!).toBeGreaterThanOrEqual(waits[0]!);
    expect(at[2]!).toBeGreaterThanOrEqual(waits[1]!);
  });
});

describe("watch and cancel", () => {
  test("an unfinished import the panel is not driving is re-read on its interval", async () => {
    let reads = 0;
    const { calls } = server({
      list: () => ({
        status: 200,
        body: { items: [view({ status: "blocked", last_error: "source_unavailable" })] },
      }),
      read: () => {
        reads += 1;
        return {
          status: 200,
          body: view({ status: "blocked", last_error: "source_unavailable", parts_stored: reads }),
        };
      },
    });
    mount();
    await waitFor(() => expect(screen.getByTestId(`ingestion-item-${ING}`)).toBeTruthy());
    expect(screen.getByTestId(`ingestion-item-state-${ING}`).textContent).toBe(
      "Blocked — The source is not reachable right now; continue the import later.",
    );
    fireEvent.click(byId(`ingestion-item-${ING}`));
    await waitFor(() => expect(reads).toBeGreaterThanOrEqual(2));
    expect(runs(calls)).toHaveLength(0);
    expect(screen.getByTestId("ingestion-paused")).toBeTruthy();
  });

  test("while the cancel decision is open the panel does not re-read (the screen stays still)", async () => {
    let reads = 0;
    server({
      list: () => ({ status: 200, body: { items: [view()] } }),
      read: () => {
        reads += 1;
        return { status: 200, body: view() };
      },
    });
    mount();
    await waitFor(() => expect(screen.getByTestId(`ingestion-item-${ING}`)).toBeTruthy());
    fireEvent.click(byId(`ingestion-item-${ING}`));
    fireEvent.click(byId("ingestion-cancel"));
    const before = reads;
    await new Promise((r) => setTimeout(r, 80));
    expect(reads).toBe(before);
    fireEvent.click(byId("ingestion-cancel-keep"));
    await waitFor(() => expect(reads).toBeGreaterThan(before));
  });

  test("cancel asks first; Keep importing sends nothing; the confirmed cancel ends it", async () => {
    const { calls } = server({
      list: () => ({ status: 200, body: { items: [view()] } }),
      read: () => ({ status: 200, body: view() }),
      cancel: () => ({ status: 200, body: view({ status: "cancelled", cancel_requested: true }) }),
    });
    mount();
    await waitFor(() => expect(screen.getByTestId(`ingestion-item-${ING}`)).toBeTruthy());
    fireEvent.click(byId(`ingestion-item-${ING}`));
    fireEvent.click(byId("ingestion-cancel"));
    expect(screen.getByTestId("ingestion-cancel-confirm").textContent).toContain(
      "Everything read so far is discarded and no dataset version is created.",
    );
    fireEvent.click(byId("ingestion-cancel-keep"));
    expect(calls.some((c) => c.url.endsWith("/cancel"))).toBe(false);
    fireEvent.click(byId("ingestion-cancel"));
    fireEvent.click(byId("ingestion-cancel-confirm-button"));
    await waitFor(() =>
      expect(screen.getByTestId("ingestion-state").textContent).toBe("Cancelled"),
    );
    expect(calls.filter((c) => c.url.endsWith("/cancel"))).toHaveLength(1);
  });

  for (const locale of ["en", "ar"] as const) {
    test(`${locale}: a cancel of an import that already finished shows the typed 409 as text`, async () => {
      server({
        list: () => ({ status: 200, body: { items: [view()] } }),
        read: () => ({
          status: 200,
          body: view({ status: "completed", dataset_id: "d", dataset_version: 1 }),
        }),
        cancel: () => ({ status: 409, body: { detail: "ingestion_not_cancellable" } }),
      });
      mount(locale);
      await waitFor(() => expect(screen.getByTestId(`ingestion-item-${ING}`)).toBeTruthy());
      fireEvent.click(byId(`ingestion-item-${ING}`));
      fireEvent.click(byId("ingestion-cancel"));
      fireEvent.click(byId("ingestion-cancel-confirm-button"));
      await waitFor(() =>
        expect(screen.getByTestId("ingestion-message").textContent).toBe(
          codeText("ingestion_not_cancellable", locale),
        ),
      );
      await waitFor(() =>
        expect(screen.getByTestId("ingestion-state").textContent).toBe(
          locale === "ar" ? "مكتمل" : "Completed",
        ),
      );
    });
  }

  test("a cancel answered 200 with something that is not an import is said, and the API re-read", async () => {
    const { calls } = server({
      list: () => ({ status: 200, body: { items: [view()] } }),
      read: () => ({ status: 200, body: view({ status: "cancelled", cancel_requested: true }) }),
      cancel: () => ({ status: 200, body: {} }),
    });
    mount();
    await waitFor(() => expect(screen.getByTestId(`ingestion-item-${ING}`)).toBeTruthy());
    fireEvent.click(byId(`ingestion-item-${ING}`));
    fireEvent.click(byId("ingestion-cancel"));
    fireEvent.click(byId("ingestion-cancel-confirm-button"));
    await waitFor(() =>
      expect(screen.getByTestId("ingestion-message").textContent).toBe(
        phrase("responseMalformedRetryable", "en"),
      ),
    );
    await waitFor(() =>
      expect(screen.getByTestId("ingestion-state").textContent).toBe("Cancelled"),
    );
    expect(calls.some((c) => c.url === `${BASE}/${ING}` && c.method === "GET")).toBe(true);
  });

  test("a re-read answered 200 with something that is not an import is said, never silent", async () => {
    server({
      list: () => ({ status: 200, body: { items: [view()] } }),
      read: () => ({ status: 200, body: { status: "x" } }),
    });
    mount();
    await waitFor(() => expect(screen.getByTestId(`ingestion-item-${ING}`)).toBeTruthy());
    fireEvent.click(byId(`ingestion-item-${ING}`));
    await waitFor(() =>
      expect(screen.getByTestId("ingestion-message").textContent).toBe(
        phrase("responseMalformedRetryable", "en"),
      ),
    );
    expect(screen.getByTestId("ingestion-state").textContent).toBe("In progress");
  });

  for (const status of [403, 404]) {
    test(`a re-read refused ${status} is said once and the watch stops asking`, async () => {
      let reads = 0;
      server({
        list: () => ({ status: 200, body: { items: [view()] } }),
        read: () => {
          reads += 1;
          return { status, body: { detail: status === 404 ? "not_found" : "role_not_authorized" } };
        },
      });
      mount();
      await waitFor(() => expect(screen.getByTestId(`ingestion-item-${ING}`)).toBeTruthy());
      fireEvent.click(byId(`ingestion-item-${ING}`));
      await waitFor(() => expect(reads).toBe(1));
      expect(screen.getByTestId("ingestion-message").textContent).not.toBe("");
      await new Promise((r) => setTimeout(r, 120)); // six intervals
      expect(reads).toBe(1);
    });
  }

  test("no step runs while the cancel decision is open; Keep importing lets the steps go on", async () => {
    let n = 0;
    const { calls } = server({
      list: () => ({ status: 200, body: { items: [] } }),
      create: () => ({ status: 201, body: view() }),
      run: () => ({ status: 200, body: view({ parts_stored: ++n }) }),
    });
    mount();
    await startImport();
    await waitFor(() => expect(runs(calls).length).toBeGreaterThan(0));
    fireEvent.click(byId("ingestion-cancel"));
    await new Promise((r) => setTimeout(r, 20)); // a step already sent may finish
    const open = runs(calls).length;
    await new Promise((r) => setTimeout(r, 100)); // twenty step gaps
    expect(runs(calls).length).toBe(open);
    fireEvent.click(byId("ingestion-cancel-keep"));
    await waitFor(() => expect(runs(calls).length).toBeGreaterThan(open));
    fireEvent.click(byId("ingestion-pause"));
  });

  test("a list refused by the role shows the permission sentence and a retry", async () => {
    server({ list: () => ({ status: 403, body: { detail: "role_not_authorized" } }) });
    mount();
    await waitFor(() =>
      expect(screen.getByTestId("ingestion-list-error").textContent).toBe(
        "You do not have permission for this action. Ask an administrator for access.",
      ),
    );
    expect(screen.getByTestId("ingestion-list-retry")).toBeTruthy();
  });
});

describe("words", () => {
  test("in Arabic, Keep importing and Continue import are two different labels", () => {
    expect(MH012P6.cancelKeep.ar).not.toBe(MH012P6.continue.ar);
    expect(MH012P6.cancelKeep.en).not.toBe(MH012P6.continue.en);
  });

  test("every typed code has a sentence in both languages; the Arabic is Arabic", () => {
    for (const [code, msg] of Object.entries(INGESTION_CODES)) {
      expect(msg.en.length, code).toBeGreaterThan(10);
      expect(ARABIC.test(msg.ar), code).toBe(true);
    }
    expect(codeText("a_code_nobody_knows", "en")).toBe("a_code_nobody_knows");
  });

  test("state words follow what the API reported, never more", () => {
    const now = new Date("2026-12-09T10:00:00Z");
    expect(stateText(view(), false, "en", now)).toBe("In progress");
    expect(stateText(view(), true, "en", now)).toBe("Running");
    expect(stateText(view({ cancel_requested: true }), false, "en", now)).toBe("Cancelling");
    expect(
      stateText(view({ status: "blocked", last_error: "storage_unavailable" }), false, "en", now),
    ).toBe("Blocked — Dataset storage is not reachable right now; continue the import later.");
    expect(
      stateText(
        view({
          status: "blocked",
          last_error: "source_rate_limited",
          not_before: "2026-12-09T10:00:00Z",
        }),
        false,
        "en",
        now,
      ),
    ).toBe("Blocked — The source asked to slow down; the import waits and then continues.");
    expect(stateText(view({ status: "cancelled" }), true, "ar", now)).toBe("ملغى");
  });
});

describe("on the source screen", () => {
  const CONNS = datasetSourceConnectionsUrl(API, ORG, PROJ);
  const connection = (source_type: string) => ({
    id: CONN,
    organization_id: ORG,
    project_id: PROJ,
    source_type,
    display_name: "Tickets",
    has_credential: source_type !== "upload",
    has_connection_config: source_type !== "upload",
    allowed_purposes: ["training"],
    security_classification: "internal",
    connection_status: "active",
    last_validated_at: null,
    created_by: "u",
    created_at: "2026-12-01T00:00:00+00:00",
    updated_at: "2026-12-01T00:00:00+00:00",
    revoked_at: null,
  });
  for (const [type, panel] of [
    ["s3", true],
    ["agent_traces", true],
    ["upload", false],
  ] as const) {
    test(`a selected ${type} source ${panel ? "shows the panel" : "shows the upload note, never a panel"}`, async () => {
      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: string) => ({
          ok: true,
          status: 200,
          json: async () => (url === CONNS ? [connection(type)] : { items: [] }),
        })),
      );
      render(
        createElement(DatasetSourceSelectorPurposeAuthorizationUi, {
          apiBaseUrl: API,
          organizationId: ORG,
          projectId: PROJ,
        }),
      );
      await waitFor(() => expect(screen.getByTestId(`dataset-source-option-${CONN}`)).toBeTruthy());
      fireEvent.click(screen.getByTestId(`dataset-source-option-${CONN}`));
      await waitFor(() =>
        expect(screen.getByTestId("dataset-source-authorization-section")).toBeTruthy(),
      );
      expect(screen.queryByTestId("ingestion-panel") !== null).toBe(panel);
      expect(screen.queryByTestId("ingestion-upload-note") !== null).toBe(!panel);
    });
  }
});
