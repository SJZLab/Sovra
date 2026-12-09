// FTF-H012-P5: what the source form collects for each source type, how it is checked, and the
// exact `connection_config` and `credential` it sends.
//
// The rules are the API's own (`source_s3.parse_s3_source_grant`,
// `source_postgres.parse_postgres_source_grant`, `source_rest.parse_rest_source_grant`): their key
// sets, patterns and limits come from `dataset_source_contract.gen.ts`, generated from those
// modules, so a value this form accepts is a value the API's ingestion accepts. The credential is
// sent as the API stores it today: a JSON object (as a string) with exactly the connector's keys.
import type { Locale } from "../ui/phrases";
import {
  DATABASE,
  INGESTION_CONNECTOR,
  REST,
  S3,
  SOURCE_TYPES,
  TRACE_SOURCE_TYPES,
} from "./dataset_source_contract.gen";
import { t5, type MH012P5Key } from "./strings_h012_p5";

export type SourceType = (typeof SOURCE_TYPES)[number];
export type IngestionType = keyof typeof INGESTION_CONNECTOR;
export type Connector = (typeof INGESTION_CONNECTOR)[IngestionType];

/** Every type the API accepts, in its own order: the ones it reads from, then direct upload. */
export const INGESTION_TYPES = SOURCE_TYPES.filter((t): t is IngestionType =>
  Object.hasOwn(INGESTION_CONNECTOR, t),
);
export const DIRECT_UPLOAD_TYPES = SOURCE_TYPES.filter(
  (t) => !Object.hasOwn(INGESTION_CONNECTOR, t),
);

export function connectorOf(type: string): Connector | null {
  return Object.hasOwn(INGESTION_CONNECTOR, type)
    ? INGESTION_CONNECTOR[type as IngestionType]
    : null;
}

export function isTraceType(type: string): boolean {
  return (TRACE_SOURCE_TYPES as readonly string[]).includes(type);
}

export type FieldKind = "text" | "url" | "number" | "secret" | "lines" | "sslmode";

export interface SettingField {
  /** The value's key in the form state (unique across connectors' fields). */
  key: string;
  label: MH012P5Key;
  help?: MH012P5Key;
  kind: FieldKind;
  required: boolean;
  /** Part of the credential, never echoed back or shown in the preview. */
  secret?: boolean;
  /** A visible, editable starting value (NN/g: sensible defaults shown, never hidden). */
  initial?: string;
}

const S3_FIELDS: SettingField[] = [
  { key: "s3_endpoint", label: "s3Endpoint", help: "s3EndpointHelp", kind: "url", required: true },
  { key: "s3_region", label: "s3Region", kind: "text", required: true },
  { key: "s3_bucket", label: "s3Bucket", kind: "text", required: true },
  { key: "s3_prefix", label: "s3Prefix", help: "s3PrefixHelp", kind: "text", required: true },
];
const S3_SECRETS: SettingField[] = [
  { key: "s3_access_key_id", label: "s3AccessKeyId", kind: "text", required: true, secret: true },
  {
    key: "s3_secret_access_key",
    label: "s3SecretAccessKey",
    kind: "secret",
    required: true,
    secret: true,
  },
];

const DB_FIELDS: SettingField[] = [
  { key: "db_host", label: "dbHost", kind: "text", required: true },
  { key: "db_port", label: "dbPort", kind: "number", required: true, initial: "5432" },
  { key: "db_database", label: "dbDatabase", kind: "text", required: true },
  { key: "db_schema", label: "dbSchema", kind: "text", required: true, initial: "public" },
  { key: "db_table", label: "dbTable", kind: "text", required: true },
  { key: "db_columns", label: "dbColumns", help: "dbColumnsHelp", kind: "text", required: true },
  {
    key: "db_key_column",
    label: "dbKeyColumn",
    help: "dbKeyColumnHelp",
    kind: "text",
    required: true,
  },
  {
    key: "db_sslmode",
    label: "dbSslmode",
    kind: "sslmode",
    required: true,
    initial: "verify-full",
  },
];
const DB_SECRETS: SettingField[] = [
  { key: "db_username", label: "dbUsername", kind: "text", required: true, secret: true },
  { key: "db_password", label: "dbPassword", kind: "secret", required: true, secret: true },
];

