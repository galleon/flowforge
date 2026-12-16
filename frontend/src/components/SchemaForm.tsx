// A form generated from a JSON Schema: covers the shapes services usually declare
// (primitives, enums, nested objects, arrays) and falls back to a JSON editor otherwise.
import { useEffect, useState } from "react";
import type { JSONSchema } from "../api";
import { defaultValue, isArtifact, isRequired, properties, typeLabel, types } from "../lib/schema";
import { modelKind, useModels } from "../lib/models";
import { isServiceList, useServices } from "../lib/services";
import { FileInput } from "./Files";
import { HealthDot, Icon } from "./ui";

interface Props {
  schema: JSONSchema | null | undefined;
  value: any;
  onChange: (v: any) => void;
  disabled?: boolean;
  /** Property names rendered read-only with a note instead of an input. */
  hidden?: Set<string>;
  hiddenNote?: string;
}

export function SchemaForm({ schema, value, onChange, disabled, hidden, hiddenNote }: Props) {
  const props = properties(schema);
  if (!props.length) return <p className="muted small-text">No fields.</p>;
  const obj = value && typeof value === "object" ? value : {};
  return (
    <div className="schema-form">
      {props.map(([name, prop]) => (
        <Field
          key={name}
          name={name}
          schema={prop}
          required={isRequired(schema, name)}
          value={obj[name]}
          disabled={disabled || hidden?.has(name)}
          note={hidden?.has(name) ? hiddenNote : undefined}
          onChange={(v) => {
            const next = { ...obj };
            if (v === undefined) delete next[name];
            else next[name] = v;
            onChange(next);
          }}
        />
      ))}
    </div>
  );
}

function Field(props: {
  name: string;
  schema: JSONSchema;
  required: boolean;
  value: any;
  disabled?: boolean;
  note?: string;
  onChange: (v: any) => void;
}) {
  const { name, schema, required } = props;
  return (
    <div className="field">
      <div className="field-label" style={{ marginBottom: 5 }}>
        <span>{schema.title ?? name}</span>
        {required && <span className="req" title="required">*</span>}
        <span className="type">{typeLabel(schema)}</span>
      </div>
      {props.note ? <p className="field-help">{props.note}</p> : <Input {...props} />}
      {schema.description && <p className="field-help" style={{ marginTop: 4 }}>{schema.description}</p>}
    </div>
  );
}

