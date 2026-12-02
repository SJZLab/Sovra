import type { ReactElement } from "react";

import { DatasetReport } from "../components/dataset-factory/dataset_report_ui";
import { JourneyPage } from "../lib/JourneyPage";
import { JOURNEYS } from "../lib/journeys";

const journey = JOURNEYS.find((j) => j.slug === "dataset-report")!;

// FTF-0520-P1: the dataset report (counts, hashes, lineage, grants, quality, mapping, splits,
// review and export), reached from "/".
export default function DatasetReportPage(): ReactElement {
  return (
    <JourneyPage
      journey={journey}
      render={(v, apiBaseUrl, locale) => (
        <DatasetReport
          locale={locale}
          apiBaseUrl={apiBaseUrl}
          organizationId={v("organizationId")}
          projectId={v("projectId")}
          datasetId={v("datasetId")}
        />
      )}
    />
  );
}