const REST_FIELDS: SettingField[] = [
  {
    key: "rest_endpoint",
    label: "restEndpoint",
    help: "restEndpointHelp",
    kind: "url",
    required: true,
  },
  {
    key: "rest_params",
    label: "restParams",
    help: "restParamsHelp",
    kind: "lines",
    required: false,
  },
  {
    key: "rest_records_field",
    label: "restRecordsField",
    help: "restRecordsFieldHelp",
    kind: "text",
    required: true,
  },
  { key: "rest_cursor_field", label: "restCursorField", kind: "text", required: true },
  { key: "rest_cursor_param", label: "restCursorParam", kind: "text", required: true },
  { key: "rest_page_size_param", label: "restPageSizeParam", kind: "text", required: false },
  { key: "rest_page_size", label: "restPageSize", kind: "number", required: true, initial: "100" },
  {
    key: "rest_version_header",
    label: "restVersionHeader",
    help: "restVersionHeaderHelp",
    kind: "text",
    required: true,
  },
  {
    key: "rest_auth_header",
    label: "restAuthHeader",
    kind: "text",
    required: true,
    initial: "Authorization",
  },
  { key: "rest_fields", label: "restFields", kind: "text", required: false },
  {
    key: "rest_record_key",
    label: "restRecordKey",
    help: "restRecordKeyHelp",
    kind: "text",
    required: false,
  },
];
const TRACE_FIELDS: SettingField[] = [
  { key: "trace_time_field", label: "traceTimeField", kind: "text", required: true },
  { key: "trace_start", label: "traceStart", help: "traceTimeHelp", kind: "text", required: true },
  { key: "trace_end", label: "traceEnd", help: "traceTimeHelp", kind: "text", required: true },
  { key: "trace_start_param", label: "traceStartParam", kind: "text", required: true },
  { key: "trace_end_param", label: "traceEndParam", kind: "text", required: true },
];
const REST_SECRETS: SettingField[] = [
  {
    key: "rest_auth_value",
    label: "restAuthValue",
    help: "restAuthValueHelp",
    kind: "secret",
    required: true,
    secret: true,
  },
];

/** The settings and credential fields a source type needs (none for direct upload). */
export function fieldsFor(type: string): { settings: SettingField[]; secrets: SettingField[] } {
  const connector = connectorOf(type);
  if (connector === "s3") return { settings: S3_FIELDS, secrets: S3_SECRETS };
  if (connector === "database") return { settings: DB_FIELDS, secrets: DB_SECRETS };
  if (connector === "rest") {
    const settings = REST_FIELDS.map((f) =>
      f.key === "rest_fields"
        ? {
            ...f,
            required: isTraceType(type),
            help: (isTraceType(type) ? "restFieldsHelpTrace" : "restFieldsHelpApi") as MH012P5Key,
          }
        : f,
    );
    return {
      settings: isTraceType(type) ? [...settings, ...TRACE_FIELDS] : settings,
      secrets: REST_SECRETS,
    };
  }
  return { settings: [], secrets: [] };
}

export type ValueType = "text" | "integer" | "boolean";
export interface FilterRow {
  column: string;
  op: string;
  valueType: ValueType;
  value: string;
}

export interface SettingsState {
  values: Record<string, string>;
  filters: FilterRow[];
  /** Trace schema: exported field -> checked types. */
  schema: Record<string, string[]>;
}

