// FTF-H029-P0 (UX_STANDARD.md §4): bundled in memory by `ftf_h029_p0_browser.spec.ts` with next/router
// and next/head aliased to ./next_shims. MOUNTS the real front door and real journey pages.
import { createElement } from "react";
import { createRoot } from "react-dom/client";

import DatasetIssuesPage from "../../pages/dataset-issues";
import DatasetUploadPage from "../../pages/dataset-upload";
import DatasetReportPage from "../../pages/dataset-report";
import DatasetReviewPage from "../../pages/dataset-review";
import Home from "../../pages/index";

const PAGES = {
  home: Home,
  "dataset-report": DatasetReportPage,
  "dataset-review": DatasetReviewPage,
  "dataset-issues": DatasetIssuesPage,
  "dataset-upload": DatasetUploadPage,
};

function mount(page: keyof typeof PAGES, query: Record<string, string>) {
  (window as unknown as { __router: unknown }).__router = { isReady: true, query };
  // Requests stay pending: this evidence is about the shell, the language and the layout.
  window.fetch = (() => new Promise(() => undefined)) as typeof window.fetch;
  createRoot(document.getElementById("root")!).render(createElement(PAGES[page]));
}

(window as unknown as { H029: unknown }).H029 = { mount };
