// FTF-H012-P6: the ingestion panel on the source screen, in English and Arabic.
//
// Standard system phrases only: labels, buttons, state words (FINE_TUNING_FACTORY_RELEASE_1.md
// section 72.2), status lines and the API's typed refusal and failure codes. `{name}` placeholders
// are filled by the panel; server data is isolated in <bdi>.
import type { Locale } from "../ui/phrases";
import { ERRORS_0501 } from "./strings_0501";

export type Msg = { en: string; ar: string };

export const MH012P6 = {
  heading: { en: "Imports from this source", ar: "عمليات الاستيراد من هذا المصدر" },
  uploadNote: {
    en: "A direct-upload connection is not imported from; upload files to it instead.",
    ar: "لا يُستورد من اتصال الرفع المباشر؛ ارفع الملفات إليه بدلًا من ذلك.",
  },
  startHeading: { en: "Start an import", ar: "بدء استيراد" },
  datasetName: { en: "Dataset name", ar: "اسم مجموعة البيانات" },
  datasetNameHelp: {
    en: "The import becomes the next version of this dataset.",
    ar: "يصبح الاستيراد الإصدار التالي من مجموعة البيانات هذه.",
  },
  purpose: { en: "Purpose", ar: "الغرض" },
  start: { en: "Start import", ar: "بدء الاستيراد" },
  drivesNote: {
    en: "The import advances while this page is open, one bounded step at a time. If you leave, it stays where it stopped and you can continue it later.",
    ar: "يتقدم الاستيراد ما دامت هذه الصفحة مفتوحة، خطوة محدودة في كل مرة. إذا غادرت، يبقى حيث توقف ويمكنك متابعته لاحقًا.",
  },
  listHeading: { en: "Past imports", ar: "عمليات الاستيراد السابقة" },
  listEmpty: {
    en: "No imports from this source yet. Start one above.",
    ar: "لا توجد عمليات استيراد من هذا المصدر بعد. ابدأ واحدة أعلاه.",
  },
  listLoading: { en: "Loading imports…", ar: "جارٍ تحميل عمليات الاستيراد…" },
  open: { en: "Show {name}", ar: "عرض {name}" },
  detailHeading: { en: "Import: {name}", ar: "الاستيراد: {name}" },
  state: { en: "State", ar: "الحالة" },
  stateRunning: { en: "Running", ar: "قيد التشغيل" },
  stateInProgress: { en: "In progress", ar: "قيد التقدم" },
  stateBlocked: { en: "Blocked — {reason}", ar: "متوقف — {reason}" },
  stateWaiting: {
    en: "Waiting until {time} — the source asked to slow down",
    ar: "بانتظار {time} — طلب المصدر الإبطاء",
  },
  // FTF-LOOP-2-T-W: a step recorded blocked for a busy database waits too, for its own reason.
  stateWaitingBusy: {
    en: "Waiting until {time} — the service was busy",
    ar: "بانتظار {time} — كانت الخدمة مشغولة",
  },
  stateCancelling: { en: "Cancelling", ar: "جارٍ الإلغاء" },
  stateCompleted: { en: "Completed", ar: "مكتمل" },
  stateFailed: { en: "Failed — {reason}", ar: "فشل — {reason}" },
  stateCancelled: { en: "Cancelled", ar: "ملغى" },
  partsStored: { en: "Parts stored", ar: "الأجزاء المخزنة" },
  bytesWritten: { en: "Bytes written", ar: "البايتات المكتوبة" },
  sourceObjects: {
    en: "Source records or objects (at capture)",
    ar: "سجلات المصدر أو كائناته (عند الالتقاط)",
  },
  sourceBytes: { en: "Source bytes (at capture)", ar: "بايتات المصدر (عند الالتقاط)" },
  stalledSteps: { en: "Steps that stored nothing", ar: "خطوات لم تخزّن شيئًا" },
  duplicatesDropped: { en: "Duplicate records dropped", ar: "السجلات المكررة المحذوفة" },
  startedAt: { en: "Started", ar: "بدأ" },
  lastUpdated: { en: "Last updated", ar: "آخر تحديث" },
  notYetUpdated: { en: "not yet", ar: "ليس بعد" },
  openDataset: { en: "Open dataset version {n}", ar: "فتح إصدار مجموعة البيانات {n}" },
  continue: { en: "Continue import", ar: "متابعة الاستيراد" },
  pause: { en: "Pause", ar: "إيقاف مؤقت" },
  paused: {
    en: "Paused. Nothing is read until you continue.",
    ar: "متوقف مؤقتًا. لا يُقرأ شيء حتى تتابع.",
  },
  cancel: { en: "Cancel import", ar: "إلغاء الاستيراد" },
  cancelTitle: { en: "Cancel this import?", ar: "هل تريد إلغاء هذا الاستيراد؟" },
  cancelConfirmText: {
    en: "Everything read so far is discarded and no dataset version is created.",
    ar: "يُتجاهل كل ما قُرئ حتى الآن ولا يُنشأ أي إصدار لمجموعة البيانات.",
  },
  nameTooLong: {
    en: "Dataset name must be at most {max} characters.",
    ar: "يجب ألا يزيد اسم مجموعة البيانات على {max} حرفًا.",
  },
  cancelConfirm: { en: "Yes, cancel the import", ar: "نعم، ألغِ الاستيراد" },
  cancelKeep: { en: "Keep importing", ar: "إبقاء الاستيراد" },
  anotherStep: {
    en: "Another step of this import is running elsewhere; this page will check again.",
    ar: "تعمل خطوة أخرى من هذا الاستيراد في مكان آخر؛ ستتحقق هذه الصفحة مجددًا.",
  },
  // FTF-LOOP-2-T-W: the API answered 503 database_busy to a step; the step changed nothing.
  busyRetrying: {
    en: "The service is busy right now; this page will try the step again in a few seconds.",
    ar: "الخدمة مشغولة الآن؛ ستعيد هذه الصفحة محاولة الخطوة خلال بضع ثوانٍ.",
  },
  retry: { en: "Try again", ar: "إعادة المحاولة" },
  blockedStopped: {
    en: "The import stopped because the source could not be read. Choose Continue import to try again.",
    ar: "توقف الاستيراد لأنه تعذرت قراءة المصدر. اختر «متابعة الاستيراد» للمحاولة مرة أخرى.",
  },
} satisfies Record<string, Msg>;

