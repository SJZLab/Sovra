// FTF-0501-F1: the resumable dataset upload screen in English and Arabic.
//
// The English text is exactly what the certified FTF-0501 screen showed (byte-identical; the
// certified tests pin it). Only standard system phrases: field labels, buttons, progress and status
// lines, error messages. `{name}` placeholders are filled by the component: numbers formatted for
// the locale, server data isolated in <bdi> under Arabic. The purpose terms are the mapping wizard's.
import type { Locale } from "../ui/phrases";

export type Msg = { en: string; ar: string };

export const M0501 = {
  region: { en: "Resumable dataset upload", ar: "رفع مجموعة بيانات قابل للاستئناف" },
  purpose: { en: "Purpose", ar: "الغرض" },
  contentType: { en: "Content type", ar: "نوع المحتوى" },
  file: { en: "File", ar: "الملف" },
  originalFile: { en: "Original file", ar: "الملف الأصلي" },
  start: { en: "Start upload", ar: "بدء الرفع" },
  progress: {
    en: "Uploaded {done} of {total} parts.",
    ar: "تم رفع {done} من {total} من الأجزاء.",
  },
  interrupted: {
    en: "Upload interrupted after {done} of {total} parts. The session is still open; resuming only re-uploads the parts storage does not already have.",
    ar: "توقف الرفع بعد {done} من {total} من الأجزاء. لا تزال الجلسة مفتوحة؛ ولا يعيد الاستئناف إلا رفع الأجزاء غير الموجودة في التخزين.",
  },
  resume: { en: "Resume upload", ar: "استئناف الرفع" },
  allUploaded: { en: "All parts uploaded.", ar: "تم رفع جميع الأجزاء." },
  recheck: {
    en: "Re-check uploaded parts and resume",
    ar: "إعادة التحقق من الأجزاء المرفوعة والاستئناف",
  },
  datasetName: { en: "Dataset name", ar: "اسم مجموعة البيانات" },
  finalize: { en: "Finalize", ar: "إنهاء" },
  finalizing: { en: "Finalizing...", ar: "جارٍ الإنهاء..." },
  created: { en: "Dataset created.", ar: "تم إنشاء مجموعة البيانات." },
  alreadyVerified: {
    en: "This upload session was already finalized and verified; its Dataset exists. Nothing more to upload.",
    ar: "سبق إنهاء جلسة الرفع هذه والتحقق منها، ومجموعة البيانات موجودة. لا يوجد ما يُرفع بعد الآن.",
  },
  checkStatus: { en: "Check upload status", ar: "التحقق من حالة الرفع" },
  back: { en: "Back", ar: "رجوع" },
  expiredFallback: { en: "This upload session expired.", ar: "انتهت صلاحية جلسة الرفع هذه." },
  malformed: {
    en: "The server's reply could not be verified against what was requested, so it was not used.",
    ar: "تعذّر التحقق من رد الخادم مقابل ما طُلب، لذلك لم يُستخدم.",
  },
  partFailed: {
    en: "part {part} upload failed ({status})",
    ar: "فشل رفع الجزء {part} ({status})",
  },
  notEveryPart: { en: "not every part was uploaded", ar: "لم يتم رفع جميع الأجزاء" },
  chooseFile: { en: "choose a file first", ar: "اختر ملفًا أولًا" },
  fileMismatch: {
    en: "the selected file does not match the upload in progress; choose the original file, or abandon this draft to start a new upload",
    ar: "الملف المحدد لا يطابق الرفع الجاري؛ اختر الملف الأصلي، أو تخلَّ عن هذه المسودة لبدء رفع جديد",
  },
  requestFailed: {
    en: "request failed ({status}); this can be retried",
    ar: "فشل الطلب ({status})؛ يمكن إعادة المحاولة",
  },
  rejected: { en: "rejected", ar: "مرفوض" },
  // FTF-0501-F3: a rejection for a reason this screen does not know names the next step; the
  // reason code is the reference, shown once as data.
  // FTF-0501-F4: a rejection with no reason still names the next step.
  rejectedNoReason: {
    en: "The upload was rejected. Start a new upload; if this happens again, ask an administrator.",
    ar: "رُفض الرفع. ابدأ رفعًا جديدًا؛ وإن تكرر ذلك فاطلب المساعدة من مسؤول النظام.",
  },
  rejectedUnknown: {
    en: "The upload was rejected for a reason this screen does not recognise ({code}). Start a new upload; if this happens again, give this reference to an administrator.",
    ar: "رُفض الرفع لسبب لا تتعرّف عليه هذه الشاشة ({code}). ابدأ رفعًا جديدًا؛ وإن تكرر ذلك فأعطِ هذا المرجع لمسؤول النظام.",
  },
  // FTF-0501-F3: no final state is a dead end.
  newUpload: { en: "Start a new upload", ar: "بدء رفع جديد" },
  openReport: { en: "Open the dataset report", ar: "فتح تقرير مجموعة البيانات" },
  unexpectedAnswer: {
    en: "The server gave an answer this screen does not recognise.",
    ar: "أعاد الخادم ردًّا لا تتعرّف عليه هذه الشاشة.",
  },
  networkError: { en: "network error: {reason}", ar: "خطأ في الشبكة: {reason}" },
  unknownError: { en: "unknown error", ar: "خطأ غير معروف" },
  unreachable: { en: "could not reach the server", ar: "تعذّر الوصول إلى الخادم" },
  unreadableRead: {
    en: "The server sent a response this page cannot read. Nothing was changed.",
    ar: "أرسل الخادم استجابة لا تستطيع هذه الصفحة قراءتها. لم يتم تغيير أي شيء.",
  },
  unreadableWrite: {
    en: "The server answered, but this page could not read the result.",
    ar: "ردّ الخادم، لكن تعذّر على هذه الصفحة قراءة النتيجة.",
  },
} satisfies Record<string, Msg>;
export type M0501Key = keyof typeof M0501;

