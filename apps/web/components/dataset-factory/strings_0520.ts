/**
 * FTF-0520 standard system phrases (en + ar; CLAUDE.md "Do without asking"): headings, field labels,
 * loading / empty / blocked / error text and generic actions of the dataset report. No brand,
 * marketing, pricing, legal or email copy.
 */
import type { Locale } from "../ui/phrases";

type Msg = { en: string; ar: string };

export const M0520 = {
  title: { en: "Dataset report", ar: "تقرير مجموعة البيانات" },
  home: { en: "Sovra Factory", ar: "مصنع سوفرا" },
  intro: {
    en: "Every figure below is read from the Factory API now. Nothing here is estimated.",
    ar: "كل رقم أدناه مقروء الآن من واجهة برمجة المصنع. لا شيء هنا تقديري.",
  },
  reload: { en: "Reload", ar: "إعادة التحميل" },
  malformed: {
    en: "The server's reply could not be read. Nothing was changed.",
    ar: "تعذرت قراءة رد الخادم. لم يتغير شيء.",
  },
  unexpectedAnswer: {
    en: "The server gave an answer this screen does not recognise.",
    ar: "أعاد الخادم ردًّا لا تتعرّف عليه هذه الشاشة.",
  },
  referenceLine: {
    en: "If this happens again, give this reference to an administrator:",
    ar: "إذا تكرر ذلك، أعطِ هذا المرجع للمسؤول:",
  },
  mappingCapped: {
    en: "This dataset has more mapping versions than this report reads ({cap}), so the newest one could not be determined. Nothing is shown as approved.",
    ar: "لهذه البيانات إصدارات ربط أكثر مما يقرؤه هذا التقرير ({cap})، لذا تعذّر تحديد أحدثها. لا يُعرض أي ربط على أنه معتمد.",
  },
  mismatch: {
    en: "The server answered for a different dataset than the one requested. Nothing is shown.",
    ar: "أجاب الخادم عن مجموعة بيانات غير المطلوبة. لا يُعرض شيء.",
  },
  yes: { en: "Yes", ar: "نعم" },
  no: { en: "No", ar: "لا" },
  notRecorded: { en: "Not recorded", ar: "غير مسجل" },
  hiddenForRole: { en: "Hidden for your role", ar: "مخفي لدورك" },

  // dataset
  datasetHeading: { en: "Dataset version", ar: "إصدار مجموعة البيانات" },
  loadingDataset: { en: "Loading the dataset…", ar: "جارٍ تحميل مجموعة البيانات…" },
  failedDataset: { en: "Could not load the dataset.", ar: "تعذر تحميل مجموعة البيانات." },
  name: { en: "Name", ar: "الاسم" },
  version: { en: "Version", ar: "الإصدار" },
  purpose: { en: "Purpose", ar: "الغرض" },
  sha: { en: "Content hash (SHA-256)", ar: "بصمة المحتوى (SHA-256)" },
  size: { en: "Size (bytes)", ar: "الحجم (بايت)" },
  createdBy: { en: "Created by", ar: "أنشأه" },
  createdAt: { en: "Created at", ar: "تاريخ الإنشاء" },

  // lineage and grants
  lineageHeading: { en: "Lineage and purpose grant", ar: "السلالة وتفويض الغرض" },
  loadingLineage: { en: "Loading the lineage…", ar: "جارٍ تحميل السلالة…" },
  waitingDataset: {
    en: "Shown once the dataset has loaded.",
    ar: "يظهر بعد تحميل مجموعة البيانات.",
  },
  failedLineage: { en: "Could not load the lineage.", ar: "تعذر تحميل السلالة." },
  uploadSession: { en: "Upload session", ar: "جلسة الرفع" },
  uploadStatus: { en: "Upload status", ar: "حالة الرفع" },
  declaredSha: { en: "Declared hash (SHA-256)", ar: "البصمة المعلنة (SHA-256)" },
  finalizedAt: { en: "Verified at", ar: "تاريخ التحقق" },
  source: { en: "Source connection", ar: "اتصال المصدر" },
  sourceType: { en: "Source type", ar: "نوع المصدر" },
  sourceStatus: { en: "Connection status", ar: "حالة الاتصال" },
  grantedPurposes: { en: "Granted purposes", ar: "الأغراض المفوَّضة" },
  grantHeading: { en: "Grant for this dataset's purpose", ar: "التفويض لغرض هذه المجموعة" },
  granted: { en: "Granted", ar: "مفوَّض" },
  grantRevoked: { en: "the source connection is revoked", ar: "اتصال المصدر ملغى" },
  grantMissing: {
    en: "this purpose is no longer granted on the source",
    ar: "هذا الغرض لم يعد مفوَّضًا على المصدر",
  },
  lineageMismatch: {
    en: "The upload session or source does not belong to this dataset. Nothing is shown.",
    ar: "جلسة الرفع أو المصدر لا تخص هذه المجموعة. لا يُعرض شيء.",
  },

  // quality
  qualityHeading: { en: "Quality findings", ar: "نتائج الجودة" },
  loadingQuality: { en: "Loading the quality report…", ar: "جارٍ تحميل تقرير الجودة…" },
  failedQuality: { en: "Could not load the quality report.", ar: "تعذر تحميل تقرير الجودة." },
  noQualityTitle: { en: "No quality report yet", ar: "لا يوجد تقرير جودة بعد" },
  noQualityWhy: {
    en: "The quality checks have not reported on this dataset version, so it cannot be split or used for training yet.",
    ar: "لم تُبلغ فحوص الجودة عن هذا الإصدار بعد، لذلك لا يمكن تقسيمه أو استخدامه للتدريب حاليًا.",
  },
  noQualityAction: {
    en: "Run the quality checks, then reload this report.",
    ar: "شغّل فحوص الجودة ثم أعد تحميل هذا التقرير.",
  },
  qualityPending: { en: "quality report pending", ar: "تقرير الجودة قيد الانتظار" },
  report: { en: "Report", ar: "التقرير" },
  reportSha: { en: "Report hash (SHA-256)", ar: "بصمة التقرير (SHA-256)" },
  issues: { en: "Open and decided issues", ar: "المشكلات المفتوحة والمحسومة" },
  blocking: { en: "Blocking", ar: "مانعة" },
  warning: { en: "Warnings", ar: "تحذيرات" },
  blocksSplit: { en: "Blocks splitting", ar: "تمنع التقسيم" },
  blocksTraining: { en: "Blocks training", ar: "تمنع التدريب" },
  detectors: { en: "Detectors that reported", ar: "الكواشف التي أبلغت" },
  // FTF-0516-F2 (WCAG 3.1.2): the server's disclosure stays in English (owner item); its label
  // says so in the page's language.
  residualRisk: {
    en: "Residual-risk disclosure (server text)",
    ar: "إفصاح المخاطر المتبقية (نص الخادم بالإنجليزية)",
  },
  blockingReason: { en: "blocking quality issues are open", ar: "توجد مشكلات جودة مانعة مفتوحة" },
  qualityClear: {
    en: "No open issue blocks splitting or training.",
    ar: "لا توجد مشكلة مفتوحة تمنع التقسيم أو التدريب.",
  },
  resolveIssues: { en: "Resolve quality issues", ar: "حل مشكلات الجودة" },

  // canonical mapping
  mappingHeading: { en: "Canonical schema validation", ar: "التحقق من المخطط القياسي" },
  loadingMapping: { en: "Loading the field mapping…", ar: "جارٍ تحميل ربط الحقول…" },
  failedMapping: { en: "Could not load the field mapping.", ar: "تعذر تحميل ربط الحقول." },
  noMappingTitle: { en: "No field mapping yet", ar: "لا يوجد ربط حقول بعد" },
  noMappingWhy: {
    en: "Records become canonical conversations only through an approved field mapping.",
    ar: "تصبح السجلات محادثات قياسية فقط عبر ربط حقول معتمد.",
  },
  mappingPending: { en: "mapping not approved", ar: "الربط غير معتمد" },
  mappingVersion: { en: "Mapping version", ar: "إصدار الربط" },
  mappingSha: { en: "Mapping hash (SHA-256)", ar: "بصمة الربط (SHA-256)" },
  previewCounts: { en: "Preview counts (records)", ar: "أعداد المعاينة (سجلات)" },
  approvedBy: { en: "Approved by", ar: "اعتمده" },
  openMapping: { en: "Open the field mapping", ar: "فتح ربط الحقول" },

  // splits
  splitsHeading: { en: "Split statistics", ar: "إحصاءات التقسيم" },
  loadingSplits: { en: "Loading split manifests…", ar: "جارٍ تحميل بيانات التقسيم…" },
  failedSplits: { en: "Could not load the split manifests.", ar: "تعذر تحميل بيانات التقسيم." },
  noSplitsTitle: { en: "Not split yet", ar: "لم يُقسَّم بعد" },
  noSplitsWhy: {
    en: "No split manifest of this project uses this dataset version.",
    ar: "لا تستخدم أي بيانات تقسيم في هذا المشروع هذا الإصدار.",
  },
  noSplitsAction: {
    en: "A split can be proposed once the quality report has no blocking issue.",
    ar: "يمكن اقتراح تقسيم عندما لا يتضمن تقرير الجودة مشكلة مانعة.",
  },
  checkedBefore: { en: "Split manifests checked:", ar: "بيانات التقسيم التي فُحصت:" },
  checkMore: { en: "Check more split manifests", ar: "فحص المزيد من بيانات التقسيم" },
  manifest: { en: "Manifest", ar: "بيانات التقسيم" },
  manifestSha: { en: "Manifest hash (SHA-256)", ar: "بصمة بيانات التقسيم (SHA-256)" },
  frozenSha: { en: "Frozen manifest hash", ar: "بصمة البيانات المجمدة" },
  leakageStatus: { en: "Leakage check", ar: "فحص التسرب" },
  leakageFindings: { en: "Leakage findings", ar: "نتائج التسرب" },
  methodsNotRun: { en: "Methods not run", ar: "طرق لم تُشغَّل" },
  none: { en: "None", ar: "لا شيء" },
  splitProposed: { en: "split proposed, not locked", ar: "تقسيم مقترح وغير مقفل" },
  lockedAt: { en: "Locked at", ar: "تاريخ القفل" },
  rolesCaption: {
    en: "Records per split role (counts and hashes only)",
    ar: "السجلات لكل دور تقسيم (أعداد وبصمات فقط)",
  },
  colRole: { en: "Split role", ar: "دور التقسيم" },
  colPurpose: { en: "Purpose", ar: "الغرض" },
  colRecords: { en: "Records (count)", ar: "السجلات (عدد)" },
  colGroups: { en: "Groups (count)", ar: "المجموعات (عدد)" },
  colRoleSha: { en: "Role hash (SHA-256)", ar: "بصمة الدور (SHA-256)" },

  // review and export
  reviewHeading: { en: "Review and export (Argilla)", ar: "المراجعة والتصدير (Argilla)" },
  loadingReview: { en: "Loading the review queue…", ar: "جارٍ تحميل قائمة المراجعة…" },
  failedReview: { en: "Could not load the review queue.", ar: "تعذر تحميل قائمة المراجعة." },
  noQueueTitle: { en: "Not queued for review", ar: "غير مدرجة للمراجعة" },
  noQueueWhy: {
    en: "This dataset version has no review queue, so no reviewed export comes from it.",
    ar: "لا توجد قائمة مراجعة لهذا الإصدار، لذلك لا يوجد تصدير مراجَع منه.",
  },
  checkedQueuesBefore: { en: "Review queues checked:", ar: "قوائم المراجعة التي فُحصت:" },
  checkMoreQueues: { en: "Check more review queues", ar: "فحص المزيد من قوائم المراجعة" },
  queueStatus: { en: "Queue status", ar: "حالة القائمة" },
  queueBuilding: {
    en: "still being built in Argilla, not ready for review",
    ar: "لا تزال قيد البناء في Argilla وغير جاهزة للمراجعة",
  },
  queueReady: { en: "Ready for review", ar: "جاهزة للمراجعة" },
  queueRecords: { en: "Records in the queue (count)", ar: "السجلات في القائمة (عدد)" },
  queueSnapshot: { en: "Queue snapshot hash", ar: "بصمة لقطة القائمة" },
  queueQualitySha: { en: "Quality report hash at queueing", ar: "بصمة تقرير الجودة عند الإدراج" },
  exportsCaption: {
    en: "Exports of the approved records into new dataset versions",
    ar: "تصديرات السجلات المعتمدة إلى إصدارات بيانات جديدة",
  },
  noExportsTitle: { en: "No export yet", ar: "لا يوجد تصدير بعد" },
  noExportsWhy: {
    en: "Approved records become a new immutable dataset version only through an export.",
    ar: "تصبح السجلات المعتمدة إصدار بيانات جديدًا غير قابل للتغيير فقط عبر التصدير.",
  },
  colStatus: { en: "Status", ar: "الحالة" },
  colTarget: { en: "Target purpose", ar: "الغرض المستهدف" },
  colName: { en: "New dataset name", ar: "اسم المجموعة الجديدة" },
  colCount: { en: "Records (count)", ar: "السجلات (عدد)" },
  colContentSha: { en: "Content hash (SHA-256)", ar: "بصمة المحتوى (SHA-256)" },
  colResult: { en: "Resulting dataset", ar: "المجموعة الناتجة" },
  colSourceChanged: { en: "Source changed since export", ar: "تغير المصدر منذ التصدير" },
  exportPending: { en: "Pending", ar: "قيد الانتظار" },
  exportCompleted: { en: "Completed", ar: "مكتمل" },
  exportFailed: { en: "Failed", ar: "فشل" },
  openReport: { en: "Open its report", ar: "فتح تقريرها" },
  notApplicable: { en: "Not applicable", ar: "لا ينطبق" },
  openReview: { en: "Open the review queue", ar: "فتح قائمة المراجعة" },

  // capped scans (Control-plane ruling 2026-12-02: complete or honest, never silently partial)
  partialBefore: { en: "Partial: the first", ar: "جزئي: تم فحص أول" },
  splitsPartialAfter: {
    en: "split manifests were scanned and more exist, so this list may be incomplete.",
    ar: "من بيانات التقسيم وتوجد المزيد، لذا قد تكون هذه القائمة غير مكتملة.",
  },
  queuesPartialAfter: {
    en: "review queues were scanned without finding this dataset, and more exist.",
    ar: "من قوائم المراجعة دون العثور على هذه المجموعة، وتوجد المزيد.",
  },
  exportsPartialAfter: {
    en: "exports are shown and more exist, so this list may be incomplete.",
    ar: "من التصديرات معروضة وتوجد المزيد، لذا قد تكون هذه القائمة غير مكتملة.",
  },

  // what to do next (UX_STANDARD error rule; Control-plane addition 4)
  nextRevoked: {
    en: "Ask an administrator to restore the source connection, or upload the data again under an active connection.",
    ar: "اطلب من المسؤول استعادة اتصال المصدر، أو ارفع البيانات مجددًا عبر اتصال نشط.",
  },
  nextMissing: {
    en: "Ask an administrator to grant this purpose on the source connection, or upload the data again for a granted purpose.",
    ar: "اطلب من المسؤول تفويض هذا الغرض على اتصال المصدر، أو ارفع البيانات مجددًا لغرض مفوَّض.",
  },
  nextBlocking: {
    en: "Resolve or exclude the blocking issues, then reload this report.",
    ar: "عالج المشكلات المانعة أو استبعدها، ثم أعد تحميل هذا التقرير.",
  },
  nextProposed: {
    en: "An administrator reviews the leakage findings and locks or rejects the split.",
    ar: "يراجع المسؤول نتائج التسرب ثم يقفل التقسيم أو يرفضه.",
  },
  nextSourceChanged: {
    en: "An export marked as changed no longer matches the current approvals; export again to use them.",
    ar: "التصدير المعلَّم بالتغير لم يعد يطابق الموافقات الحالية؛ صدِّر مجددًا لاستخدامها.",
  },
  noQueueAction: {
    en: "A dataset with an approved field mapping and no blocking quality issue can be queued for review.",
    ar: "يمكن إدراج مجموعة بيانات للمراجعة إذا كان لها ربط حقول معتمد ولا توجد بها مشكلة جودة مانعة.",
  },
  noExportsAction: {
    en: "An administrator exports the approved records once reviewers have finished.",
    ar: "يصدّر المسؤول السجلات المعتمدة بعد أن ينتهي المراجعون.",
  },
} satisfies Record<string, Msg>;