export function initialSettings(): SettingsState {
  const values: Record<string, string> = {};
  for (const f of [...S3_FIELDS, ...DB_FIELDS, ...REST_FIELDS, ...TRACE_FIELDS]) {
    values[f.key] = f.initial ?? "";
  }
  for (const f of [...S3_SECRETS, ...DB_SECRETS, ...REST_SECRETS]) values[f.key] = "";
  return { values, filters: [], schema: {} };
}

const full = (pattern: string): RegExp => new RegExp(`^(?:${pattern})$`);
const BUCKET = full(S3.bucketPattern);
const REGION = full(S3.regionPattern);
const IDENTIFIER = full(DATABASE.identifierPattern);
const HOST = full(DATABASE.hostPattern);
const DB_NAME = full(DATABASE.databasePattern);
const USERNAME = full(DATABASE.usernamePattern);
const NAME = full(REST.namePattern);
const FIELD = full(REST.fieldPattern);
const HEADER = full(REST.headerPattern);
// eslint-disable-next-line no-control-regex
const CONTROL = /[\u0000-\u001f\u007f]/;

/** A field's problem: the message key and its placeholders. */
export interface Problem {
  key: MH012P5Key;
  vars?: Record<string, string | number>;
  /** The field's own label, filled into `{field}`. */
  label?: MH012P5Key;
}

export function problemText(problem: Problem, locale: Locale): string {
  const vars: Record<string, string | number> = { ...problem.vars };
  if (problem.label) vars.field = t5(problem.label, locale);
  return t5(problem.key, locale, vars);
}

// Python's `str.strip()` whitespace (the API compares `value != value.strip()`), which differs from
// JavaScript's `trim()`: it includes \x1c-\x1f and \x85 and excludes U+FEFF.
const PY_SPACE = new Set(
  " \t\n\x0b\x0c\r\x1c\x1d\x1e\x1f\x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000",
);
const trimmed = (v: string) =>
  v.length > 0 && !PY_SPACE.has(v[0]!) && !PY_SPACE.has(v[v.length - 1]!);

/** The raw authority (between `scheme://` and the next `/`) and path, split as Python's
 * `urlsplit` does -- never WHATWG `URL`'s normalised view (`https:///h` has a host there). */