/** The server's typed codes. English is the certified text; Arabic its translation. */
export const ERRORS_0501: Readonly<Record<string, Msg>> = {
  upload_session_not_open: {
    en: "This upload session is no longer open.",
    ar: "لم تعد جلسة الرفع هذه مفتوحة.",
  },
  upload_incomplete: {
    en: "Not every part has been uploaded yet.",
    ar: "لم يتم رفع جميع الأجزاء بعد.",
  },
  dataset_version_conflict: {
    en: "A dataset with this name and version already exists; choose another name. The upload is kept.",
    ar: "توجد مجموعة بيانات بهذا الاسم والإصدار بالفعل؛ اختر اسمًا آخر. يتم الاحتفاظ بالرفع.",
  },
  upload_expired: {
    en: "This upload session expired before it was finalized.",
    ar: "انتهت صلاحية جلسة الرفع هذه قبل إنهائها.",
  },
  size_mismatch: {
    en: "The uploaded bytes do not match the declared size; nothing was created.",
    ar: "البايتات المرفوعة لا تطابق الحجم المُعلن؛ لم يُنشأ أي شيء.",
  },
  sha256_mismatch: {
    en: "The uploaded bytes do not match the declared SHA-256; nothing was created.",
    ar: "البايتات المرفوعة لا تطابق قيمة SHA-256 المُعلنة؛ لم يُنشأ أي شيء.",
  },
  content_type_mismatch: {
    en: "The uploaded content does not match the declared type; nothing was created.",
    ar: "المحتوى المرفوع لا يطابق النوع المُعلن؛ لم يُنشأ أي شيء.",
  },
  part_size_mismatch: {
    en: "One or more uploaded parts have the wrong size; nothing was created.",
    ar: "جزء واحد أو أكثر من الأجزاء المرفوعة بحجم خاطئ؛ لم يُنشأ أي شيء.",
  },
  unsafe_archive: {
    en: "The uploaded spreadsheet archive was refused as unsafe; nothing was created.",
    ar: "رُفض أرشيف جدول البيانات المرفوع لأنه غير آمن؛ لم يُنشأ أي شيء.",
  },
  unexpected_part: {
    en: "An unexpected part was found in storage; nothing was created.",
    ar: "عُثر على جزء غير متوقع في التخزين؛ لم يُنشأ أي شيء.",
  },
  unsupported_content_type: {
    en: "The declared content type is not supported; nothing was created.",
    ar: "نوع المحتوى المُعلن غير مدعوم؛ لم يُنشأ أي شيء.",
  },
  source_revoked: {
    en: "The dataset source connection no longer grants this purpose; nothing was created.",
    ar: "لم يعد اتصال مصدر البيانات يمنح هذا الغرض؛ لم يُنشأ أي شيء.",
  },
  verification_mismatch: {
    en: "Verification failed; nothing was created.",
    ar: "فشل التحقق؛ لم يُنشأ أي شيء.",
  },
  storage_unavailable: {
    en: "Storage is temporarily unavailable; this upload can be retried.",
    ar: "التخزين غير متاح مؤقتًا؛ يمكن إعادة محاولة هذا الرفع.",
  },
  storage_not_configured: {
    en: "Storage is not configured; this upload can be retried once it is.",
    ar: "التخزين غير مُهيّأ؛ يمكن إعادة محاولة هذا الرفع بعد تهيئته.",
  },
  invalid_body: {
    en: "The request was rejected as malformed.",
    ar: "رُفض الطلب لأن بنيته غير صالحة.",
  },
  invalid_part_numbers: {
    en: "The requested part numbers were rejected.",
    ar: "رُفضت أرقام الأجزاء المطلوبة.",
  },
  not_found: { en: "The upload session was not found.", ar: "لم يتم العثور على جلسة الرفع." },
  purpose_forbidden: {
    en: "Your role may not upload for this purpose.",
    ar: "لا يسمح دورك بالرفع لهذا الغرض.",
  },
  purpose_not_granted: {
    en: "The dataset source connection does not grant this purpose.",
    ar: "اتصال مصدر البيانات لا يمنح هذا الغرض.",
  },
  not_an_upload_source: {
    en: "The dataset source connection is not an upload source.",
    ar: "اتصال مصدر البيانات ليس مصدر رفع.",
  },
  unsupported_media_type: {
    en: "The declared content type is not supported.",
    ar: "نوع المحتوى المُعلن غير مدعوم.",
  },
};

/** Purpose labels: the raw code in English (as certified), the mapping wizard's term in Arabic. */
export const PURPOSES_AR: Readonly<Record<string, string>> = {
  training: "التدريب",
  validation: "التحقق",
  held_out_evaluation: "التقييم المحجوز",
  candidate_development: "تطوير المرشحين",
  baseline_only: "خط الأساس فقط",
};

export function purposeLabel0501(code: string, locale: Locale): string {
  if (locale !== "ar") return code;
  return Object.hasOwn(PURPOSES_AR, code) ? PURPOSES_AR[code]! : code;
}
