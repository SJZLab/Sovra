// FTF-0520 (UX_STANDARD.md §4 / FINE_TUNING_FACTORY_RELEASE_1.md §72.5): a client-side entry
// bundled in memory by `ftf_0520_browser.spec.ts` and injected into a real Chromium page. It MOUNTS
// the real dataset report and replaces `fetch` with a route table (same technique as
// `h010_p6_entry.tsx`), so every state exists in a real layout engine.
import { createElement } from "react";
import { createRoot } from "react-dom/client";

import { DatasetReport } from "../../components/dataset-factory/dataset_report_ui";

export interface Route {
  /** Matched against the request's pathname + search, exactly. */
  path: string;
  status?: number;
  body?: unknown;
  /** Never settles: the request stays in flight (the loading state). */
  pending?: boolean;
  /** Rejects like a network failure. */
  reject?: boolean;
}

function stubFetch(routes: Route[]): void {
  window.fetch = ((url: string) => {
    const u = new URL(url);
    const target = `${u.pathname}${u.search}`;
    const route = routes.find((r) => r.path === target);
    if (!route)
      return Promise.resolve({
        ok: false,
        status: 404,
        json: async () => ({ detail: "not_found" }),
      } as Response);
    if (route.pending) return new Promise(() => undefined);
    if (route.reject) return Promise.reject(new TypeError("Failed to fetch"));
    const status = route.status ?? 200;
    return Promise.resolve({
      ok: status >= 200 && status < 300,
      status,
      json: async () => route.body,
    } as Response);
  }) as typeof window.fetch;
}

function mount(props: Record<string, unknown>) {
  createRoot(document.getElementById("root")!).render(createElement(DatasetReport, props as never));
}

(window as unknown as { F0520: unknown }).F0520 = { stubFetch, mount };
