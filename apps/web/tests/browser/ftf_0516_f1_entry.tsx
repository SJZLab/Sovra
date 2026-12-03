// FTF-0516-F1 (UX_STANDARD.md §4): bundled in memory by `ftf_0516_f1_browser.spec.ts`. MOUNTS the
// real dataset issue resolution screen with `fetch` replaced by a route table (method + path).
import { createElement } from "react";
import { createRoot } from "react-dom/client";

import { DatasetIssueResolutionUI } from "../../components/dataset-factory/dataset_issue_resolution_ui";

export interface Route {
  method: string;
  /** Matched against the request's pathname (the query string is ignored). */
  path: string;
  status?: number;
  body?: unknown;
  pending?: boolean;
}

function stubFetch(routes: Route[]): void {
  window.fetch = ((url: string, init?: RequestInit) => {
    const u = new URL(url);
    const method = init?.method ?? "GET";
    const route = routes.find((r) => r.method === method && r.path === u.pathname);
    if (!route) return Promise.reject(new TypeError("Failed to fetch"));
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
  createRoot(document.getElementById("root")!).render(
    createElement(DatasetIssueResolutionUI, props as never),
  );
}

(window as unknown as { F0516F1: unknown }).F0516F1 = { stubFetch, mount };
