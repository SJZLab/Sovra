// FTF-H012-P5: the per-type source settings and credentials inside the FTF-0500A source form.
//
// Each source type shows exactly the settings its connector reads (`dataset_source_config.ts`):
// grouped in two fieldsets (settings, credentials), labels above fields, optional/required marked,
// errors under the field and linked by aria-describedby (NN/g forms, H5/H9). A direct-upload
// connection shows a note instead: it has no source settings.
import type { ReactNode } from "react";

import { Button, Field } from "../ui";
import { dirFor, phrase, resolveLocale, type Locale } from "../ui/phrases";
import { DATABASE, REST } from "./dataset_source_contract.gen";
import {
  connectorOf,
  fieldsFor,
  isTraceType,
  problemText,
  schemaFields,
  splitList,
  type FilterRow,
  type Problem,
  type SettingField,
  type SettingsState,
  type ValueType,
} from "./dataset_source_config";
import { t5, type MH012P5Key } from "./strings_h012_p5";

export const settingId = (key: string) => `dataset-source-setting-${key}`;

const OP_LABEL: Record<string, MH012P5Key> = {
  eq: "opEq",
  ne: "opNe",
  lt: "opLt",
  le: "opLe",
  gt: "opGt",
  ge: "opGe",
};
const TYPE_LABEL: Record<string, MH012P5Key> = {
  string: "typeString",
  integer: "typeInteger",
  number: "typeNumber",
  boolean: "typeBoolean",
  object: "typeObject",
  array: "typeArray",
  null: "typeNull",
};
const VALUE_TYPES: [ValueType, MH012P5Key][] = [
  ["text", "valueTypeText"],
  ["integer", "valueTypeInteger"],
  ["boolean", "valueTypeBoolean"],
];

const blockLabel = { display: "block", marginBlockEnd: "var(--space-1)" } as const;
const controlStyle = { minBlockSize: "var(--target-min)" } as const;
const fieldsetStyle = {
  display: "grid",
  gap: "var(--space-3)",
  marginBlock: "var(--space-3)",
} as const;

/** A labelled select or textarea laid out exactly like `Field` (label, helper, control, error). */
function Control({
  id,
  label,
  helper,
  error,
  required,
  locale,
  children,
}: {
  id: string;
  label: string;
  helper?: string;
  error?: string;
  required: boolean;
  locale: Locale;
  children: (describedBy: string | undefined) => ReactNode;
}) {
  const describedBy =
    [helper ? `${id}-helper` : null, error ? `${id}-error` : null].filter(Boolean).join(" ") ||
    undefined;
  return (
    <div lang={resolveLocale(locale)} dir={dirFor(locale)}>
      <label htmlFor={id} style={blockLabel}>
        {label} <span>{phrase(required ? "fieldRequired" : "fieldOptional", locale)}</span>
      </label>
      {helper ? <div id={`${id}-helper`}>{helper}</div> : null}
      {children(describedBy)}
      {error ? (
        <div id={`${id}-error`} role="alert" style={{ overflowWrap: "anywhere" }}>
          {error}
        </div>
      ) : null}
    </div>
  );
}

export interface SettingsProps {
  type: string;
  state: SettingsState;
  onChange: (next: SettingsState) => void;
  /** The problems to show now (the form shows a field's once it was left or Review was tried). */
  shown: Record<string, Problem>;
  onLeave: (key: string) => void;
  locale: Locale;
  disabled?: boolean;
}