function Input({ schema, value, onChange, disabled, name }: { schema: JSONSchema; value: any; onChange: (v: any) => void; disabled?: boolean; name: string }) {
  if (isArtifact(schema)) return <FileInput schema={schema} value={value} onChange={onChange} disabled={disabled} />;
  if (isServiceList(schema)) return <ServicePicker value={value} onChange={onChange} disabled={disabled} name={name} />;
  const mk = modelKind(schema);
  if (mk) return <ModelSelect kind={mk} value={value} onChange={onChange} disabled={disabled} name={name} fallback={schema.default} />;
  const t = (types(schema) ?? []).filter((x) => x !== "null");
  const kind = t.length === 1 ? t[0] : schema.properties ? "object" : null;

  if (Array.isArray(schema.enum)) {
    return (
      <select value={value === undefined ? "" : JSON.stringify(value)} disabled={disabled}
        onChange={(e) => onChange(e.target.value === "" ? undefined : JSON.parse(e.target.value))}>
        <option value="">{schema.default !== undefined ? `Default: ${String(schema.default)}` : "—"}</option>
        {schema.enum.map((v: unknown) => (
          <option key={JSON.stringify(v)} value={JSON.stringify(v)}>{String(v)}</option>
        ))}
      </select>
    );
  }
  switch (kind) {
    case "string": {
      const secret = schema.format === "password" || schema["x-secret"];
      const short = secret || schema.format || (schema.maxLength && schema.maxLength <= 120)
        || (typeof schema.default === "string" && schema.default.length <= 80 && !schema.default.includes("\n"));
      return short ? (
        <input type={secret ? "password" : "text"} value={value ?? ""} disabled={disabled} aria-label={name}
          placeholder={schema.examples?.[0] ?? (typeof schema.default === "string" ? schema.default : "")} onChange={(e) => onChange(e.target.value === "" ? undefined : e.target.value)} />
      ) : (
        <textarea rows={2} value={value ?? ""} disabled={disabled} aria-label={name}
          placeholder={schema.examples?.[0] ?? (typeof schema.default === "string" ? schema.default : "")} onChange={(e) => onChange(e.target.value === "" ? undefined : e.target.value)} />
      );
    }
    case "integer":
    case "number":
      return (
        <input type="number" step={kind === "integer" ? 1 : "any"} value={value ?? ""} disabled={disabled} aria-label={name}
          min={schema.minimum} max={schema.maximum} placeholder={schema.default !== undefined ? String(schema.default) : ""}
          onChange={(e) => onChange(e.target.value === "" ? undefined : Number(e.target.value))} />
      );
    case "boolean":
      return (
        <label className="row small-text">
          <input type="checkbox" checked={!!value} disabled={disabled} onChange={(e) => onChange(e.target.checked)} />
          {value ? "true" : "false"}
        </label>
      );
    case "object":
      if (properties(schema).length) {
        return (
          <div className="schema-object">
            <SchemaForm schema={schema} value={value ?? {}} disabled={disabled}
              onChange={(v) => onChange(Object.keys(v).length ? v : undefined)} />
          </div>
        );
      }
      break;
    case "array": {
      const items = schema.items as JSONSchema | undefined;
      const itemKind = types(items)?.[0];
      if (items && itemKind && itemKind !== "array") {
        const list: any[] = Array.isArray(value) ? value : [];
        const set = (next: any[]) => onChange(next.length ? next : undefined);
        return (
          <div className="stack tight">
            {list.map((item, i) => (
              <div key={i} className="array-item">
                <Input schema={items} value={item} disabled={disabled} name={`${name}[${i}]`}
                  onChange={(v) => set(list.map((x, j) => (j === i ? v : x)))} />
                <button className="ghost icon" disabled={disabled} aria-label="Remove item"
                  onClick={() => set(list.filter((_, j) => j !== i))}>
                  <Icon name="x" />
                </button>
              </div>
            ))}
            <div>
              <button className="small" disabled={disabled} onClick={() => set([...list, defaultValue(items) ?? (itemKind === "object" ? {} : null)])}>
                <Icon name="plus" size={14} /> Add item
              </button>
            </div>
          </div>
        );
      }
      break;
    }
  }
  return <JsonInput value={value} onChange={onChange} disabled={disabled}
    placeholder={schema.default != null ? `Default: ${summarize(schema.default)}` : undefined} />;
}

/** A short description of a JSON value, for placeholders: objects and arrays by size, scalars as is. */
export function summarize(v: unknown): string {
  if (Array.isArray(v)) return `${v.length} item${v.length === 1 ? "" : "s"}`;
  if (v && typeof v === "object") {
    const o = v as Record<string, unknown>;
    if (o.type === "object" && o.properties && typeof o.properties === "object") {
      const n = Object.keys(o.properties as object).length;
      return `a JSON Schema with ${n} field${n === 1 ? "" : "s"}`;
    }
    const n = Object.keys(o).length;
    return `an object with ${n} key${n === 1 ? "" : "s"}`;
  }
  const s = typeof v === "string" ? v : JSON.stringify(v);
  return s.length > 90 ? `${s.slice(0, 90)}…` : s;
}

