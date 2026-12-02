// FTF-0520-P2 (UX_STANDARD.md §4 / §72.5): bundled in memory by `ftf_0520_p2_browser.spec.ts`; MOUNTS
// the real review screen with `fetch` replaced by a route table (method + pathname + search).
import { createElement } from "react";
import { createRoot } from "react-dom/client";

import { DatasetReview } from "../../components/dataset-factory/dataset_review_ui";

export interface Route {
  method: string;
  path: string;
  status?: number;
  body?: unknown;
  pending?: boolean;
}

function stubFetch(routes: Route[]): void {
  window.fetch = ((url: string, init?: RequestInit) => {
    const u = new URL(url);
    const target = `${u.pathname}${u.search}`;
    const method = init?.method ?? "GET";
    const route = routes.find((r) => r.method === method && r.path === target);
    if (!route)
      return Promise.resolve({
        ok: false,
        status: 404,
        json: async () => ({ detail: "not_found" }),
      } as Response);
    if (route.pending) return new Promise(() => undefined);
    const status = route.status ?? 200;
    return Promise.resolve({
      ok: status >= 200 && status < 300,
      status,
      json: async () => route.body,
    } as Response);
  }) as typeof window.fetch;
}

function mount(props: Record<string, unknown>) {
  createRoot(document.getElementById("root")!).render(createElement(DatasetReview, props as never));
}

(window as unknown as { F0520P2: unknown }).F0520P2 = { stubFetch, mount };
