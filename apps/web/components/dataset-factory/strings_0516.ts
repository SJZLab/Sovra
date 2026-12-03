/**
 * FTF-0516-F1: the dataset issue resolution screen in English and Arabic.
 *
 * The English text is byte-identical to the strings FTF-0516 was certified with. Server values
 * (ids, hashes, detector / category / reason codes, actors, timestamps, the residual-risk
 * disclosure) are data: they are shown as sent, isolated in <bdi>. The closed server vocabularies
 * (action, decision, state, severity, role) get an Arabic label; under English they are shown as
 * the raw value exactly as before, and an unknown value is always shown as data.
 */
import { resolveLocale, type Locale } from "../ui/phrases";

interface Msg {
  en: string;
  ar: string;
}

export const M0516 = {
  region: { en: "Dataset issue resolution", ar: "حل مشكلات مجموعة البيانات" },
  heading: { en: "Dataset quality issues", ar: "مشكلات جودة مجموعة البيانات" },
  loading: { en: "Loading...", ar: "جارٍ التحميل..." },
  loadReport: { en: "Load quality report", ar: "تحميل تقرير الجودة" },
  recorded: {
    en: "Decision recorded: {action} ({decision}) by {actor} as {role}.",
    ar: "سُجّل القرار: {action} ({decision}) بواسطة {actor} بصفة {role}.",
  },
  evidence: {
    en: "Before evidence {before}; after evidence {after}.",
    ar: "الدليل قبل القرار {before}؛ الدليل بعده {after}.",
  },
  notRecorded: { en: "not recorded", ar: "غير مسجّل" },
  datasetVersion: { en: "Dataset version", ar: "إصدار مجموعة البيانات" },
  report: { en: "Report", ar: "التقرير" },
  issues: { en: "Issues", ar: "المشكلات" },
  issueCounts: {
    en: "{total} ({blocking} blocking, {warning} warning)",
    ar: "{total} ({blocking} مانعة، {warning} تحذيرات)",
  },
  blocksSplit: { en: "Blocks split", ar: "يمنع التقسيم" },
  blocksTraining: { en: "Blocks training", ar: "يمنع التدريب" },
  resolutionVersion: { en: "Resolution version", ar: "إصدار القرارات" },
  yes: { en: "yes", ar: "نعم" },
  no: { en: "no", ar: "لا" },
  issueLine: {
    en: "{severity} {detector}/{category}: {reason} [{state}]",
    ar: "{severity} {detector}/{category}: {reason} [{state}]",
  },
  positions: { en: " positions {list}", ar: " المواضع {list}" },
  none: { en: "none", ar: "لا شيء" },
  issueEvidence: {
    en: " before {before} after {after} by {actor} ({role}): {reason}",
    ar: " قبل {before} بعد {after} بواسطة {actor} ({role}): {reason}",
  },
  review: { en: "Review {id}", ar: "مراجعة {id}" },
  loadMore: { en: "Load more issues", ar: "تحميل المزيد من المشكلات" },
  resolveForm: { en: "Resolve issue", ar: "حل المشكلة" },
  selectedIssue: {
    en: "Issue {id} ({severity}, evidence {evidence})",
    ar: "المشكلة {id} ({severity}، الدليل {evidence})",
  },
  alreadyDecided: {
    en: "Already {state}; a decision cannot be changed here.",
    ar: "الحالة {state} بالفعل؛ لا يمكن تغيير القرار هنا.",
  },
  detectorFailure: {
    en: "A detector failure requires a rerun, not a decision.",
    ar: "فشل أداة الكشف يتطلب إعادة التشغيل، لا قرارًا.",
  },
  action: { en: "Action", ar: "الإجراء" },
  positionsToExclude: { en: "Positions to exclude", ar: "المواضع المطلوب استبعادها" },
  position: { en: "position {n}", ar: "الموضع {n}" },
  successorId: { en: "Successor dataset id", ar: "معرّف مجموعة البيانات اللاحقة" },
  rationale: { en: "Rationale", ar: "المبرر" },
  whyNot: { en: "Why this cannot be submitted", ar: "لماذا لا يمكن الإرسال" },
  submitting: { en: "Submitting...", ar: "جارٍ الإرسال..." },
  recordDecision: { en: "Record decision", ar: "تسجيل القرار" },
  recentDecisions: { en: "Recent decisions", ar: "القرارات الأخيرة" },
  recentItem: {
    en: "{action} ({decision}) issue {issue} before {before} after {after} by {actor} ({role}) at {at}: {reason}",
    ar: "{action} ({decision}) المشكلة {issue} قبل {before} بعد {after} بواسطة {actor} ({role}) في {at}: {reason}",
  },
  // Validation (why a decision cannot be submitted yet).
  actionNotAvailable: {
    en: "This action is not available for this issue.",
    ar: "هذا الإجراء غير متاح لهذه المشكلة.",
  },
  rationaleRequired: { en: "A rationale is required.", ar: "المبرر مطلوب." },
  rationaleTooLong: {
    en: "The rationale must be at most {max} characters.",
    ar: "يجب ألا يتجاوز المبرر {max} حرف.",
  },
  selectPosition: {
    en: "Select at least one position to exclude.",
    ar: "اختر موضعًا واحدًا على الأقل لاستبعاده.",
  },
  successorRequired: {
    en: "A successor dataset id (UUID) is required.",
    ar: "معرّف مجموعة البيانات اللاحقة (UUID) مطلوب.",
  },
  // Request-level errors the screen itself detects.
  requestFailed: { en: "request failed ({status})", ar: "فشل الطلب ({status})" },
  networkError: { en: "network error: {reason}", ar: "خطأ في الشبكة: {reason}" },
  unknownError: { en: "unknown error", ar: "خطأ غير معروف" },
  unreachable: { en: "could not reach the server", ar: "تعذّر الوصول إلى الخادم" },
  // FTF-0516-F2: a decision whose reply could not be read may or may not be recorded.
  unreadableWriteReply: {
    en: "The server answered, but this page could not read the reply. The decision may or may not have been recorded; check the list of decisions before trying again.",
    ar: "ردّ الخادم، لكن تعذّر على هذه الصفحة قراءة الرد. قد يكون القرار سُجّل وقد لا يكون؛ راجع قائمة القرارات قبل إعادة المحاولة.",
  },
  unreadableReply: {
    en: "The server sent a response this page cannot read. Nothing was changed.",
    ar: "أرسل الخادم استجابة لا تستطيع هذه الصفحة قراءتها. لم يتم تغيير أي شيء.",
  },
  malformed: { en: "malformed quality response", ar: "تعذّرت قراءة رد الجودة" },
  qualityMismatch: {
    en: "quality response does not match the request",
    ar: "رد الجودة لا يطابق الطلب",
  },
  resolutionMismatch: {
    en: "resolution response does not match the request",
    ar: "رد القرار لا يطابق الطلب",
  },
  // A server code this screen does not know: shown once, as a reference, in its own <bdi>.
  // FTF-0516-F2: the report heading (focus lands here after a load), the outcome announcements,
  // the residual-risk label and the empty list.
  reportHeading: { en: "Quality report", ar: "تقرير الجودة" },
  // A load's success is announced with its result. "Issues: {n}" reads correctly for any count
  // in both languages (no singular/plural agreement on the number).
  reportLoaded: {
    en: "Quality report loaded. Issues shown: {n}.",
    ar: "تم تحميل تقرير الجودة. عدد المشكلات المعروضة: {n}.",
  },
  moreLoaded: {
    en: "More issues loaded: {n}.",
    ar: "تم تحميل مشكلات إضافية، عددها: {n}.",
  },
  residualRiskLabel: {
    en: "Residual-risk disclosure (server text):",
    ar: "إفصاح المخاطر المتبقية (نص الخادم بالإنجليزية):",
  },
  noIssuesTitle: { en: "No quality issues", ar: "لا توجد مشكلات جودة" },
  noIssuesWhy: {
    en: "The quality report lists no issues for this dataset version.",
    ar: "لا يسرد تقرير الجودة أي مشكلات لإصدار مجموعة البيانات هذا.",
  },
  unexpectedAnswer: {
    en: "The server gave an answer this screen does not recognise.",
    ar: "أعاد الخادم ردًّا لا تتعرّف عليه هذه الشاشة.",
  },
} satisfies Record<string, Msg>;

