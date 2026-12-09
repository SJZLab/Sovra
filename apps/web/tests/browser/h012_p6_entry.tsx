// FTF-H012-P6 (UX_STANDARD.md section 4 / section 72.5 real-browser evidence). Client-side entry bundled
// in memory by apps/web/tests/ftf_h012_p6_browser.spec.ts and injected into a real Chromium page. It
// MOUNTS the real FTF-H012-P6 ingestion panel, so its start, running, waiting, completed, failed,
// cancel-decision, list and refusal states exist in a real layout engine. `fetch` is replaced by a route table the
// spec passes in; nothing here is a component stand-in.
import { createElement } from "react";
import { createRoot } from "react-dom/client";

import { DatasetSourceIngestionPanel } from "../../components/dataset-factory/dataset_source_ingestion_panel_ui";

export interface Route {
  method: string;
  /** Matched against the END of the request's pathname. */
  path: string;
  status?: number;
  body?: unknown;
  /** Never settles: the request stays in flight (the loading state). */
  pending?: boolean;
  /** Rejects like a network failure. */
  reject?: boolean;
  /** Answers with a body that is not JSON (its parse throws). */
  notJson?: boolean;
}

function stubFetch(routes: Route[]): void {
  window.fetch = ((url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    const pathname = new URL(url).pathname;
    for (const route of routes) {
      if (route.method !== method || !pathname.endsWith(route.path)) continue;
      if (route.pending) return new Promise(() => undefined);
      if (route.reject) return Promise.reject(new TypeError("Failed to fetch"));
      const status = route.status ?? 200;
      return Promise.resolve({
        ok: status >= 200 && status < 300,
        status,
        json: async () => {
          if (route.notJson) throw new SyntaxError("Unexpected token < in JSON");
          return route.body;
        },
      } as Response);
    }
    return Promise.resolve({
      ok: false,
      status: 404,
      json: async () => ({ detail: "not stubbed" }),
    } as Response);
  }) as typeof window.fetch;
}

function mount(props: Record<string, unknown>) {
  createRoot(document.getElementById("root")!).render(
    createElement(
      DatasetSourceIngestionPanel as unknown as (p: Record<string, unknown>) => null,
      props,
    ),
  );
}

(window as unknown as { P6: unknown }).P6 = { stubFetch, mount };
