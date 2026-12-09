// FTF-H012-P5: the source form's connection settings in English and Arabic.
//
// Standard system phrases only: field labels, helper text, field-validation errors and the
// ingestion-refusal messages. `{n}`/`{max}` placeholders are filled by the form.
import type { Locale } from "../ui/phrases";

export type Msg = { en: string; ar: string };

export const MH012P5 = {
  settingsLegend: { en: "Source connection settings", ar: "إعدادات الاتصال بالمصدر" },
  credentialLegend: { en: "Source credentials", ar: "بيانات اعتماد المصدر" },
  uploadNote: {
    en: "Direct upload: files are uploaded to this connection later, so it needs no source settings or credentials. It is not a source the Factory reads from.",
    ar: "رفع مباشر: تُرفع الملفات إلى هذا الاتصال لاحقًا، لذا لا يحتاج إلى إعدادات مصدر أو بيانات اعتماد. وهو ليس مصدرًا يقرأ منه المصنع.",
  },
  ingestionGroup: { en: "Sources the Factory reads from", ar: "مصادر يقرأ منها المصنع" },
  uploadGroup: { en: "Direct upload", ar: "الرفع المباشر" },
  // S3 / MinIO
  s3Endpoint: { en: "Endpoint URL", ar: "عنوان نقطة الاتصال (URL)" },
  s3EndpointHelp: {
    en: "The storage service's address: https, then its host, such as s3.eu-west-1.amazonaws.com. No path.",
    ar: "عنوان خدمة التخزين: https ثم المضيف، مثل s3.eu-west-1.amazonaws.com، دون مسار.",
  },
  s3Region: { en: "Region", ar: "المنطقة" },
  s3Bucket: { en: "Bucket", ar: "الحاوية (Bucket)" },
  s3Prefix: { en: "Prefix", ar: "البادئة" },
  s3PrefixHelp: {
    en: "The folder the Factory may read, for example exports/2026/. Never the whole bucket.",
    ar: "المجلد الذي يُسمح للمصنع بقراءته، مثل exports/2026/، وليس الحاوية كاملة.",
  },
  s3AccessKeyId: { en: "Access key ID", ar: "معرّف مفتاح الوصول" },
  s3SecretAccessKey: { en: "Secret access key", ar: "مفتاح الوصول السري" },
  // PostgreSQL
  dbHost: { en: "Host", ar: "المضيف" },
  dbPort: { en: "Port", ar: "المنفذ" },
  dbDatabase: { en: "Database", ar: "قاعدة البيانات" },
  dbSchema: { en: "Schema", ar: "المخطط" },
  dbTable: { en: "Table", ar: "الجدول" },
  dbColumns: { en: "Columns to export", ar: "الأعمدة المطلوب تصديرها" },
  dbColumnsHelp: {
    en: "Column names separated by commas. Only these columns leave the database.",
    ar: "أسماء الأعمدة مفصولة بفواصل. لا يغادر قاعدة البيانات إلا هذه الأعمدة.",
  },
  dbKeyColumn: { en: "Key column", ar: "عمود المفتاح" },
  dbKeyColumnHelp: {
    en: "A unique column the export is ordered by, so an interrupted import resumes exactly.",
    ar: "عمود فريد يُرتّب به التصدير، كي يُستأنف الاستيراد المتوقف بدقة.",
  },
  dbSslmode: { en: "TLS mode", ar: "وضع TLS" },
  sslmodeVerifyFull: {
    en: "verify-full (check the server certificate)",
    ar: "verify-full (التحقق من شهادة الخادم)",
  },
  sslmodeRequire: {
    en: "require (encrypted, certificate not checked)",
    ar: "require (اتصال مشفّر دون التحقق من الشهادة)",
  },
  dbFilters: { en: "Row filters", ar: "عوامل تصفية الصفوف" },
  dbFiltersHelp: {
    en: "Optional. Every filter must match for a row to be exported.",
    ar: "اختيارية. يجب أن تنطبق جميع عوامل التصفية كي يُصدَّر الصف.",
  },
  filterColumn: { en: "Column", ar: "العمود" },
  filterOperator: { en: "Comparison", ar: "المقارنة" },
  filterValueType: { en: "Value type", ar: "نوع القيمة" },
  filterValue: { en: "Value", ar: "القيمة" },
  valueTypeText: { en: "Text", ar: "نص" },
  valueTypeInteger: { en: "Whole number", ar: "عدد صحيح" },
  valueTypeBoolean: { en: "True or false", ar: "صواب أو خطأ" },
  addFilter: { en: "Add filter", ar: "إضافة عامل تصفية" },
  removeFilter: { en: "Remove filter {n}", ar: "إزالة عامل التصفية {n}" },
  filterNumber: { en: "Filter {n}", ar: "عامل التصفية {n}" },
  dbUsername: { en: "Username", ar: "اسم المستخدم" },
  dbPassword: { en: "Password", ar: "كلمة المرور" },
  // REST / traces
  restEndpoint: { en: "Endpoint URL (https)", ar: "عنوان نقطة الاتصال (https)" },
  restEndpointHelp: {
    en: "The list endpoint: https, a host such as api.example.com and a path such as /v1/records. No query string.",
    ar: "نقطة اتصال القائمة: https ثم مضيف مثل api.example.com ومسار مثل /v1/records، دون سلسلة استعلام.",
  },
  restParams: { en: "Fixed query parameters", ar: "معاملات استعلام ثابتة" },
  restParamsHelp: {
    en: "Optional. One name=value per line, sent with every page request.",
    ar: "اختيارية. سطر واحد لكل name=value، تُرسل مع كل طلب صفحة.",
  },
  restRecordsField: { en: "Records field", ar: "حقل السجلات" },
  restRecordsFieldHelp: {
    en: "The response field that holds the page's list of records.",
    ar: "حقل الاستجابة الذي يحمل قائمة سجلات الصفحة.",
  },
  restCursorField: { en: "Next-cursor field", ar: "حقل المؤشر التالي" },
  restCursorParam: { en: "Cursor parameter", ar: "معامل المؤشر" },
  restPageSizeParam: { en: "Page-size parameter", ar: "معامل حجم الصفحة" },
  restPageSize: { en: "Page size", ar: "حجم الصفحة" },
  restVersionHeader: { en: "Snapshot version header", ar: "ترويسة إصدار اللقطة" },
  restVersionHeaderHelp: {
    en: "The response header that names the export's snapshot, for example ETag.",
    ar: "ترويسة الاستجابة التي تحدد لقطة التصدير، مثل ETag.",
  },
  restAuthHeader: { en: "Authentication header", ar: "ترويسة المصادقة" },
  restFields: { en: "Fields to export", ar: "الحقول المطلوب تصديرها" },
  restFieldsHelpApi: {
    en: "Optional. Field names separated by commas; leave empty to export each record whole.",
    ar: "اختيارية. أسماء الحقول مفصولة بفواصل؛ اتركها فارغة لتصدير كل سجل كاملًا.",
  },
  restFieldsHelpTrace: {
    en: "Field names separated by commas. Only these fields leave the source.",
    ar: "أسماء الحقول مفصولة بفواصل. لا يغادر المصدر إلا هذه الحقول.",
  },
  restRecordKey: { en: "Record key field", ar: "حقل مفتاح السجل" },
  restRecordKeyHelp: {
    en: "Optional. A field that identifies a record, so repeated records are dropped.",
    ar: "اختياري. حقل يعرّف السجل، كي تُحذف السجلات المكررة.",
  },
  restAuthValue: { en: "Authentication header value", ar: "قيمة ترويسة المصادقة" },
  restAuthValueHelp: {
    en: "For example: Bearer followed by the token.",
    ar: "مثلًا: Bearer متبوعة بالرمز المميز.",
  },
  traceTimeField: { en: "Time field", ar: "حقل الوقت" },
  traceStart: { en: "Export from (UTC)", ar: "التصدير من (UTC)" },
  traceEnd: { en: "Export until (UTC, not included)", ar: "التصدير حتى (UTC، غير مشمول)" },
  traceTimeHelp: {
    en: "In UTC, written as 2026-11-01T00:00.",
    ar: "بالتوقيت العالمي المنسّق (UTC)، بالصيغة 2026-11-01T00:00.",
  },
  traceStartParam: { en: "Start parameter", ar: "معامل البداية" },
  traceEndParam: { en: "End parameter", ar: "معامل النهاية" },
  traceSchemaLegend: { en: "Allowed types per field", ar: "الأنواع المسموح بها لكل حقل" },
  traceSchemaHelp: {
    en: "Each exported field accepts the checked types; a record with any other type is refused. The time field is always text.",
    ar: "يقبل كل حقل مُصدَّر الأنواع المحددة؛ ويُرفض أي سجل بنوع آخر. حقل الوقت نصي دائمًا.",
  },
  traceSchemaEmpty: {
    en: "Enter the fields to export first.",
    ar: "أدخل الحقول المطلوب تصديرها أولًا.",
  },
  traceTimeFieldFixed: { en: "{field}: text (the time field)", ar: "{field}: نص (حقل الوقت)" },
  opEq: { en: "equals (=)", ar: "يساوي (=)" },
  opNe: { en: "does not equal (≠)", ar: "لا يساوي (≠)" },
  opLt: { en: "less than (<)", ar: "أقل من (<)" },
  opLe: { en: "at most (≤)", ar: "على الأكثر (≤)" },
  opGt: { en: "greater than (>)", ar: "أكبر من (>)" },
  opGe: { en: "at least (≥)", ar: "على الأقل (≥)" },
  typeString: { en: "text", ar: "نص" },
  typeInteger: { en: "whole number", ar: "عدد صحيح" },
  typeNumber: { en: "number", ar: "رقم" },
  typeBoolean: { en: "true/false", ar: "صواب/خطأ" },
  typeObject: { en: "object", ar: "كائن" },
  typeArray: { en: "list", ar: "قائمة" },
  typeNull: { en: "empty (null)", ar: "فارغ (null)" },
  booleanTrue: { en: "true", ar: "صواب" },
  booleanFalse: { en: "false", ar: "خطأ" },
  previewSettingsLabel: { en: "Source settings", ar: "إعدادات المصدر" },
  previewCredentialsSet: {
    en: "Source credentials entered (not shown)",
    ar: "تم إدخال بيانات اعتماد المصدر (غير معروضة)",
  },
  previewFilters: { en: "{n} row filter(s)", ar: "عوامل تصفية الصفوف: {n}" },
  // field validation errors
  errRequired: { en: "Enter the {field}.", ar: "أدخل {field}." },
  errEndpointS3: {
    en: "Enter an http:// or https:// address with a host and no path, query or user name.",
    ar: "أدخل عنوانًا يبدأ بـ http:// أو https:// يتضمن مضيفًا، دون مسار أو استعلام أو اسم مستخدم.",
  },
  errEndpointRest: {
    en: "Enter an https:// address with a host and no query string, fragment, spaces or user name.",
    ar: "أدخل عنوانًا يبدأ بـ https:// يتضمن مضيفًا، دون سلسلة استعلام أو جزء أو مسافات أو اسم مستخدم.",
  },
  errBucket: {
    en: "Use 3-63 lowercase letters, digits, dots or hyphens, starting and ending with a letter or digit.",
    ar: "استخدم من 3 إلى 63 حرفًا لاتينيًا صغيرًا أو رقمًا أو نقطة أو شرطة، يبدأ وينتهي بحرف أو رقم.",
  },
  errRegion: {
    en: "Use up to 32 lowercase letters, digits or hyphens, for example eu-west-1.",
    ar: "استخدم حتى 32 حرفًا لاتينيًا صغيرًا أو رقمًا أو شرطة، مثل eu-west-1.",
  },
  errPrefix: {
    en: "Enter a folder that does not start with / and has no .. part.",
    ar: "أدخل مجلدًا لا يبدأ بـ / ولا يحتوي على جزء ..",
  },
  errNoSpaces: {
    en: "Remove the spaces at the start or end.",
    ar: "احذف المسافات في البداية أو النهاية.",
  },
  errHost: {
    en: "Enter a host name or IP address, without a scheme or port.",
    ar: "أدخل اسم مضيف أو عنوان IP، دون بروتوكول أو منفذ.",
  },
  errPort: {
    en: "Enter a whole number from 1 to 65535.",
    ar: "أدخل عددًا صحيحًا من 1 إلى 65535.",
  },
  errDatabase: {
    en: "Use letters, digits, underscores, dots or hyphens (up to 63), starting with a letter, digit or underscore.",
    ar: "استخدم أحرفًا لاتينية أو أرقامًا أو شرطات سفلية أو نقاطًا أو شرطات (حتى 63)، تبدأ بحرف أو رقم أو شرطة سفلية.",
  },
  errIdentifier: {
    en: "Use letters, digits and underscores (up to 63), starting with a letter or underscore.",
    ar: "استخدم أحرفًا لاتينية وأرقامًا وشرطات سفلية (حتى 63)، تبدأ بحرف أو شرطة سفلية.",
  },
  errColumns: {
    en: "Enter 1 to {max} different column names, each letters, digits and underscores.",
    ar: "أدخل من 1 إلى {max} من أسماء الأعمدة المختلفة، كل منها أحرف لاتينية وأرقام وشرطات سفلية.",
  },
  errUsername: {
    en: "Use letters, digits, underscores, dots or hyphens (up to 63), starting with a letter or underscore.",
    ar: "استخدم أحرفًا لاتينية أو أرقامًا أو شرطات سفلية أو نقاطًا أو شرطات (حتى 63)، تبدأ بحرف أو شرطة سفلية.",
  },
  errFilterColumn: {
    en: "Choose a column that is exported or is the key column.",
    ar: "اختر عمودًا مُصدَّرًا أو عمود المفتاح.",
  },
  errFilterValue: {
    en: "Enter a value of the chosen type (text up to 1024 characters, a whole number, or true/false).",
    ar: "أدخل قيمة من النوع المحدد (نص حتى 1024 حرفًا، أو عدد صحيح، أو صواب/خطأ).",
  },
  errTooManyFilters: {
    en: "Use at most {max} filters.",
    ar: "استخدم {max} من عوامل التصفية على الأكثر.",
  },
  errParams: {
    en: "Write one name=value per line (at most {max}); names use letters, digits, _ . -; values have no control characters.",
    ar: "اكتب سطرًا واحدًا لكل name=value (حتى {max})؛ تستخدم الأسماء أحرفًا لاتينية وأرقامًا و _ . -؛ ولا تحتوي القيم على أحرف تحكم.",
  },
  errName: {
    en: "Use letters, digits, _ . or - (up to 64), starting with a letter or underscore.",
    ar: "استخدم أحرفًا لاتينية أو أرقامًا أو _ . أو - (حتى 64)، تبدأ بحرف أو شرطة سفلية.",
  },
  errField: {
    en: "Use letters, digits, _ or - (up to 64), starting with a letter or underscore.",
    ar: "استخدم أحرفًا لاتينية أو أرقامًا أو _ أو - (حتى 64)، تبدأ بحرف أو شرطة سفلية.",
  },
  errParamClash: {
    en: "This parameter is already used by another setting or a fixed parameter.",
    ar: "هذا المعامل مستخدم في إعداد آخر أو في معامل ثابت.",
  },
  errPageSize: {
    en: "Enter a whole number from 1 to {max}.",
    ar: "أدخل عددًا صحيحًا من 1 إلى {max}.",
  },
  errHeader: {
    en: "Use letters, digits and hyphens (up to 64), starting with a letter; not a reserved header such as Host or Cookie.",
    ar: "استخدم أحرفًا لاتينية وأرقامًا وشرطات (حتى 64)، تبدأ بحرف؛ وليست ترويسة محجوزة مثل Host أو Cookie.",
  },
  errHeaderSame: {
    en: "The two headers must be different.",
    ar: "يجب أن تختلف الترويستان.",
  },
  errFields: {
    en: "Enter 1 to {max} different field names, each letters, digits, _ or -.",
    ar: "أدخل من 1 إلى {max} من أسماء الحقول المختلفة، كل منها أحرف لاتينية أو أرقام أو _ أو -.",
  },
  errAuthValue: {
    en: "Enter the header value: up to 4096 characters, Latin characters only, no control characters.",
    ar: "أدخل قيمة الترويسة: حتى 4096 حرفًا، بأحرف لاتينية فقط ودون أحرف تحكم.",
  },
  errSecret: {
    en: "Enter the value, without spaces at the start or end.",
    ar: "أدخل القيمة دون مسافات في البداية أو النهاية.",
  },
  errTimeRange: {
    en: "Enter a start before the end, at most {max} days apart.",
    ar: "أدخل بداية قبل النهاية، بفارق لا يزيد على {max} يومًا.",
  },
  errTimeFormat: {
    en: "Write the time in UTC as year-month-dayThour:minute, for example 2026-11-01T00:00.",
    ar: "اكتب الوقت بالتوقيت العالمي المنسّق بالصيغة سنة-شهر-يومTساعة:دقيقة، مثل 2026-11-01T00:00.",
  },
  errSchema: {
    en: "Check at least one type for every exported field.",
    ar: "حدد نوعًا واحدًا على الأقل لكل حقل مُصدَّر.",
  },
  errTimeFieldExported: {
    en: "The time field is always text; do not list it with other types.",
    ar: "حقل الوقت نصي دائمًا؛ لا تُدرجه مع أنواع أخرى.",
  },
} satisfies Record<string, Msg>;

export type MH012P5Key = keyof typeof MH012P5;

export function t5(
  key: MH012P5Key,
  locale: Locale,
  vars?: Record<string, string | number>,
): string {
  const words: Msg = MH012P5[key];
  let text = locale === "ar" ? words.ar : words.en;
  for (const [name, value] of Object.entries(vars ?? {})) {
    text = text.split(`{${name}}`).join(String(value));
  }
  return text;
}