export type M0516Key = keyof typeof M0516;

/** The server's error codes (`detail`), in both languages. */
export const ERRORS_0516: Record<string, Msg> = {
  not_found: {
    en: "The dataset or issue was not found.",
    ar: "لم يُعثر على مجموعة البيانات أو المشكلة.",
  },
  quality_report_not_found: {
    en: "No quality report has been recorded for this dataset yet.",
    ar: "لم يُسجَّل تقرير جودة لمجموعة البيانات هذه بعد.",
  },
  invalid_body: {
    en: "The server rejected the decision as malformed.",
    ar: "رفض الخادم القرار لأنه غير صالح البنية.",
  },
  positions_not_in_issue: {
    en: "The selected positions are not part of this issue.",
    ar: "المواضع المحددة ليست جزءًا من هذه المشكلة.",
  },
  waive_not_permitted: {
    en: "Your role may not waive an issue.",
    ar: "لا يسمح دورك بالتنازل عن مشكلة.",
  },
  report_version_conflict: {
    en: "The decisions changed since this screen was loaded. Reload and review again.",
    ar: "تغيّرت القرارات منذ تحميل هذه الشاشة. أعد التحميل وراجع مرة أخرى.",
  },
  report_superseded: {
    en: "A newer quality report exists. Reload and review again.",
    ar: "يوجد تقرير جودة أحدث. أعد التحميل وراجع مرة أخرى.",
  },
  issue_already_decided: {
    en: "This issue already has a decision.",
    ar: "لهذه المشكلة قرار بالفعل.",
  },
  waiver_not_allowed_for_blocking: {
    en: "A blocking issue cannot be waived.",
    ar: "لا يمكن التنازل عن مشكلة مانعة.",
  },
  detector_failure_requires_rerun: {
    en: "A detector failure requires a rerun, not a decision.",
    ar: "فشل أداة الكشف يتطلب إعادة التشغيل، لا قرارًا.",
  },
  evidence_mismatch: {
    en: "The issue evidence changed since this screen was loaded. Reload.",
    ar: "تغيّر دليل المشكلة منذ تحميل هذه الشاشة. أعد التحميل.",
  },
  successor_not_revalidated: {
    en: "The successor dataset has not been revalidated.",
    ar: "لم يُعَد التحقق من مجموعة البيانات اللاحقة.",
  },
  successor_not_later_version: {
    en: "The successor must be a later version of this dataset.",
    ar: "يجب أن تكون مجموعة البيانات اللاحقة إصدارًا أحدث من مجموعة البيانات هذه.",
  },
  idempotency_key_reused: {
    en: "That request key was already used for a different decision.",
    ar: "استُخدم مفتاح الطلب هذا من قبل لقرار مختلف.",
  },
  request_too_large: { en: "The request was too large.", ar: "الطلب كبير جدًا." },
};

