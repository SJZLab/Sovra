/**
 * FTF-0520-P2 standard system phrases (en + ar; CLAUDE.md "Do without asking") for the review
 * queue screen, and the en + ar text of EVERY review-queue error code of the 05 contract
 * (`x-review-queue-error-status`) plus the RBAC codes. `tests/tasks/test_ftf_0520_p2.py` reads
 * REVIEW_ERRORS from this file and fails on any contract code without both languages.
 */
import type { Locale } from "../ui/phrases";

type Msg = { en: string; ar: string };

export const MR = {
  title: { en: "Dataset review", ar: "مراجعة مجموعة البيانات" },
  home: { en: "Sovra Factory", ar: "مصنع سوفرا" },
  report: { en: "Dataset report", ar: "تقرير مجموعة البيانات" },
  intro: {
    en: "Reviewers accept or reject each record here. Argilla stores the review; Sovra records who decided what.",
    ar: "يقبل المراجعون كل سجل أو يرفضونه هنا. يخزن Argilla المراجعة ويسجل سوفرا من قرر ماذا.",
  },
  reload: { en: "Reload", ar: "إعادة التحميل" },
  malformed: {
    en: "The server's reply could not be read. Nothing was changed.",
    ar: "تعذرت قراءة رد الخادم. لم يتغير شيء.",
  },

  // queue
  queueHeading: { en: "Review queue", ar: "قائمة المراجعة" },
  loadingQueue: {
    en: "Looking for this dataset's review queue…",
    ar: "جارٍ البحث عن قائمة مراجعة هذه المجموعة…",
  },
  failedQueue: { en: "Could not load the review queue.", ar: "تعذر تحميل قائمة المراجعة." },
  noQueueTitle: { en: "Not queued for review", ar: "غير مدرجة للمراجعة" },
  noQueueWhy: {
    en: "Queueing sends this dataset version's records to Argilla for review. It needs an approved field mapping and no blocking quality issue.",
    ar: "يرسل الإدراج سجلات هذا الإصدار إلى Argilla للمراجعة. يتطلب ذلك ربط حقول معتمدًا وعدم وجود مشكلة جودة مانعة.",
  },
  queueAction: { en: "Queue for review", ar: "إدراج للمراجعة" },
  queueing: { en: "Queueing in Argilla…", ar: "جارٍ الإدراج في Argilla…" },
  failedCreate: { en: "The dataset was not queued.", ar: "لم تُدرج مجموعة البيانات." },
  partialBefore: { en: "Partial: the first", ar: "جزئي: تم فحص أول" },
  queuesPartialAfter: {
    en: "review queues were scanned without finding this dataset, and more exist.",
    ar: "من قوائم المراجعة دون العثور على هذه المجموعة، وتوجد المزيد.",
  },
  checkMoreQueues: { en: "Check more review queues", ar: "فحص المزيد من قوائم المراجعة" },
  building: {
    en: "the queue is still being built in Argilla",
    ar: "لا تزال القائمة قيد البناء في Argilla",
  },
  buildingNext: {
    en: "Finish building: the server resumes from where it stopped.",
    ar: "أكمل البناء: يستأنف الخادم من حيث توقف.",
  },
  finishBuilding: { en: "Finish building", ar: "إكمال البناء" },
  ready: { en: "Ready for review", ar: "جاهزة للمراجعة" },
  records: { en: "Records (count)", ar: "السجلات (عدد)" },

  // items
  itemsHeading: { en: "Records to review", ar: "السجلات المطلوب مراجعتها" },
  loadingItems: { en: "Reading the records from Argilla…", ar: "جارٍ قراءة السجلات من Argilla…" },
  refreshingItems: {
    en: "Updating the records from Argilla…",
    ar: "جارٍ تحديث السجلات من Argilla…",
  },
  failedItems: { en: "Could not load the records.", ar: "تعذر تحميل السجلات." },
  noItemsTitle: { en: "No records in this queue", ar: "لا توجد سجلات في هذه القائمة" },
  noItemsWhy: {
    en: "The queue holds no record to review.",
    ar: "لا تحتوي القائمة على سجل للمراجعة.",
  },
  noItemsAction: {
    en: "Reload once the queue has finished building.",
    ar: "أعد التحميل بعد اكتمال بناء القائمة.",
  },
  itemsPartialAfter: {
    en: "records are shown and more exist.",
    ar: "من السجلات معروضة وتوجد المزيد.",
  },
  moreItems: { en: "Show more records", ar: "عرض المزيد من السجلات" },
  position: { en: "Record", ar: "السجل" },
  maskedBefore: { en: "Hidden for your role", ar: "مخفي لدورك" },
  maskedChars: { en: "characters", ar: "حرفًا" },
  maskedNext: {
    en: "Your role may not see this dataset's values, so you cannot review it. Ask a workspace admin to review it.",
    ar: "لا يسمح دورك برؤية قيم هذه المجموعة، لذا لا يمكنك مراجعتها. اطلب من مسؤول مساحة العمل مراجعتها.",
  },
  noText: { en: "Text not available", ar: "النص غير متاح" },
  drift: {
    en: "the record changed in Argilla after queueing",
    ar: "تغيّر السجل في Argilla بعد الإدراج",
  },
  driftNext: {
    en: "Ask an administrator to reconcile the queue; a drifted record cannot be decided or exported.",
    ar: "اطلب من المسؤول مطابقة القائمة؛ لا يمكن البت في سجل متغير أو تصديره.",
  },
  yourDecision: { en: "Your decision:", ar: "قرارك:" },
  noDecisionYet: { en: "Not decided yet", ar: "لم يُبت فيه بعد" },
  version: { en: "version", ar: "الإصدار" },
  decisionLegend: { en: "Decision", ar: "القرار" },
  accept: { en: "Accept", ar: "قبول" },
  reject: { en: "Reject", ar: "رفض" },
  rationale: { en: "Rationale", ar: "المبرر" },
  rationaleHelp: {
    en: "Why you decided this. Up to 2000 characters.",
    ar: "سبب قرارك. حتى 2000 حرف.",
  },
  rationaleTooLong: {
    en: "The rationale must be at most 2000 characters.",
    ar: "يجب ألا يتجاوز المبرر 2000 حرف.",
  },
  chooseDecision: { en: "Choose Accept or Reject.", ar: "اختر قبول أو رفض." },
  recordDecision: { en: "Record decision", ar: "تسجيل القرار" },
  changeDecision: { en: "Change decision", ar: "تغيير القرار" },
  recording: { en: "Recording…", ar: "جارٍ التسجيل…" },
  recorded: { en: "Decision recorded:", ar: "تم تسجيل القرار:" },
  failedRespond: { en: "The decision was not recorded.", ar: "لم يُسجَّل القرار." },
  conflict: {
    en: "This decision changed since you loaded it. The record was reloaded; review it again.",
    ar: "تغيّر هذا القرار منذ تحميله. أعيد تحميل السجل؛ راجعه مجددًا.",
  },
  unknownOutcome: {
    en: "The answer was lost, so it is not known whether the decision was recorded. The record was reloaded; check it before trying again.",
    ar: "فُقد الرد، لذا لا يُعرف إن كان القرار قد سُجّل. أعيد تحميل السجل؛ تحقق منه قبل المحاولة مجددًا.",
  },
  unbound: {
    en: "The server's answer does not confirm this decision. The record was reloaded; check it before trying again.",
    ar: "رد الخادم لا يؤكد هذا القرار. أعيد تحميل السجل؛ تحقق منه قبل المحاولة مجددًا.",
  },

  // admin (FTF-0520-P2a role read; render-only)
  adminHeading: { en: "Administration", ar: "الإدارة" },
  adminWhy: {
    en: "Reconcile checks Argilla for records changed outside Sovra; a changed record cannot be exported. Sync applies current roles to the reviewers.",
    ar: "تتحقق المطابقة من Argilla بحثًا عن سجلات تغيّرت خارج سوفرا؛ ولا يمكن تصدير سجل متغير. وتطبّق المزامنة الأدوار الحالية على المراجعين.",
  },
  adminHidden: {
    en: "Administration actions are hidden because your role could not be read. Reload to try again.",
    ar: "إجراءات الإدارة مخفية لأنه تعذرت قراءة دورك. أعد التحميل للمحاولة مجددًا.",
  },
  reconcile: { en: "Reconcile with Argilla", ar: "المطابقة مع Argilla" },
  syncReviewers: { en: "Sync reviewers", ar: "مزامنة المراجعين" },
  reconciling: { en: "Reconciling with Argilla…", ar: "جارٍ المطابقة مع Argilla…" },
  syncing: { en: "Syncing reviewers…", ar: "جارٍ مزامنة المراجعين…" },
  reconciledBefore: { en: "Reconciled:", ar: "تمت المطابقة:" },
  reconciledAfter: { en: "records changed in Argilla.", ar: "سجلات تغيّرت في Argilla." },
  syncedMembers: { en: "Reviewers synced: members", ar: "تمت مزامنة المراجعين: الأعضاء" },
  syncedRemoved: { en: "removed", ar: "المُزالون" },
  syncedRevoked: { en: "revoked", ar: "الملغون" },
  failedAdmin: { en: "The action was not completed.", ar: "لم يكتمل الإجراء." },
} satisfies Record<string, Msg>;