export function DatasetSourceSettings({
  type,
  state,
  onChange,
  shown,
  onLeave,
  locale,
  disabled,
}: SettingsProps) {
  const connector = connectorOf(type);
  if (connector === null) {
    return (
      <p data-testid="dataset-source-upload-note" role="note">
        {t5("uploadNote", locale)}
      </p>
    );
  }
  const { settings, secrets } = fieldsFor(type);
  const errorOf = (key: string) => (shown[key] ? problemText(shown[key]!, locale) : undefined);
  const setValue = (key: string, value: string) =>
    onChange({ ...state, values: { ...state.values, [key]: value } });

  const renderField = (f: SettingField) => {
    const id = settingId(f.key);
    const label = t5(f.label, locale);
    const helper = f.help ? t5(f.help, locale) : undefined;
    const value = state.values[f.key] ?? "";
    const common = {
      id,
      "data-testid": id,
      disabled,
      onBlur: () => onLeave(f.key),
    };
    if (f.kind === "lines") {
      return (
        <Control
          key={f.key}
          id={id}
          label={label}
          helper={helper}
          error={errorOf(f.key)}
          required={f.required}
          locale={locale}
        >
          {(describedBy) => (
            <textarea
              {...common}
              rows={3}
              dir="ltr"
              value={value}
              aria-describedby={describedBy}
              aria-invalid={errorOf(f.key) ? true : undefined}
              onChange={(e) => setValue(f.key, e.target.value)}
              style={controlStyle}
            />
          )}
        </Control>
      );
    }
    if (f.kind === "sslmode") {
      return (
        <Control
          key={f.key}
          id={id}
          label={label}
          error={errorOf(f.key)}
          required={f.required}
          locale={locale}
        >
          {(describedBy) => (
            <select
              {...common}
              value={value}
              aria-describedby={describedBy}
              onChange={(e) => setValue(f.key, e.target.value)}
              style={controlStyle}
            >
              {DATABASE.sslmodes.map((mode) => (
                <option key={mode} value={mode}>
                  {t5(mode === "verify-full" ? "sslmodeVerifyFull" : "sslmodeRequire", locale)}
                </option>
              ))}
            </select>
          )}
        </Control>
      );
    }
    // FTF-H012-P5 (control-plane rulings): every credential field is a password input with
    // autocomplete="new-password" (Chrome ignores "off" on a password field and would offer the
    // user's own saved password; ruling A4). Its value is never rendered back, stored in the URL
    // or browser storage, or logged, and the form clears it after a successful create.
    const inputType =
      f.secret || f.kind === "secret"
        ? "password"
        : f.kind === "url"
          ? "url"
          : f.kind === "number"
            ? "number"
            : "text";
    return (
      <Field
        key={f.key}
        {...common}
        label={label}
        helper={helper}
        error={errorOf(f.key)}
        requirement={f.required ? "required" : "optional"}
        locale={locale}
        type={inputType}
        dir="ltr"
        autoComplete={f.secret ? "new-password" : undefined}
        spellCheck={false}
        value={value}
        onChange={(e) => setValue(f.key, e.target.value)}
      />
    );
  };

  return (
    <div data-testid="dataset-source-settings" data-connector={connector}>
      <fieldset data-testid="dataset-source-settings-fieldset" style={fieldsetStyle}>
        <legend>{t5("settingsLegend", locale)}</legend>
        {settings.map(renderField)}
        {connector === "database" ? (
          <Filters
            state={state}
            onChange={onChange}
            shown={shown}
            locale={locale}
            disabled={disabled}
          />
        ) : null}
        {isTraceType(type) ? (
          <TraceSchema state={state} onChange={onChange} shown={shown} locale={locale} />
        ) : null}
      </fieldset>
      <fieldset data-testid="dataset-source-credentials-fieldset" style={fieldsetStyle}>
        <legend>{t5("credentialLegend", locale)}</legend>
        {secrets.map(renderField)}
      </fieldset>
    </div>
  );
}

function Filters({
  state,
  onChange,
  shown,
  locale,
  disabled,
}: {
  state: SettingsState;
  onChange: (next: SettingsState) => void;
  shown: Record<string, Problem>;
  locale: Locale;
  disabled?: boolean;
}) {
  const columns = [
    ...new Set([...splitList(state.values.db_columns ?? ""), state.values.db_key_column ?? ""]),
  ].filter((c) => c !== "");
  const update = (i: number, patch: Partial<FilterRow>) =>
    onChange({
      ...state,
      filters: state.filters.map((row, j) => (j === i ? { ...row, ...patch } : row)),
    });
  const errorOf = (key: string) => (shown[key] ? problemText(shown[key]!, locale) : undefined);
  return (
    <fieldset data-testid="dataset-source-filters" style={fieldsetStyle}>
      <legend>{t5("dbFilters", locale)}</legend>
      <div id="dataset-source-filters-help">{t5("dbFiltersHelp", locale)}</div>
      {errorOf("filters") ? (
        <div role="alert" data-testid="dataset-source-filters-error">
          {errorOf("filters")}
        </div>
      ) : null}
      {state.filters.map((row, i) => {
        const n = i + 1;
        const base = `filter-${i}`;
        return (
          <fieldset key={i} data-testid={`dataset-source-${base}`} style={fieldsetStyle}>
            <legend>{t5("filterNumber", locale, { n })}</legend>
            <Control
              id={settingId(`${base}-column`)}
              label={t5("filterColumn", locale)}
              error={errorOf(`${base}-column`)}
              required
              locale={locale}
            >
              {(describedBy) => (
                <select
                  id={settingId(`${base}-column`)}
                  data-testid={settingId(`${base}-column`)}
                  value={row.column}
                  disabled={disabled}
                  aria-describedby={describedBy}
                  onChange={(e) => update(i, { column: e.target.value })}
                  style={controlStyle}
                >
                  <option value="">{phrase("selectPlaceholder", locale)}</option>
                  {columns.map((c) => (
                    <option key={c} value={c}>
                      {c}
                    </option>
                  ))}
                </select>
              )}
            </Control>
            <Control
              id={settingId(`${base}-op`)}
              label={t5("filterOperator", locale)}
              error={errorOf(`${base}-op`)}
              required
              locale={locale}
            >
              {(describedBy) => (
                <select
                  id={settingId(`${base}-op`)}
                  data-testid={settingId(`${base}-op`)}
                  value={row.op}
                  disabled={disabled}
                  aria-describedby={describedBy}
                  onChange={(e) => update(i, { op: e.target.value })}
                  style={controlStyle}
                >
                  {DATABASE.operators.map((op) => (
                    <option key={op} value={op}>
                      {t5(OP_LABEL[op]!, locale)}
                    </option>
                  ))}
                </select>
              )}
            </Control>
            <Control
              id={settingId(`${base}-type`)}
              label={t5("filterValueType", locale)}
              required
              locale={locale}
            >
              {(describedBy) => (
                <select
                  id={settingId(`${base}-type`)}
                  data-testid={settingId(`${base}-type`)}
                  value={row.valueType}
                  disabled={disabled}
                  aria-describedby={describedBy}
                  onChange={(e) =>
                    update(i, {
                      valueType: e.target.value as ValueType,
                      value: e.target.value === "boolean" ? "true" : "",
                    })
                  }
                  style={controlStyle}
                >
                  {VALUE_TYPES.map(([value, label]) => (
                    <option key={value} value={value}>
                      {t5(label, locale)}
                    </option>
                  ))}
                </select>
              )}
            </Control>
            {row.valueType === "boolean" ? (
              <Control
                id={settingId(`${base}-value`)}
                label={t5("filterValue", locale)}
                error={errorOf(`${base}-value`)}
                required
                locale={locale}
              >
                {(describedBy) => (
                  <select
                    id={settingId(`${base}-value`)}
                    data-testid={settingId(`${base}-value`)}
                    value={row.value}
                    disabled={disabled}
                    aria-describedby={describedBy}
                    onChange={(e) => update(i, { value: e.target.value })}
                    style={controlStyle}
                  >
                    <option value="true">{t5("booleanTrue", locale)}</option>
                    <option value="false">{t5("booleanFalse", locale)}</option>
                  </select>
                )}
              </Control>
            ) : (
              <Field
                id={settingId(`${base}-value`)}
                data-testid={settingId(`${base}-value`)}
                label={t5("filterValue", locale)}
                error={errorOf(`${base}-value`)}
                requirement="required"
                locale={locale}
                type={row.valueType === "integer" ? "number" : "text"}
                dir="ltr"
                disabled={disabled}
                value={row.value}
                onChange={(e) => update(i, { value: e.target.value })}
              />
            )}
            <Button
              variant="secondary"
              data-testid={`dataset-source-${base}-remove`}
              disabled={disabled}
              onClick={() =>
                onChange({ ...state, filters: state.filters.filter((_, j) => j !== i) })
              }
            >
              {t5("removeFilter", locale, { n })}
            </Button>
          </fieldset>
        );
      })}
      <Button
        variant="secondary"
        data-testid="dataset-source-add-filter"
        aria-describedby="dataset-source-filters-help"
        disabled={disabled || state.filters.length >= DATABASE.maxFilters}
        onClick={() =>
          onChange({
            ...state,
            filters: [...state.filters, { column: "", op: "eq", valueType: "text", value: "" }],
          })
        }
      >
        {t5("addFilter", locale)}
      </Button>
    </fieldset>
  );
}