function rawParts(v: string): { authority: string; path: string } | null {
  const m = /^[A-Za-z][A-Za-z0-9+.-]*:\/\/([^/?#]*)([^?#]*)/.exec(v);
  return m ? { authority: m[1]!, path: m[2]! } : null;
}

/** A comma-separated list, each entry trimmed; an empty entry is kept (and refused). */
export function splitList(v: string): string[] {
  return v.trim() === "" ? [] : v.split(",").map((s) => s.trim());
}

// FTF-H012-P5-F2: an IP literal host, checked as the API checks it
// (packages/security/url_policy.py `normalize_host_literal`: brackets removed, then
// Python's `ipaddress.ip_address`). Every IPv4 form matches HOST already; an IPv6 literal is
// parsed here by Python's own rules (`ipaddress.IPv6Address._ip_int_from_string`), with no URL
// parser (and so no URL literal in the built page).
const HEX = /^[0-9A-Fa-f]{1,4}$/;
const OCTET = /^(?:0|[1-9][0-9]{0,2})$/;

function ipv4Octets(v: string): boolean {
  const octets = v.split(".");
  return octets.length === 4 && octets.every((o) => OCTET.test(o) && Number(o) <= 255);
}

export function ipv6Literal(raw: string): boolean {
  const v = raw.startsWith("[") && raw.endsWith("]") ? raw.slice(1, -1) : raw;
  const percent = v.indexOf("%");
  const address = percent === -1 ? v : v.slice(0, percent);
  if (percent !== -1) {
    const scope = v.slice(percent + 1);
    if (scope === "" || scope.includes("%")) return false;
  }
  const parts = address.split(":");
  if (parts.length < 3) return false;
  if (parts[parts.length - 1]!.includes(".")) {
    if (!ipv4Octets(parts.pop()!)) return false;
    parts.push("0", "0"); // the IPv4 tail stands for two hextets
  }
  if (parts.length > 9) return false;
  let skip = -1;
  for (let i = 1; i < parts.length - 1; i++) {
    if (parts[i] === "") {
      if (skip !== -1) return false; // more than one "::"
      skip = i;
    }
  }
  let hi = parts.length;
  let lo = 0;
  if (skip !== -1) {
    hi = skip;
    lo = parts.length - skip - 1;
    if (parts[0] === "" && --hi !== 0) return false; // a leading ":" only as "::"
    if (parts[parts.length - 1] === "" && --lo !== 0) return false; // a trailing ":" likewise
    if (8 - (hi + lo) < 1) return false;
  } else if (parts.length !== 8) {
    return false;
  }
  // The hextets before and after the "::" (all of them without one), each 1-4 hex digits.
  return [...parts.slice(0, hi), ...parts.slice(parts.length - lo)].every((p) => HEX.test(p));
}

function hostLiteral(v: string): boolean {
  if (HOST.test(v)) return true;
  return v.includes(":") && ipv6Literal(v);
}

function s3Endpoint(v: string): boolean {
  if (!trimmed(v)) return false;
  const raw = rawParts(v);
  if (!raw || raw.authority === "" || raw.authority.includes("@")) return false;
  if (raw.path !== "" && raw.path !== "/") return false;
  let url: URL;
  try {
    url = new URL(v);
  } catch {
    return false;
  }
  const scheme = url.protocol.replace(/:$/, "");
  return (
    (S3.schemes as readonly string[]).includes(scheme) &&
    url.hostname !== "" &&
    url.username === "" &&
    url.password === "" &&
    url.pathname === "/" &&
    url.search === "" &&
    url.hash === "" &&
    url.port !== "0"
  );
}

function restEndpoint(v: string): boolean {
  if (!v.startsWith("https://") || v.length > 2048 || CONTROL.test(v)) return false;
  if (v.includes("?") || v.includes("#") || v.includes(" ")) return false;
  const raw = rawParts(v);
  if (!raw || raw.authority === "" || raw.authority.includes("@")) return false;
  try {
    const url = new URL(v);
    return url.hostname !== "" && url.username === "" && url.password === "";
  } catch {
    return false;
  }
}

function latin1(v: string): boolean {
  for (let i = 0; i < v.length; i += 1) if (v.charCodeAt(i) > 255) return false;
  return true;
}

const RESERVED = new Set<string>(REST.reservedHeaders);
function header(v: string): boolean {
  const lower = v.toLowerCase();
  return HEADER.test(v) && !RESERVED.has(lower) && !lower.startsWith("proxy-");
}

/** The fixed query parameters, parsed; null when a line is not `name=value`. */
export function parseParams(v: string): [string, string][] | null {
  const out: [string, string][] = [];
  for (const line of v.split("\n")) {
    if (line.trim() === "") continue;
    const at = line.indexOf("=");
    if (at <= 0) return null;
    out.push([line.slice(0, at).trim(), line.slice(at + 1)]);
  }
  return out;
}

/** A UTC time written `YYYY-MM-DDTHH:MM[:SS]`, as the API's RFC 3339 instant. */
export function utcInstant(v: string): string | null {
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?$/.test(v)) return null;
  const instant = `${v.length === 16 ? `${v}:00` : v}Z`;
  const parsed = Date.parse(instant);
  // A real calendar time only: V8 accepts 2026-02-30 and 24:00, Python's fromisoformat does not.
  if (Number.isNaN(parsed)) return null;
  return new Date(parsed).toISOString().slice(0, 19) === instant.slice(0, 19) ? instant : null;
}

/** The exported trace fields the schema must cover (the list, then the time field). */
export function schemaFields(state: SettingsState): string[] {
  const exported = splitList(state.values.rest_fields ?? "").filter((f) => FIELD.test(f));
  return [...new Set(exported)];
}

/** Every problem in the settings of `type`, keyed by field key (`filter-<i>-...`, `schema`). */
export function validateSettings(type: string, state: SettingsState): Record<string, Problem> {
  const v = state.values;
  const problems: Record<string, Problem> = {};
  const { settings, secrets } = fieldsFor(type);
  const labelOf = new Map([...settings, ...secrets].map((f) => [f.key, f.label]));
  const need = (key: string): boolean => {
    if ((v[key] ?? "") !== "") return true;
    problems[key] = { key: "errRequired", label: labelOf.get(key) ?? "settingsLegend" };
    return false;
  };
  const check = (key: string, ok: boolean, problem: Problem) => {
    if (!(key in problems) && !ok) problems[key] = problem;
  };
  const connector = connectorOf(type);
  for (const f of [...settings, ...secrets]) if (f.required) need(f.key);

  if (connector === "s3") {
    if (v.s3_endpoint) check("s3_endpoint", s3Endpoint(v.s3_endpoint), { key: "errEndpointS3" });
    if (v.s3_region) check("s3_region", REGION.test(v.s3_region), { key: "errRegion" });
    if (v.s3_bucket) check("s3_bucket", BUCKET.test(v.s3_bucket), { key: "errBucket" });
    if (v.s3_prefix) {
      check("s3_prefix", trimmed(v.s3_prefix), { key: "errNoSpaces" });
      check("s3_prefix", !v.s3_prefix.startsWith("/") && !v.s3_prefix.split("/").includes(".."), {
        key: "errPrefix",
      });
    }
    for (const key of ["s3_access_key_id", "s3_secret_access_key"]) {
      if (v[key]) check(key, trimmed(v[key]!), { key: "errSecret" });
    }
  }

  if (connector === "database") {
    if (v.db_host) check("db_host", hostLiteral(v.db_host), { key: "errHost" });
    if (v.db_port) {
      const n = Number(v.db_port);
      check("db_port", /^\d+$/.test(v.db_port) && n >= 1 && n <= 65535, { key: "errPort" });
    }
    if (v.db_database) check("db_database", DB_NAME.test(v.db_database), { key: "errDatabase" });
    for (const key of ["db_schema", "db_table", "db_key_column"]) {
      if (v[key]) check(key, IDENTIFIER.test(v[key]!), { key: "errIdentifier" });
    }
    const columns = splitList(v.db_columns ?? "");
    if (v.db_columns) {
      check(
        "db_columns",
        columns.length >= 1 &&
          columns.length <= DATABASE.maxColumns &&
          columns.every((c) => IDENTIFIER.test(c)) &&
          new Set(columns).size === columns.length,
        { key: "errColumns", vars: { max: DATABASE.maxColumns } },
      );
    }
    if (v.db_sslmode) {
      check("db_sslmode", (DATABASE.sslmodes as readonly string[]).includes(v.db_sslmode), {
        key: "errRequired",
        label: "dbSslmode",
      });
    }
    if (v.db_username) check("db_username", USERNAME.test(v.db_username), { key: "errUsername" });
    if (v.db_password)
      check("db_password", !v.db_password.includes("\u0000"), { key: "errSecret" });
    if (state.filters.length > DATABASE.maxFilters) {
      problems.filters = { key: "errTooManyFilters", vars: { max: DATABASE.maxFilters } };
    }
    const allowed = new Set([...columns, v.db_key_column ?? ""]);
    state.filters.forEach((row, i) => {
      if (!IDENTIFIER.test(row.column) || !allowed.has(row.column)) {
        problems[`filter-${i}-column`] = { key: "errFilterColumn" };
      }
      if (!(DATABASE.operators as readonly string[]).includes(row.op)) {
        problems[`filter-${i}-op`] = { key: "errRequired", label: "filterOperator" };
      }
      if (filterValue(row) === undefined) problems[`filter-${i}-value`] = { key: "errFilterValue" };
    });
  }

  if (connector === "rest") {
    if (v.rest_endpoint) {
      check("rest_endpoint", restEndpoint(v.rest_endpoint), { key: "errEndpointRest" });
    }
    const params = parseParams(v.rest_params ?? "");
    const paramNames = (params ?? []).map(([k]) => k);
    check(
      "rest_params",
      params !== null &&
        params.length <= REST.maxParams &&
        params.every(([k, val]) => NAME.test(k) && val.length <= 512 && !CONTROL.test(val)) &&
        new Set(paramNames).size === paramNames.length,
      { key: "errParams", vars: { max: REST.maxParams } },
    );
    for (const key of ["rest_records_field", "rest_cursor_field", "rest_record_key"]) {
      if (v[key]) check(key, FIELD.test(v[key]!), { key: "errField" });
    }
    const taken = new Set(paramNames);
    if (v.rest_cursor_param) {
      check("rest_cursor_param", NAME.test(v.rest_cursor_param), { key: "errName" });
      check("rest_cursor_param", !taken.has(v.rest_cursor_param), { key: "errParamClash" });
    }
    if (v.rest_page_size_param) {
      check("rest_page_size_param", NAME.test(v.rest_page_size_param), { key: "errName" });
      check(
        "rest_page_size_param",
        !taken.has(v.rest_page_size_param) && v.rest_page_size_param !== v.rest_cursor_param,
        { key: "errParamClash" },
      );
    }
    if (v.rest_page_size) {
      const n = Number(v.rest_page_size);
      check("rest_page_size", /^\d+$/.test(v.rest_page_size) && n >= 1 && n <= REST.maxPageSize, {
        key: "errPageSize",
        vars: { max: REST.maxPageSize },
      });
    }
    for (const key of ["rest_version_header", "rest_auth_header"]) {
      if (v[key]) check(key, header(v[key]!), { key: "errHeader" });
    }
    if (
      v.rest_version_header &&
      v.rest_auth_header &&
      v.rest_version_header.toLowerCase() === v.rest_auth_header.toLowerCase()
    ) {
      check("rest_auth_header", false, { key: "errHeaderSame" });
    }
    const fields = splitList(v.rest_fields ?? "");
    if (v.rest_fields) {
      check(
        "rest_fields",
        fields.length >= 1 &&
          fields.length <= REST.maxFields &&
          fields.every((f) => FIELD.test(f)) &&
          new Set(fields).size === fields.length,
        { key: "errFields", vars: { max: REST.maxFields } },
      );
    }
    if (v.rest_auth_value) {
      check(
        "rest_auth_value",
        v.rest_auth_value.length <= 4096 &&
          !CONTROL.test(v.rest_auth_value) &&
          latin1(v.rest_auth_value),
        { key: "errAuthValue" },
      );
    }
    if (isTraceType(type)) {
      if (v.trace_time_field)
        check("trace_time_field", FIELD.test(v.trace_time_field), { key: "errField" });
      const start = utcInstant(v.trace_start ?? "");
      const end = utcInstant(v.trace_end ?? "");
      if (v.trace_start) check("trace_start", start !== null, { key: "errTimeFormat" });
      if (v.trace_end) check("trace_end", end !== null, { key: "errTimeFormat" });
      if (v.trace_start && v.trace_end) {
        const span = start && end ? Date.parse(end) - Date.parse(start) : -1;
        check("trace_end", span > 0 && span <= REST.maxTimeRangeDays * 86_400_000, {
          key: "errTimeRange",
          vars: { max: REST.maxTimeRangeDays },
        });
      }
      const sent = new Set([...taken, v.rest_cursor_param ?? "", v.rest_page_size_param ?? ""]);
      for (const key of ["trace_start_param", "trace_end_param"]) {
        if (v[key]) {
          check(key, NAME.test(v[key]!), { key: "errName" });
          check(key, !sent.has(v[key]!), { key: "errParamClash" });
        }
      }
      if (v.trace_start_param && v.trace_start_param === v.trace_end_param) {
        check("trace_end_param", false, { key: "errParamClash" });
      }
      const missing = schemaFields(state).some(
        (f) => f !== v.trace_time_field && (state.schema[f] ?? []).length === 0,
      );
      if (missing) problems.schema = { key: "errSchema" };
    }
  }
  return problems;
}

/** A filter's typed value, or undefined when it does not fit its type. */
export function filterValue(row: FilterRow): string | number | boolean | undefined {
  if (row.valueType === "boolean") {
    return row.value === "true" ? true : row.value === "false" ? false : undefined;
  }
  if (row.valueType === "integer") {
    if (!/^-?\d+$/.test(row.value)) return undefined;
    const n = Number(row.value);
    return Number.isSafeInteger(n) ? n : undefined;
  }
  return row.value.length <= 1024 && !row.value.includes("\u0000") ? row.value : undefined;
}

export interface SourceBody {
  connection_config?: Record<string, unknown>;
  credential?: string;
}

/** The `connection_config` and `credential` to send: exactly the connector's keys (call it only
 * after `validateSettings` found no problem). */
export function buildSourceBody(type: string, state: SettingsState): SourceBody {
  const v = state.values;
  const connector = connectorOf(type);
  if (connector === "s3") {
    return {
      connection_config: {
        endpoint: v.s3_endpoint,
        region: v.s3_region,
        bucket: v.s3_bucket,
        prefix: v.s3_prefix,
      },
      credential: JSON.stringify({
        access_key_id: v.s3_access_key_id,
        secret_access_key: v.s3_secret_access_key,
      }),
    };
  }
  if (connector === "database") {
    return {
      connection_config: {
        host: v.db_host,
        port: Number(v.db_port),
        database: v.db_database,
        schema: v.db_schema,
        table: v.db_table,
        columns: splitList(v.db_columns ?? ""),
        key_column: v.db_key_column,
        filters: state.filters.map((row) => ({
          column: row.column,
          op: row.op,
          value: filterValue(row),
        })),
        sslmode: v.db_sslmode,
      },
      credential: JSON.stringify({ username: v.db_username, password: v.db_password }),
    };
  }
  if (connector === "rest") {
    const fields = splitList(v.rest_fields ?? "");
    const config: Record<string, unknown> = {
      endpoint: v.rest_endpoint,
      params: Object.fromEntries(parseParams(v.rest_params ?? "") ?? []),
      records_field: v.rest_records_field,
      cursor_field: v.rest_cursor_field,
      cursor_param: v.rest_cursor_param,
      page_size_param: v.rest_page_size_param ? v.rest_page_size_param : null,
      page_size: Number(v.rest_page_size),
      version_header: v.rest_version_header,
      auth_header: v.rest_auth_header,
      fields: fields.length > 0 ? fields : null,
    };
    if (v.rest_record_key) config.record_key = v.rest_record_key;
    if (isTraceType(type)) {
      const timeField = v.trace_time_field ?? "";
      const schema: Record<string, string[]> = {};
      for (const f of schemaFields(state)) {
        if (f !== timeField) schema[f] = [...(state.schema[f] ?? [])].sort();
      }
      schema[timeField] = ["string"];
      config.time_field = timeField;
      config.time_range = {
        start: utcInstant(v.trace_start ?? ""),
        end: utcInstant(v.trace_end ?? ""),
      };
      config.time_params = { start: v.trace_start_param, end: v.trace_end_param };
      config.trace_schema = schema;
    }
    return { connection_config: config, credential: JSON.stringify({ value: v.rest_auth_value }) };
  }
  return {};
}

/** The non-secret settings, label and value, for the review step. */
export function previewSettings(type: string, state: SettingsState): [MH012P5Key, string][] {
  const { settings } = fieldsFor(type);
  return settings
    .filter((f) => (state.values[f.key] ?? "") !== "")
    .map((f) => [f.label, state.values[f.key]!]);
}
