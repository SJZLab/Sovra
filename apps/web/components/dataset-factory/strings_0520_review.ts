/**
 * FTF-0520-P2 standard system phrases (en + ar; CLAUDE.md "Do without asking") for the review
 * queue screen, and the en + ar text of EVERY review-queue error code of the 05 contract
 * (`x-review-queue-error-status`) plus the RBAC codes. `tests/tasks/test_ftf_0520_p2.py` reads
 * REVIEW_ERRORS from this file and fails on any contract code without both languages.
 */
import { rbacParts } from "../ui/rbac";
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
  recordingStatus: {
    en: "Recording your decision in Argilla…",
    ar: "جارٍ تسجيل قرارك في Argilla…",
  },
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
  syncConfirmTitle: {
    en: "Sync the reviewers with the project's members?",
    ar: "هل تريد مزامنة المراجعين مع أعضاء المشروع؟",
  },
  syncConfirmBody: {
    en: "Reviewers who are no longer project members are removed from the Argilla workspace and their access is revoked. Their recorded decisions stay.",
    ar: "يُزال المراجعون الذين لم يعودوا أعضاء في المشروع من مساحة Argilla ويُلغى وصولهم. تبقى قراراتهم المسجلة.",
  },
  syncConfirm: { en: "Sync and revoke access", ar: "مزامنة وإلغاء الوصول" },
  retryCreate: { en: "Try queueing again", ar: "أعد محاولة الإضافة إلى المراجعة" },
  dismiss: { en: "Dismiss", ar: "إغلاق" },
  unexpectedAnswer: {
    en: "The server gave an answer this screen does not recognise.",
    ar: "أعاد الخادم ردًّا لا تتعرّف عليه هذه الشاشة.",
  },
  unexpectedNext: {
    en: "If this happens again, give this reference to an administrator:",
    ar: "إذا تكرر ذلك، أعطِ هذا المرجع للمسؤول:",
  },
  unexpectedDecisionNext: {
    en: "The record below shows its current state. If this happens again, give this reference to an administrator:",
    ar: "يعرض السجل أدناه حالته الحالية. إذا تكرر ذلك، أعطِ هذا المرجع للمسؤول:",
  },
  reconciling: { en: "Reconciling with Argilla…", ar: "جارٍ المطابقة مع Argilla…" },
  syncing: { en: "Syncing reviewers…", ar: "جارٍ مزامنة المراجعين…" },
  reconciledBefore: { en: "Reconciled:", ar: "تمت المطابقة:" },
  reconciledAfter: { en: "records changed in Argilla.", ar: "سجلات تغيّرت في Argilla." },
  syncedMembers: { en: "Reviewers synced: members", ar: "تمت مزامنة المراجعين: الأعضاء" },
  syncedRemoved: { en: "removed", ar: "المُزالون" },
  syncedRevoked: { en: "revoked", ar: "الملغون" },
  failedAdmin: { en: "The action was not completed.", ar: "لم يكتمل الإجراء." },

  // export (FTF-0520-P3)
  exportHeading: { en: "Export approved records", ar: "تصدير السجلات المعتمدة" },
  exportWhy: {
    en: "An export writes the records reviewers accepted into a new, immutable dataset version. Records changed in Argilla are never exported.",
    ar: "يكتب التصدير السجلات التي قبلها المراجعون في إصدار بيانات جديد غير قابل للتغيير. لا تُصدَّر أبدًا السجلات التي تغيّرت في Argilla.",
  },
  loadingExports: { en: "Loading exports…", ar: "جارٍ تحميل التصديرات…" },
  failedExports: { en: "Could not load the exports.", ar: "تعذر تحميل التصديرات." },
  noExportsTitle: { en: "No export yet", ar: "لا يوجد تصدير بعد" },
  noExportsWhy: {
    en: "Nothing from this queue has been exported.",
    ar: "لم يُصدَّر شيء من هذه القائمة.",
  },
  noExportsAction: {
    en: "An administrator exports the approved records once reviewers have finished.",
    ar: "يصدّر المسؤول السجلات المعتمدة بعد أن ينتهي المراجعون.",
  },
  exportsPartialAfter: {
    en: "exports are shown and more exist.",
    ar: "من التصديرات معروضة وتوجد المزيد.",
  },
  moreExports: { en: "Show more exports", ar: "عرض المزيد من التصديرات" },
  exportsCaption: {
    en: "Exports of this queue into new dataset versions",
    ar: "تصديرات هذه القائمة إلى إصدارات بيانات جديدة",
  },
  colStatus: { en: "Status", ar: "الحالة" },
  colTarget: { en: "Target purpose", ar: "الغرض المستهدف" },
  purposeTraining: { en: "Training", ar: "التدريب" },
  purposeValidation: { en: "Validation", ar: "التحقق" },
  purposeCandidateDevelopment: { en: "Candidate development", ar: "تطوير المرشحين" },
  colName: { en: "New dataset name", ar: "اسم المجموعة الجديدة" },
  colCount: { en: "Records (count)", ar: "السجلات (عدد)" },
  colContentSha: { en: "Content hash (SHA-256)", ar: "بصمة المحتوى" },
  colChanged: { en: "Source changed since export", ar: "تغير المصدر منذ التصدير" },
  colResult: { en: "Resulting dataset", ar: "المجموعة الناتجة" },
  statusCompleted: { en: "Completed", ar: "مكتمل" },
  notRecorded: { en: "Not recorded", ar: "غير مسجل" },
  notApplicable: { en: "Not applicable", ar: "لا ينطبق" },
  no: { en: "No", ar: "لا" },
  openReport: { en: "Open its report", ar: "فتح تقريرها" },
  targetPurpose: { en: "Purpose of the new dataset", ar: "غرض المجموعة الجديدة" },
  targetPurposeHelp: {
    en: "Held-out evaluation data is never created from review.",
    ar: "لا تُنشأ بيانات التقييم المحجوزة أبدًا من المراجعة.",
  },
  datasetName: { en: "Name of the new dataset", ar: "اسم المجموعة الجديدة" },
  datasetNameHelp: { en: "1 to 200 characters.", ar: "من 1 إلى 200 حرف." },
  nameRequired: { en: "Enter a name for the new dataset.", ar: "أدخل اسمًا للمجموعة الجديدة." },
  nameTooLong: {
    en: "The name must be at most 200 characters.",
    ar: "يجب ألا يتجاوز الاسم 200 حرف.",
  },
  exportAction: { en: "Export approved records", ar: "تصدير السجلات المعتمدة" },
  exporting: { en: "Exporting…", ar: "جارٍ التصدير…" },
  exportDone: { en: "Export completed:", ar: "اكتمل التصدير:" },
  exportReplayed: {
    en: "This export had already completed; its stored result is shown.",
    ar: "كان هذا التصدير قد اكتمل بالفعل؛ تُعرض نتيجته المخزنة.",
  },
  exportRecords: { en: "records in", ar: "سجلات في" },
  exportLost: {
    en: "The answer to this export was lost, so it may already have run. Resume sends the same request again: if it ran, its result is shown, and nothing is duplicated.",
    ar: "فُقد الرد على هذا التصدير، لذا ربما يكون قد نُفّذ بالفعل. يُرسل الاستئناف الطلب نفسه مرة أخرى: إن كان قد نُفّذ تظهر نتيجته، ولا يتكرر شيء.",
  },
  resolveFirst: {
    en: "Resume or discard the unfinished export first.",
    ar: "استأنف التصدير غير المكتمل أو تجاهله أولًا.",
  },
  discardAttempt: { en: "Discard this attempt", ar: "تجاهل هذه المحاولة" },
  exportPending: {
    en: "The export is pending: a service did not answer. Resume continues the same export; nothing is duplicated.",
    ar: "التصدير قيد الانتظار: لم تستجب إحدى الخدمات. يُكمل الاستئناف التصدير نفسه دون تكرار.",
  },
  exportUnknown: {
    en: "The answer was lost, so it is not known whether the export ran. Resume sends the same request again; nothing is duplicated.",
    ar: "فُقد الرد، لذا لا يُعرف إن كان التصدير قد تم. يرسل الاستئناف الطلب نفسه مجددًا دون تكرار.",
  },
  resume: { en: "Resume the export", ar: "استئناف التصدير" },
  failedExport: { en: "The export failed.", ar: "فشل التصدير." },
  refusedExport: { en: "The export was not started.", ar: "لم يبدأ التصدير." },
  confirmTitle: { en: "Export the approved records?", ar: "هل تريد تصدير السجلات المعتمدة؟" },
  confirmBodyBefore: {
    en: "This creates a new immutable dataset version named",
    ar: "ينشئ هذا إصدار بيانات جديدًا غير قابل للتغيير باسم",
  },
  confirmBodyMiddle: { en: "for the purpose", ar: "للغرض" },
  confirmBodyAfter: {
    en: "It cannot be edited or deleted afterwards.",
    ar: "لا يمكن تعديله أو حذفه بعد ذلك.",
  },
  confirmExport: { en: "Export", ar: "تصدير" },
  keep: { en: "Cancel", ar: "إلغاء" },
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
  argilla_capacity_exhausted: {
    en: "Too many review requests are running right now. Nothing was changed.",
    ar: "يجري الآن عدد كبير جدًا من طلبات المراجعة. لم يتغير شيء.",
    next_en: "Wait a few seconds, then try again.",
    next_ar: "انتظر بضع ثوانٍ ثم حاول مرة أخرى.",
  },
  argilla_binding_changed: {
    en: "The Argilla connection settings changed while this was being sent. Nothing was saved.",
    ar: "تغيّرت إعدادات الاتصال بـ Argilla أثناء الإرسال. لم يُحفظ شيء.",
    next_en: "Try again; it will use the new settings.",
    next_ar: "حاول مرة أخرى؛ ستُستخدم الإعدادات الجديدة.",
  },
  reviewer_identity_orphaned: {
    en: "Your reviewer account in Argilla could not be linked. Nothing was saved.",
    ar: "تعذّر ربط حساب المراجع الخاص بك في Argilla. لم يُحفظ شيء.",
    next_en: "Ask an administrator to resolve the Argilla account; retrying will not help.",
    next_ar: "اطلب من المسؤول معالجة حساب Argilla؛ إعادة المحاولة لن تفيد.",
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
  dataset_version_conflict: {
    en: "Another dataset version was created at the same moment.",
    ar: "أُنشئ إصدار بيانات آخر في اللحظة نفسها.",
    next_en: "Resume the export; it continues where it stopped.",
    next_ar: "استأنف التصدير؛ فهو يكمل من حيث توقف.",
  },
  duplicate_export: {
    en: "These approved records were already exported.",
    ar: "صُدّرت هذه السجلات المعتمدة بالفعل.",
    next_en: "Use the earlier export listed below.",
    next_ar: "استخدم التصدير السابق المدرج أدناه.",
  },
  export_in_progress: {
    en: "Another export of this queue is running.",
    ar: "يجري تصدير آخر لهذه القائمة.",
    next_en: "Wait for it to finish, then reload.",
    next_ar: "انتظر حتى ينتهي ثم أعد التحميل.",
  },
  export_not_found: {
    en: "The export was not found.",
    ar: "لم يُعثر على التصدير.",
    next_en: "Reload the exports.",
    next_ar: "أعد تحميل التصديرات.",
  },
  export_source_changed: {
    en: "The queued records no longer match the dataset.",
    ar: "لم تعد السجلات المدرجة تطابق مجموعة البيانات.",
    next_en: "Queue a new dataset version for review.",
    next_ar: "أدرج إصدار بيانات جديدًا للمراجعة.",
  },
  export_source_drift: {
    en: "A record changed in Argilla after queueing.",
    ar: "تغيّر سجل في Argilla بعد الإدراج.",
    next_en: "Reconcile the queue; records changed in Argilla cannot be exported.",
    next_ar: "طابق القائمة؛ لا يمكن تصدير السجلات المتغيرة في Argilla.",
  },
  export_too_large: {
    en: "The export is too large.",
    ar: "التصدير كبير جدًا.",
    next_en: "Review a smaller dataset version.",
    next_ar: "راجع إصدار بيانات أصغر.",
  },
  idempotency_key_reused: {
    en: "That attempt was already used for a different export.",
    ar: "استُخدمت هذه المحاولة بالفعل لتصدير مختلف.",
    next_en: "Start a new export.",
    next_ar: "ابدأ تصديرًا جديدًا.",
  },
  invalid_idempotency_key: {
    en: "The request was refused.",
    ar: "رُفض الطلب.",
    next_en: "Reload and start a new export.",
    next_ar: "أعد التحميل وابدأ تصديرًا جديدًا.",
  },
  no_approved_records: {
    en: "No record has been accepted yet.",
    ar: "لم يُقبل أي سجل بعد.",
    next_en: "Accept at least one record, then export.",
    next_ar: "اقبل سجلًا واحدًا على الأقل ثم صدّر.",
  },
  purpose_not_granted: {
    en: "The source does not grant that purpose.",
    ar: "لا يفوّض المصدر هذا الغرض.",
    next_en: "Choose a purpose the source connection grants, or ask an administrator to grant it.",
    next_ar: "اختر غرضًا يفوّضه اتصال المصدر، أو اطلب من المسؤول تفويضه.",
  },
  sealed_content_refused: {
    en: "The records overlap held-out evaluation data.",
    ar: "تتداخل السجلات مع بيانات التقييم المحجوزة.",
    next_en: "Ask an administrator; held-out data is never used for training.",
    next_ar: "اطلب من المسؤول؛ لا تُستخدم البيانات المحجوزة للتدريب أبدًا.",
  },
  split_role_conflict: {
    en: "The records belong to another split role.",
    ar: "تنتمي السجلات إلى دور تقسيم آخر.",
    next_en: "Choose a purpose that matches the locked split.",
    next_ar: "اختر غرضًا يطابق التقسيم المقفل.",
  },
  storage_rejected: {
    en: "Dataset storage refused the file.",
    ar: "رفض تخزين البيانات الملف.",
    next_en: "Ask an administrator to check dataset storage.",
    next_ar: "اطلب من المسؤول التحقق من تخزين البيانات.",
  },
  target_purpose_refused: {
    en: "That purpose cannot be the target of an export.",
    ar: "لا يمكن أن يكون هذا الغرض هدفًا للتصدير.",
    next_en: "Choose training, validation or candidate development.",
    next_ar: "اختر التدريب أو التحقق أو تطوير المرشحين.",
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
  // FTF-UX07 (N1): an access refusal is the shared text, as its reason and its next step.
  const access = rbacParts(code, locale);
  if (access !== null) return access;
  if (!Object.hasOwn(REVIEW_ERRORS, code)) return null;
  const m = REVIEW_ERRORS[code]!;
  return locale === "ar" ? { reason: m.ar, next: m.next_ar } : { reason: m.en, next: m.next_en };
}