export type MRKey = keyof typeof MR;

export function tR(key: MRKey, locale: Locale): string {
  return locale === "ar" ? MR[key].ar : MR[key].en;
}

/** Reason + what to do next, for every code the review-queue routes and RBAC can answer. */
export const REVIEW_ERRORS: Record<
  string,
  { en: string; ar: string; next_en: string; next_ar: string }
> = {
  not_authenticated: {
    en: "You are not signed in.",
    ar: "لم تسجّل الدخول.",
    next_en: "Sign in from the front door, then come back.",
    next_ar: "سجّل الدخول من الصفحة الرئيسية ثم عُد.",
  },
  role_not_authorized: {
    en: "Your role cannot do this.",
    ar: "دورك لا يسمح بهذا.",
    next_en: "Ask an organization admin for the needed role.",
    next_ar: "اطلب من مسؤول المؤسسة الدور اللازم.",
  },
  tenant_mismatch: {
    en: "This belongs to another organization.",
    ar: "هذا يخص مؤسسة أخرى.",
    next_en: "Open it from your own organization.",
    next_ar: "افتحه من مؤسستك.",
  },
  not_found: {
    en: "It was not found, or your role may not see it.",
    ar: "لم يُعثر عليه، أو أن دورك لا يسمح برؤيته.",
    next_en: "Check the dataset ID on the front door.",
    next_ar: "تحقق من معرّف مجموعة البيانات في الصفحة الرئيسية.",
  },
  dataset_not_found: {
    en: "The dataset was not found.",
    ar: "لم يُعثر على مجموعة البيانات.",
    next_en: "Check the dataset ID on the front door.",
    next_ar: "تحقق من معرّف مجموعة البيانات في الصفحة الرئيسية.",
  },
  queue_not_found: {
    en: "The review queue was not found.",
    ar: "لم يُعثر على قائمة المراجعة.",
    next_en: "Reload to look for the queue again.",
    next_ar: "أعد التحميل للبحث عن القائمة مجددًا.",
  },
  review_item_not_found: {
    en: "This record is not in the queue.",
    ar: "هذا السجل ليس في القائمة.",
    next_en: "Reload the records.",
    next_ar: "أعد تحميل السجلات.",
  },
  invalid_body: {
    en: "The request was refused as malformed.",
    ar: "رُفض الطلب لأنه غير صالح.",
    next_en: "Reload and try again.",
    next_ar: "أعد التحميل وحاول مجددًا.",
  },
  invalid_request: {
    en: "The request was refused.",
    ar: "رُفض الطلب.",
    next_en: "Check the decision and rationale, then try again.",
    next_ar: "تحقق من القرار والمبرر ثم حاول مجددًا.",
  },
  invalid_limit: {
    en: "The page size was refused.",
    ar: "رُفض حجم الصفحة.",
    next_en: "Reload.",
    next_ar: "أعد التحميل.",
  },
  invalid_after: {
    en: "The page position was refused.",
    ar: "رُفض موضع الصفحة.",
    next_en: "Reload.",
    next_ar: "أعد التحميل.",
  },
  request_too_large: {
    en: "The request was too large.",
    ar: "الطلب كبير جدًا.",
    next_en: "Shorten the rationale and try again.",
    next_ar: "اختصر المبرر ثم حاول مجددًا.",
  },
  argilla_not_configured: {
    en: "Argilla review is not set up for this organization.",
    ar: "مراجعة Argilla غير مُعدّة لهذه المؤسسة.",
    next_en: "Ask an organization admin to bind an Argilla workspace to this organization.",
    next_ar: "اطلب من مسؤول المؤسسة ربط مساحة عمل Argilla بهذه المؤسسة.",
  },
  argilla_credential_unavailable: {
    en: "The Argilla credential could not be read.",
    ar: "تعذرت قراءة بيانات اعتماد Argilla.",
    next_en: "Ask an organization admin to check the Argilla credential in the secret store.",
    next_ar: "اطلب من مسؤول المؤسسة التحقق من بيانات اعتماد Argilla في مخزن الأسرار.",
  },
  argilla_unavailable: {
    en: "Argilla did not answer. Nothing was changed.",
    ar: "لم يستجب Argilla. لم يتغير شيء.",
    next_en: "Try again in a few minutes.",
    next_ar: "حاول مجددًا بعد بضع دقائق.",
  },
  argilla_rejected: {
    en: "Argilla refused the change.",
    ar: "رفض Argilla التغيير.",
    next_en: "Reload the records and try again; if it repeats, ask an administrator.",
    next_ar: "أعد تحميل السجلات وحاول مجددًا؛ وإن تكرر ذلك فاطلب من المسؤول.",
  },
  storage_not_configured: {
    en: "Dataset storage is not set up.",
    ar: "تخزين البيانات غير مُعدّ.",
    next_en: "Ask an administrator to configure dataset storage.",
    next_ar: "اطلب من المسؤول إعداد تخزين البيانات.",
  },
  storage_unavailable: {
    en: "Dataset storage did not answer.",
    ar: "لم يستجب تخزين البيانات.",
    next_en: "Try again in a few minutes.",
    next_ar: "حاول مجددًا بعد بضع دقائق.",
  },
  source_unreadable: {
    en: "The dataset file could not be read.",
    ar: "تعذرت قراءة ملف مجموعة البيانات.",
    next_en: "Try again in a few minutes; if it repeats, ask an administrator.",
    next_ar: "حاول مجددًا بعد بضع دقائق؛ وإن تكرر ذلك فاطلب من المسؤول.",
  },
  mapping_not_found: {
    en: "This dataset has no approved field mapping.",
    ar: "لا يوجد لهذه المجموعة ربط حقول معتمد.",
    next_en: "Approve a field mapping for this dataset first.",
    next_ar: "اعتمد ربط حقول لهذه المجموعة أولًا.",
  },
  mapping_reapproval_required: {
    en: "The field mapping must be approved again.",
    ar: "يجب اعتماد ربط الحقول مجددًا.",
    next_en: "Open the field mapping and approve it again.",
    next_ar: "افتح ربط الحقول واعتمده مجددًا.",
  },
  mapping_tampered: {
    en: "The stored field mapping failed its integrity check.",
    ar: "فشل ربط الحقول المخزن في فحص السلامة.",
    next_en: "Ask an administrator; propose and approve a new mapping version.",
    next_ar: "اطلب من المسؤول؛ اقترح إصدار ربط جديدًا واعتمده.",
  },
  grant_changed: {
    en: "The source no longer grants this dataset's purpose.",
    ar: "لم يعد المصدر يفوّض غرض هذه المجموعة.",
    next_en: "Ask an administrator to restore the grant on the source connection.",
    next_ar: "اطلب من المسؤول استعادة التفويض على اتصال المصدر.",
  },
  sealed_purpose_refused: {
    en: "Held-out evaluation data is never sent for review.",
    ar: "لا تُرسل بيانات التقييم المحجوزة للمراجعة أبدًا.",
    next_en: "Review a training, validation or candidate-development dataset instead.",
    next_ar: "راجع مجموعة بيانات تدريب أو تحقق أو تطوير مرشحين بدلًا من ذلك.",
  },
  quality_not_clear: {
    en: "The quality report has blocking issues or is missing.",
    ar: "تقرير الجودة به مشكلات مانعة أو غير موجود.",
    next_en: "Resolve the blocking quality issues, then queue again.",
    next_ar: "عالج مشكلات الجودة المانعة ثم أعد الإدراج.",
  },
  dataset_already_split: {
    en: "This dataset version is already in a locked split.",
    ar: "هذا الإصدار جزء من تقسيم مقفل بالفعل.",
    next_en: "Review a new dataset version instead.",
    next_ar: "راجع إصدار بيانات جديدًا بدلًا من ذلك.",
  },
  no_records: {
    en: "The dataset has no record to review.",
    ar: "لا يحتوي الملف على سجل للمراجعة.",
    next_en: "Check the field mapping preview counts.",
    next_ar: "تحقق من أعداد معاينة ربط الحقول.",
  },
  queue_too_large: {
    en: "The dataset is too large for one review queue.",
    ar: "مجموعة البيانات أكبر من قائمة مراجعة واحدة.",
    next_en: "Split the data into smaller dataset versions.",
    next_ar: "قسّم البيانات إلى إصدارات أصغر.",
  },
  record_not_renderable: {
    en: "A record cannot be shown for review.",
    ar: "لا يمكن عرض أحد السجلات للمراجعة.",
    next_en: "Check the field mapping, then queue again.",
    next_ar: "تحقق من ربط الحقول ثم أعد الإدراج.",
  },
  record_too_large_for_review: {
    en: "A record is too large to review.",
    ar: "أحد السجلات أكبر من أن يُراجع.",
    next_en: "Exclude the oversized record in a new dataset version.",
    next_ar: "استبعد السجل الكبير في إصدار بيانات جديد.",
  },
  scope_not_found: {
    en: "This project has no Argilla review workspace.",
    ar: "لا توجد لهذا المشروع مساحة عمل مراجعة في Argilla.",
    next_en: "Ask an organization admin to set up the review workspace.",
    next_ar: "اطلب من مسؤول المؤسسة إعداد مساحة عمل المراجعة.",
  },
  source_changed: {
    en: "The dataset changed while it was being queued.",
    ar: "تغيّرت مجموعة البيانات أثناء إدراجها.",
    next_en: "Reload, then queue again.",
    next_ar: "أعد التحميل ثم أعد الإدراج.",
  },
  queue_source_changed: {
    en: "The queue no longer matches its dataset.",
    ar: "لم تعد القائمة تطابق مجموعة بياناتها.",
    next_en: "Ask an administrator; queue a new dataset version.",
    next_ar: "اطلب من المسؤول؛ أدرج إصدار بيانات جديدًا.",
  },
  queue_not_ready: {
    en: "The queue is still being built.",
    ar: "لا تزال القائمة قيد البناء.",
    next_en: "Use Finish building, then try again.",
    next_ar: "استخدم إكمال البناء ثم حاول مجددًا.",
  },
  review_item_drift: {
    en: "The record changed in Argilla after queueing.",
    ar: "تغيّر السجل في Argilla بعد الإدراج.",
    next_en: "Ask an administrator to reconcile the queue.",
    next_ar: "اطلب من المسؤول مطابقة القائمة.",
  },
  review_version_conflict: {
    en: "This decision changed since you loaded it.",
    ar: "تغيّر هذا القرار منذ تحميله.",
    next_en: "The record was reloaded; review it again.",
    next_ar: "أعيد تحميل السجل؛ راجعه مجددًا.",
  },
  response_author_mismatch: {
    en: "The response in Argilla belongs to someone else.",
    ar: "الاستجابة في Argilla تخص شخصًا آخر.",
    next_en: "Ask an administrator to reconcile the queue.",
    next_ar: "اطلب من المسؤول مطابقة القائمة.",
  },
  reviewer_not_authorized: {
    en: "Your role may not see this dataset's values, so it cannot review them.",
    ar: "لا يسمح دورك برؤية قيم هذه المجموعة، لذا لا يمكنه مراجعتها.",
    next_en: "Ask a workspace admin to review this dataset.",
    next_ar: "اطلب من مسؤول مساحة العمل مراجعة هذه المجموعة.",
  },
  reviewer_revoked: {
    en: "Your reviewer access was revoked.",
    ar: "أُلغي وصولك كمراجع.",
    next_en: "Ask an organization admin to restore your role.",
    next_ar: "اطلب من مسؤول المؤسسة استعادة دورك.",
  },
  internal_error: {
    en: "The server failed.",
    ar: "تعطل الخادم.",
    next_en: "Try again; if it repeats, ask an administrator.",
    next_ar: "حاول مجددًا؛ وإن تكرر ذلك فاطلب من المسؤول.",
  },
};

/** Codes that mean "this cannot work until someone changes a setup": shown as Blocked — reason. */
export const BLOCKING_CODES = new Set([
  "argilla_not_configured",
  "argilla_credential_unavailable",
  "storage_not_configured",
  "scope_not_found",
  "mapping_not_found",
  "mapping_reapproval_required",
  "mapping_tampered",
  "grant_changed",
  "sealed_purpose_refused",
  "quality_not_clear",
  "dataset_already_split",
  "queue_source_changed",
  "reviewer_not_authorized",
  "reviewer_revoked",
  "role_not_authorized",
]);

export function reviewError(code: string, locale: Locale): { reason: string; next: string } | null {
  if (!Object.hasOwn(REVIEW_ERRORS, code)) return null;
  const m = REVIEW_ERRORS[code]!;
  return locale === "ar" ? { reason: m.ar, next: m.next_ar } : { reason: m.en, next: m.next_en };
}