export type MH012P6Key = keyof typeof MH012P6;

export function t6(
  key: MH012P6Key,
  locale: Locale,
  vars?: Record<string, string | number>,
): string {
  const words: Msg = MH012P6[key];
  let text = locale === "ar" ? words.ar : words.en;
  for (const [name, value] of Object.entries(vars ?? {})) {
    text = text.split(`{${name}}`).join(String(value));
  }
  return text;
}

// The ingestion API's typed codes (FTF-H012-P1..P4): refusals of a request, and the reason a run
// ended blocked or failed. FTF-0501's finalize verdicts are reused from its own table.
export const INGESTION_CODES: Readonly<Record<string, Msg>> = {
  invalid_body: {
    en: "The request was not valid. Check the dataset name and purpose.",
    ar: "الطلب غير صالح. تحقق من اسم مجموعة البيانات والغرض.",
  },
  request_too_large: { en: "The request was too large.", ar: "الطلب كبير جدًا." },
  idempotency_key_required: {
    en: "The request was missing its retry key; try again.",
    ar: "افتقد الطلب مفتاح إعادة المحاولة؛ حاول مجددًا.",
  },
  idempotency_key_invalid: {
    en: "The request's retry key was not valid; try again.",
    ar: "مفتاح إعادة المحاولة في الطلب غير صالح؛ حاول مجددًا.",
  },
  idempotency_key_reused: {
    en: "This import was already started with other settings. Change the name or purpose to start a new one.",
    ar: "بدأ هذا الاستيراد مسبقًا بإعدادات أخرى. غيّر الاسم أو الغرض لبدء استيراد جديد.",
  },
  purpose_forbidden: {
    en: "Your role may not import data for held-out evaluation.",
    ar: "لا يسمح دورك باستيراد بيانات للتقييم المحجوز.",
  },
  purpose_not_granted: {
    en: "This source is not approved for that purpose. Choose one of its approved purposes.",
    ar: "هذا المصدر غير معتمد لهذا الغرض. اختر أحد أغراضه المعتمدة.",
  },
  not_found: {
    en: "The source or import could not be found.",
    ar: "تعذر العثور على المصدر أو الاستيراد.",
  },
  connector_not_available: {
    en: "The Factory cannot read from this source type yet.",
    ar: "لا يستطيع المصنع القراءة من نوع المصدر هذا بعد.",
  },
  not_an_ingestion_source: {
    en: "A direct-upload connection is not imported from; upload files to it instead.",
    ar: "لا يُستورد من اتصال الرفع المباشر؛ ارفع الملفات إليه بدلًا من ذلك.",
  },
  ingestion_in_progress: {
    en: "Another step of this import is running; this page will check again.",
    ar: "تعمل خطوة أخرى من هذا الاستيراد؛ ستتحقق هذه الصفحة مجددًا.",
  },
  idempotency_key_conflict: {
    en: "Another page started this import at the same moment. Open it from the list below.",
    ar: "بدأت صفحة أخرى هذا الاستيراد في اللحظة نفسها. افتحه من القائمة أدناه.",
  },
  ingestion_cancelled: {
    en: "This import was cancelled; nothing from it was published.",
    ar: "أُلغي هذا الاستيراد؛ ولم يُنشر أي شيء منه.",
  },
  ingestion_not_cancellable: {
    en: "This import has already finished or is already being cancelled, so it cannot be cancelled.",
    ar: "انتهى هذا الاستيراد أو يجري إلغاؤه بالفعل، لذا لا يمكن إلغاؤه.",
  },
  lease_lost: {
    en: "Another step took over this import; this page will check again.",
    ar: "تولت خطوة أخرى هذا الاستيراد؛ ستتحقق هذه الصفحة مجددًا.",
  },
  invalid_limit: { en: "The list request was not valid.", ar: "طلب القائمة غير صالح." },
  // Source verdicts and outages.
  source_config_invalid: {
    en: "The source settings are not valid for this source type. Create the source again with corrected settings.",
    ar: "إعدادات المصدر غير صالحة لنوع المصدر هذا. أنشئ المصدر مجددًا بإعدادات مصححة.",
  },
  source_config_changed: {
    en: "The source's settings changed after the import started; start a new import.",
    ar: "تغيرت إعدادات المصدر بعد بدء الاستيراد؛ ابدأ استيرادًا جديدًا.",
  },
  source_credential_unavailable: {
    en: "The source's credential could not be read from the secret manager.",
    ar: "تعذرت قراءة بيانات اعتماد المصدر من مدير الأسرار.",
  },
  secret_manager_unavailable: {
    en: "The secret manager is not reachable right now; try again later.",
    ar: "لا يمكن الوصول إلى مدير الأسرار حاليًا؛ حاول لاحقًا.",
  },
  source_unavailable: {
    en: "The source is not reachable right now; continue the import later.",
    ar: "لا يمكن الوصول إلى المصدر حاليًا؛ تابع الاستيراد لاحقًا.",
  },
  source_too_slow: {
    en: "The source sends data too slowly; continue later or check the source.",
    ar: "يرسل المصدر البيانات ببطء شديد؛ تابع لاحقًا أو تحقق من المصدر.",
  },
  source_truncated: {
    en: "The source cut a response short; continue the import to try again.",
    ar: "قطع المصدر إحدى الاستجابات؛ تابع الاستيراد للمحاولة مجددًا.",
  },
  source_rate_limited: {
    en: "The source asked to slow down; the import waits and then continues.",
    ar: "طلب المصدر الإبطاء؛ ينتظر الاستيراد ثم يتابع.",
  },
  source_retry_after_excessive: {
    en: "The source asked to wait far longer than allowed.",
    ar: "طلب المصدر الانتظار مدة أطول بكثير من المسموح.",
  },
  source_retry_after_invalid: {
    en: "The source sent an invalid wait instruction.",
    ar: "أرسل المصدر تعليمات انتظار غير صالحة.",
  },
  source_access_denied: {
    en: "The source refused the credential.",
    ar: "رفض المصدر بيانات الاعتماد.",
  },
  source_changed: {
    en: "The source changed during the import; start a new import.",
    ar: "تغير المصدر أثناء الاستيراد؛ ابدأ استيرادًا جديدًا.",
  },
  source_cursor_loop: {
    en: "The source sent a page cursor it had already sent (a loop).",
    ar: "أرسل المصدر مؤشر صفحة سبق أن أرسله (حلقة).",
  },
  source_too_many_pages: {
    en: "The source has more pages than one import may read.",
    ar: "يحتوي المصدر على صفحات أكثر مما يُسمح لاستيراد واحد بقراءته.",
  },
  source_page_too_large: {
    en: "A page from the source was larger than allowed.",
    ar: "كانت إحدى صفحات المصدر أكبر من المسموح.",
  },
  source_unexpected_response: {
    en: "The source answered in an unexpected way.",
    ar: "أجاب المصدر بطريقة غير متوقعة.",
  },
  source_empty: {
    en: "The source has no data to import.",
    ar: "لا يحتوي المصدر على بيانات للاستيراد.",
  },
  source_too_large: {
    en: "The source is larger than one import may read.",
    ar: "المصدر أكبر مما يُسمح لاستيراد واحد بقراءته.",
  },
  source_outside_boundary: {
    en: "The source is outside the declared private boundary.",
    ar: "المصدر خارج الحدود الخاصة المعلنة.",
  },
  source_refused_by_policy: {
    en: "The source address is not allowed by the network policy.",
    ar: "عنوان المصدر غير مسموح به في سياسة الشبكة.",
  },
  source_tls_unverified: {
    en: "The source's TLS certificate could not be verified.",
    ar: "تعذر التحقق من شهادة TLS الخاصة بالمصدر.",
  },
  source_encoding_unsupported: {
    en: "The source's text encoding is not supported.",
    ar: "ترميز نص المصدر غير مدعوم.",
  },
  encoding_not_allowed: {
    en: "That text encoding is not allowed for this source.",
    ar: "ترميز النص هذا غير مسموح به لهذا المصدر.",
  },
  source_not_read_only: {
    en: "The database session is not read-only.",
    ar: "جلسة قاعدة البيانات ليست للقراءة فقط.",
  },
  source_role_can_write: {
    en: "The database login can write; use a read-only login.",
    ar: "يمكن لمستخدم قاعدة البيانات الكتابة؛ استخدم مستخدمًا للقراءة فقط.",
  },
  source_query_failed: {
    en: "The source database refused the export query.",
    ar: "رفضت قاعدة بيانات المصدر استعلام التصدير.",
  },
  source_contract_unknown: {
    en: "The table or a column does not exist in the source database.",
    ar: "الجدول أو أحد الأعمدة غير موجود في قاعدة بيانات المصدر.",
  },
  null_stable_key: {
    en: "The key column has empty values.",
    ar: "يحتوي عمود المفتاح على قيم فارغة.",
  },
  non_unique_stable_key: {
    en: "The key column has repeated values.",
    ar: "يحتوي عمود المفتاح على قيم مكررة.",
  },
  unsupported_key_type: {
    en: "The key column's type is not supported (use an integer, text or UUID column).",
    ar: "نوع عمود المفتاح غير مدعوم (استخدم عمودًا صحيحًا أو نصيًا أو UUID).",
  },
  versioning_disabled: {
    en: "The bucket does not keep object versions, so an exact snapshot is impossible.",
    ar: "لا تحتفظ الحاوية بإصدارات الكائنات، لذا يتعذر أخذ لقطة دقيقة.",
  },
  snapshot_unstable: {
    en: "The source changed while it was being captured; try again.",
    ar: "تغير المصدر أثناء التقاطه؛ حاول مجددًا.",
  },
  snapshot_invalid: {
    en: "The stored snapshot of the source is not valid.",
    ar: "اللقطة المخزنة للمصدر غير صالحة.",
  },
  cross_tenant_prefix: {
    en: "The prefix points outside this organization's area.",
    ar: "تشير البادئة إلى خارج منطقة هذه المؤسسة.",
  },
  unsupported_object_type: {
    en: "The source holds a file type that cannot be imported.",
    ar: "يحتوي المصدر على نوع ملف لا يمكن استيراده.",
  },
  unsupported_multi_object_format: {
    en: "Several files of this format cannot be imported as one dataset.",
    ar: "لا يمكن استيراد عدة ملفات بهذه الصيغة كمجموعة بيانات واحدة.",
  },
  dedup_capacity_exceeded: {
    en: "The source has more records than duplicate checking can track.",
    ar: "يحتوي المصدر على سجلات أكثر مما يمكن لفحص التكرار تتبعه.",
  },
  trace_time_range_invalid: {
    en: "The trace time range is not valid.",
    ar: "النطاق الزمني للسجلات غير صالح.",
  },
  trace_schema_violation: {
    en: "A trace record does not match the declared schema.",
    ar: "أحد السجلات لا يطابق المخطط المعلن.",
  },
  trace_record_outside_range: {
    en: "The source sent a trace outside the declared time range.",
    ar: "أرسل المصدر سجلًا خارج النطاق الزمني المعلن.",
  },
  watermark_invalid: {
    en: "The import's progress record is not valid.",
    ar: "سجل تقدم الاستيراد غير صالح.",
  },
  extract_lost: {
    en: "The partly stored import was lost from storage; start a new import.",
    ar: "فُقد الجزء المخزن من الاستيراد من التخزين؛ ابدأ استيرادًا جديدًا.",
  },
  extract_mismatch: {
    en: "The stored data does not match what the source sent.",
    ar: "البيانات المخزنة لا تطابق ما أرسله المصدر.",
  },
  ingestion_expired: {
    en: "The import expired before it finished; start a new import.",
    ar: "انتهت صلاحية الاستيراد قبل اكتماله؛ ابدأ استيرادًا جديدًا.",
  },
  source_revoked: {
    en: "The source's approval was revoked.",
    ar: "أُلغي اعتماد المصدر.",
  },
  storage_unavailable: {
    en: "Dataset storage is not reachable right now; continue the import later.",
    ar: "لا يمكن الوصول إلى تخزين مجموعات البيانات حاليًا؛ تابع الاستيراد لاحقًا.",
  },
  storage_not_configured: {
    en: "Dataset storage is not configured for this deployment.",
    ar: "لم يُهيأ تخزين مجموعات البيانات لهذا النشر.",
  },
  internal_error: {
    en: "The import step failed unexpectedly; continue the import to try again.",
    ar: "فشلت خطوة الاستيراد بشكل غير متوقع؛ تابع الاستيراد للمحاولة مجددًا.",
  },
  // FTF-LOOP-2-T-W: a busy database (the API's 503, or a step recorded blocked for it).
  // The next step is neutral: the same code answers a start, a cancel and a list read.
  database_busy: {
    en: "The service is busy right now and could not finish this. Wait a few seconds, then try again.",
    ar: "الخدمة مشغولة الآن ولم تتمكن من إكمال هذا. انتظر بضع ثوانٍ ثم حاول مرة أخرى.",
  },
};

/** A code's sentence in the page's language; an unknown code is shown as itself, never hidden. */
export function codeText(code: string, locale: Locale): string {
  const words = Object.hasOwn(INGESTION_CODES, code)
    ? INGESTION_CODES[code]
    : Object.hasOwn(ERRORS_0501, code)
      ? ERRORS_0501[code]
      : undefined;
  if (!words) return code;
  return locale === "ar" ? words.ar : words.en;
}
