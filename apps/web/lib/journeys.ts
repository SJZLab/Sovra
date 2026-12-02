// One registry for every journey the front door links to. The front door renders a form per entry,
// and each journey page reads the same parameter names. A journey is reached only from "/" (Law 6).
export interface JourneyParam {
  name: string;
  label: string;
}

export interface Journey {
  slug: string;
  title: string;
  params: JourneyParam[];
  /** FTF-H029-P0: the languages the journey's component really renders. Omitted means en and ar.
   * An English-only journey is never marked Arabic or right-to-left, whatever `lang` asks for. */
  locales?: readonly ("en" | "ar")[];
}

export const JOURNEYS: Journey[] = [
  {
    slug: "artifact-mapping",
    title: "Map a model to a trainable artifact",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "connectionId", label: "Connection ID" },
      { name: "modelName", label: "Model name" },
    ],
  },
  {
    slug: "model-catalog",
    title: "Model catalog",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "connectionId", label: "Connection ID" },
    ],
  },
  {
    slug: "capability-compatibility",
    title: "Model capability compatibility",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "connectionId", label: "Connection ID" },
      { name: "projectId", label: "Project ID" },
      { name: "modelName", label: "Model name" },
    ],
  },
  {
    slug: "dataset-upload",
    title: "Resumable dataset upload",
    // ResumableDatasetUploadUI's form (purpose, content type, Start upload) is English-only.
    locales: ["en"],
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "projectId", label: "Project ID" },
      { name: "datasetSourceConnectionId", label: "Dataset source connection ID" },
    ],
  },
  {
    slug: "requirements",
    title: "Project requirements",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "projectId", label: "Project ID" },
      { name: "securityProfile", label: "Security profile" },
    ],
  },
  {
    slug: "project-setup",
    title: "Set up a project",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "workspaceId", label: "Workspace ID" },
    ],
  },
  {
    slug: "cost-profile",
    title: "Cost profile and cost-per-success search",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "projectId", label: "Project ID" },
    ],
  },
  {
    slug: "github-repositories",
    title: "GitHub repositories",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "projectId", label: "Project ID" },
    ],
  },
  {
    slug: "candidate-selection",
    title: "Candidate selection",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "projectId", label: "Project ID" },
      { name: "connectionId", label: "Connection ID" },
      { name: "snapshotId", label: "Snapshot ID" },
    ],
  },
  {
    slug: "manifest-review",
    title: "Manifest review",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "projectId", label: "Project ID" },
      { name: "manifestId", label: "Manifest ID" },
    ],
  },
  {
    slug: "mandate-editor",
    title: "Mandate editor",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "projectId", label: "Project ID" },
      { name: "manifestId", label: "Manifest ID" },
    ],
  },
  {
    slug: "dataset-issues",
    title: "Dataset issue resolution",
    // DatasetIssueResolutionUI (FTF-0516) has no locale support yet.
    locales: ["en"],
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "projectId", label: "Project ID" },
      { name: "datasetId", label: "Dataset ID" },
    ],
  },
  {
    slug: "dataset-report",
    title: "Dataset report",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "projectId", label: "Project ID" },
      { name: "datasetId", label: "Dataset ID" },
    ],
  },
  {
    slug: "dataset-review",
    title: "Dataset review (Argilla)",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "projectId", label: "Project ID" },
      { name: "datasetId", label: "Dataset ID" },
    ],
  },
  {
    slug: "dataset-mapping",
    title: "Dataset preview, field mapping and approval",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "projectId", label: "Project ID" },
      { name: "datasetId", label: "Dataset ID" },
    ],
  },
  {
    slug: "dataset-source",
    title: "Dataset source and purpose authorization",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "projectId", label: "Project ID" },
    ],
  },
  {
    slug: "evaluation-cases",
    title: "Evaluation case editor and import",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "projectId", label: "Project ID" },
      { name: "suiteId", label: "Suite ID" },
    ],
  },
  {
    slug: "suite-validation",
    title: "Evaluation suite validation and locking",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "projectId", label: "Project ID" },
      { name: "suiteId", label: "Suite ID" },
    ],
  },
  {
    slug: "model-version",
    title: "Model version: lineage, roles and actions",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "projectId", label: "Project ID" },
      { name: "modelVersionId", label: "Model version ID" },
    ],
  },
  {
    slug: "github-branch",
    title: "GitHub repository and branch",
    params: [
      { name: "organizationId", label: "Organization ID" },
      { name: "projectId", label: "Project ID" },
      { name: "targetApplicationConnectionId", label: "Target application connection ID" },
    ],
  },
];

/** FTF-H029-P0: the journey parameters' labels in Arabic, for the shell's "missing value" message.
 * Every parameter name a journey uses has one (pinned by ftf_wire_pages.spec.ts). */
export const PARAM_LABELS_AR: Record<string, string> = {
  connectionId: "معرّف الاتصال",
  datasetId: "معرّف مجموعة البيانات",
  datasetSourceConnectionId: "معرّف اتصال مصدر البيانات",
  manifestId: "معرّف البيان",
  modelName: "اسم النموذج",
  modelVersionId: "معرّف إصدار النموذج",
  organizationId: "معرّف المؤسسة",
  projectId: "معرّف المشروع",
  securityProfile: "ملف الأمان",
  snapshotId: "معرّف اللقطة",
  suiteId: "معرّف المجموعة",
  targetApplicationConnectionId: "معرّف اتصال التطبيق المستهدف",
  workspaceId: "معرّف مساحة العمل",
};

/** The query parameter that carries the language of a journey (`lang=ar`); anything else is "en". */
export const LANG_PARAM = "lang";

/** The languages a journey offers: its declared `locales`, or both. */
export const journeyLocales = (j: Journey): readonly ("en" | "ar")[] => j.locales ?? ["en", "ar"];