function TraceSchema({
  state,
  onChange,
  shown,
  locale,
}: {
  state: SettingsState;
  onChange: (next: SettingsState) => void;
  shown: Record<string, Problem>;
  locale: Locale;
}) {
  const timeField = state.values.trace_time_field ?? "";
  const fields = schemaFields(state).filter((f) => f !== timeField);
  const toggle = (field: string, kind: string) => {
    const current = new Set(state.schema[field] ?? []);
    if (current.has(kind)) current.delete(kind);
    else current.add(kind);
    onChange({ ...state, schema: { ...state.schema, [field]: [...current] } });
  };
  const error = shown.schema ? problemText(shown.schema, locale) : undefined;
  return (
    <fieldset
      data-testid="dataset-source-trace-schema"
      aria-describedby={`dataset-source-trace-schema-help${error ? " dataset-source-trace-schema-error" : ""}`}
      style={fieldsetStyle}
    >
      <legend>{t5("traceSchemaLegend", locale)}</legend>
      <div id="dataset-source-trace-schema-help">{t5("traceSchemaHelp", locale)}</div>
      {error ? (
        <div id="dataset-source-trace-schema-error" role="alert">
          {error}
        </div>
      ) : null}
      {fields.length === 0 ? <p>{t5("traceSchemaEmpty", locale)}</p> : null}
      {fields.map((field) => (
        <fieldset key={field} data-testid={`dataset-source-schema-${field}`} style={fieldsetStyle}>
          <legend>
            <bdi>{field}</bdi>
          </legend>
          <div style={{ display: "flex", flexWrap: "wrap", gap: "var(--space-3)" }}>
            {REST.traceTypes.map((kind) => (
              <label key={kind} style={{ minBlockSize: "var(--target-min)" }}>
                <input
                  type="checkbox"
                  data-testid={`dataset-source-schema-${field}-${kind}`}
                  checked={(state.schema[field] ?? []).includes(kind)}
                  onChange={() => toggle(field, kind)}
                />{" "}
                {t5(TYPE_LABEL[kind]!, locale)}
              </label>
            ))}
          </div>
        </fieldset>
      ))}
      {timeField ? (
        <p data-testid="dataset-source-schema-time-field">
          {t5("traceTimeFieldFixed", locale, { field: timeField })}
        </p>
      ) : null}
    </fieldset>
  );
}