/** Free JSON editing, committed only when the text parses. */
export function JsonInput({ value, onChange, disabled, rows = 4, placeholder }: {
  value: any; onChange: (v: any) => void; disabled?: boolean; rows?: number; placeholder?: string;
}) {
  const [text, setText] = useState(() => (value === undefined ? "" : JSON.stringify(value, null, 2)));
  const [bad, setBad] = useState(false);
  useEffect(() => {
    // Follow outside changes unless the user is mid-edit with invalid JSON.
    if (!bad) setText(value === undefined ? "" : JSON.stringify(value, null, 2));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [JSON.stringify(value)]);
  return (
    <div className="stack tight">
      <textarea className="code-input" rows={rows} value={text} disabled={disabled} placeholder={placeholder}
        onChange={(e) => {
          setText(e.target.value);
          if (!e.target.value.trim()) {
            setBad(false);
            onChange(undefined);
            return;
          }
          try {
            onChange(JSON.parse(e.target.value));
            setBad(false);
          } catch {
            setBad(true);
          }
        }} />
      {bad && <span className="error-text small-text">Not valid JSON yet</span>}
    </div>
  );
}

/** Read-only table of a schema's top-level fields. */
export function SchemaTable({ schema }: { schema: JSONSchema | null | undefined }) {
  const props = properties(schema);
  if (!props.length) return <p className="muted small-text">None.</p>;
  return (
    <table className="field-table">
      <tbody>
        {props.map(([name, p]) => (
          <tr key={name}>
            <td>
              <code>{name}</code>
              {isRequired(schema, name) && <span className="req"> *</span>}
            </td>
            <td><span className="type">{typeLabel(p)}</span></td>
            <td className="muted small-text">
              {p.description}
              {p.default !== undefined && <span className="faint"> (default {JSON.stringify(p.default)})</span>}
              {(p["x-secret"] || p.format === "password") && <span className="badge warn" style={{ marginLeft: 6 }}>secret</span>}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

/** Pick the services an agent may call (config fields marked x-services): names, newest version. */
function ServicePicker({ value, onChange, disabled, name }: {
  value: any; onChange: (v: any) => void; disabled?: boolean; name: string;
}) {
  const services = useServices();
  const chosen: string[] = Array.isArray(value) ? value : [];
  const byName = new Map<string, { title: string; description: string; count: number }>();
  for (const s of services ?? []) {
    if (s.adapter === "builtin") continue; // (run by the engine: not callable as tools)
    const e = byName.get(s.name);
    byName.set(s.name, { title: s.title, description: s.description, count: (e?.count ?? 0) + 1 });
  }
  const names = [...byName.keys()].filter((n) => n !== "agent" && !chosen.includes(n)).sort();
  const set = (next: string[]) => onChange(next.length ? next : undefined);
  return (
    <div className="stack tight">
      {chosen.length > 0 && (
        <div className="chips">
          {chosen.map((n) => (
            <span key={n} className="chip" title={byName.get(n.split("@")[0])?.description}>
              <code>{n}</code>{services && !byName.has(n.split("@")[0]) && <span className="error-text"> (not registered)</span>}
              {!disabled && <button type="button" className="ghost small" aria-label={`Remove ${n}`} onClick={() => set(chosen.filter((x) => x !== n))}><Icon name="x" size={11} /></button>}
            </span>
          ))}
        </div>
      )}
      {!disabled && (
        <select value="" aria-label={`Add to ${name}`} onChange={(e) => e.target.value && set([...chosen, e.target.value])}>
          <option value="">{chosen.length ? "Add a tool…" : "Choose the tools…"}</option>
          {names.map((n) => <option key={n} value={n}>{n} · {byName.get(n)!.title}</option>)}
        </select>
      )}
    </div>
  );
}

/** Pick one of the declared models of a kind (config fields marked x-model). */
function ModelSelect({ kind, value, onChange, disabled, name, fallback }: {
  kind: string; value: any; onChange: (v: any) => void; disabled?: boolean; name: string; fallback?: unknown;
}) {
  const models = useModels();
  const options = (models ?? []).filter((m) => m.kind === kind);
  const current = options.find((m) => m.name === value);
  return (
    <div className="stack tight">
      <select value={value ?? ""} disabled={disabled} aria-label={name} onChange={(e) => onChange(e.target.value || undefined)}>
        <option value="">{typeof fallback === "string" && fallback ? `Default: ${fallback}` : "—"}</option>
        {options.map((m) => <option key={m.id} value={m.name}>{m.name} · {m.model}{m.last_health === "down" ? " (down)" : ""}</option>)}
        {value && !current && models && <option value={value}>{value} (not declared)</option>}
      </select>
      {models && !options.length && <span className="field-help">No {kind} model declared yet: an admin adds them on the Models page.</span>}
      {current && <span className="row small-text muted"><HealthDot health={current.last_health} /> {current.last_health ?? "not checked"}{current.dims ? ` · ${current.dims} dims` : ""}</span>}
    </div>
  );
}
