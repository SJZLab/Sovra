import type { ReactElement } from "react";

import { DatasetReview } from "../components/dataset-factory/dataset_review_ui";
import { JourneyPage } from "../lib/JourneyPage";
import { JOURNEYS } from "../lib/journeys";

const journey = JOURNEYS.find((j) => j.slug === "dataset-review")!;

// FTF-0520-P2: the review queue of one dataset version (queue, records, accept / reject), reached
// from "/" and from the dataset report.
export default function DatasetReviewPage(): ReactElement {
  return (
    <JourneyPage
      journey={journey}
      render={(v, apiBaseUrl, locale) => (
        <DatasetReview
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