export type M0520Key = keyof typeof M0520;

export function t0520(key: M0520Key, locale: Locale): string {
  return locale === "ar" ? M0520[key].ar : M0520[key].en;
}

/** Every error code a route this report calls can answer, with en AND ar text. */
export const REPORT_ERRORS: Record<string, Msg> = {
  not_authenticated: { en: "You are not signed in.", ar: "لم تسجّل الدخول." },
  role_not_authorized: {
    en: "Your role cannot read this.",
    ar: "دورك لا يسمح بقراءة هذا.",
  },
  tenant_mismatch: {
    en: "This belongs to another organization.",
    ar: "هذا يخص مؤسسة أخرى.",
  },
  not_found: {
    en: "It was not found, or your role may not see it.",
    ar: "لم يُعثر عليه، أو أن دورك لا يسمح برؤيته.",
  },
  project_not_found: { en: "The project was not found.", ar: "لم يُعثر على المشروع." },
  quality_report_not_found: {
    en: "No quality report has been recorded for this dataset yet.",
    ar: "لم يُسجَّل تقرير جودة لهذه المجموعة بعد.",
  },
  invalid_limit: { en: "The page size was refused.", ar: "رُفض حجم الصفحة." },
  invalid_after: { en: "The page position was refused.", ar: "رُفض موضع الصفحة." },
  internal_error: { en: "The server failed.", ar: "تعطل الخادم." },
};

export function errorText(code: string, locale: Locale): string | null {
  if (!Object.hasOwn(REPORT_ERRORS, code)) return null;
  const m = REPORT_ERRORS[code]!;
  return locale === "ar" ? m.ar : m.en;
}