/** Closed server vocabularies: an Arabic label for each known value. */
export const VOCAB_0516: Record<string, Msg> = {
  // actions
  exclude: { en: "exclude", ar: "استبعاد" },
  correct: { en: "correct", ar: "تصحيح" },
  new_version: { en: "new_version", ar: "إصدار جديد" },
  waive: { en: "waive", ar: "تنازل" },
  // decision / state
  open: { en: "open", ar: "مفتوحة" },
  resolved: { en: "resolved", ar: "محلولة" },
  waived: { en: "waived", ar: "متنازل عنها" },
  // severity
  blocking: { en: "blocking", ar: "مانعة" },
  warning: { en: "warning", ar: "تحذير" },
  // roles
  ml_engineer: { en: "ml_engineer", ar: "مهندس تعلم آلي" },
  workspace_admin: { en: "workspace_admin", ar: "مسؤول مساحة العمل" },
  organization_admin: { en: "organization_admin", ar: "مسؤول المؤسسة" },
};

export function t0516(key: M0516Key, locale: Locale | string = "en"): string {
  return M0516[key][resolveLocale(String(locale))];
}

/** A known code's message, or null for a code this screen does not know. */
export function error0516(code: string, locale: Locale | string = "en"): string | null {
  return Object.hasOwn(ERRORS_0516, code)
    ? ERRORS_0516[code]![resolveLocale(String(locale))]
    : null;
}

/** A closed-vocabulary value's label, or null when the value is not known (then it is data). */
export function vocab0516(value: string, locale: Locale | string = "en"): string | null {
  return Object.hasOwn(VOCAB_0516, value)
    ? VOCAB_0516[value]![resolveLocale(String(locale))]
    : null;
}
