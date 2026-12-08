// A JMESPath expression input with path suggestions, type hints, issues and a preview.
import { useMemo, useRef, useState } from "react";
import { api, type Issue, type JSONSchema } from "../../api";
import { compatible, typeLabel, type PathOption } from "../../lib/schema";
import { Icon } from "../ui";

export interface OptionGroup {
  label: string;
  /** Set for node groups: picking one of its paths may add an edge from this node. */
  nodeId?: string;
  options: PathOption[];
}

interface Props {
  label: string;
  required?: boolean;
  target?: JSONSchema | null;
  description?: string;
  value: string;
  onChange: (v: string) => void;
  onPick?: (group: OptionGroup) => void;
  groups: OptionGroup[];
  issues: Issue[];
  readOnly: boolean;
  sampleContext: () => unknown;
  onFix?: (issue: Issue) => (() => void) | null;
  extra?: React.ReactNode;
}

export function MappingField(p: Props) {
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const [preview, setPreview] = useState<{ ok: boolean; text: string } | null>(null);

  const flat = useMemo(() => {
    const q = p.value.trim().toLowerCase();
    const out: { group: OptionGroup; opt: PathOption }[] = [];
    for (const g of p.groups) {
      for (const opt of g.options) {
        if (!q || opt.path.toLowerCase().includes(q)) out.push({ group: g, opt });
      }
    }
    return out.slice(0, 80);
  }, [p.groups, p.value]);

  const pick = (i: number) => {
    const item = flat[i];
    if (!item) return;
    p.onChange(item.opt.path);
    p.onPick?.(item.group);
    setOpen(false);
    setPreview(null);
  };

  const runPreview = async () => {
    try {
      const { result } = await api.post<{ result: unknown }>("/workflows/mapping/evaluate", { expression: p.value, context: p.sampleContext() });
      setPreview({ ok: true, text: JSON.stringify(result, null, 2) });
    } catch (e) {
      setPreview({ ok: false, text: (e as Error).message });
    }
  };

  let lastGroup: OptionGroup | null = null;
  return (
    <div className="mapping">
      <div className="field-label">
        <code>{p.label}</code>
        {p.required && <span className="req" title="required">*</span>}
        {p.target !== undefined && <span className="type">{typeLabel(p.target)}</span>}
        <span className="spacer" />
        {p.extra}
      </div>
      <div className="mapping-input">
        <input
          className="code-input"
          value={p.value}
          placeholder={p.required ? "required: pick a path or type JMESPath" : "not mapped"}
          disabled={p.readOnly}
          spellCheck={false}
          aria-label={`Mapping for ${p.label}`}
          onFocus={() => setOpen(true)}
          onBlur={() => setTimeout(() => setOpen(false), 120)}
          onChange={(e) => {
            p.onChange(e.target.value);
            setOpen(true);
            setActive(0);
            setPreview(null);
          }}
          onKeyDown={(e) => {
            if (!open || !flat.length) return;
            if (e.key === "ArrowDown") { e.preventDefault(); setActive((a) => Math.min(a + 1, flat.length - 1)); }
            else if (e.key === "ArrowUp") { e.preventDefault(); setActive((a) => Math.max(a - 1, 0)); }
            else if (e.key === "Enter") { e.preventDefault(); pick(active); }
            else if (e.key === "Escape") setOpen(false);
          }}
        />
        {open && !p.readOnly && flat.length > 0 && (
          <div className="suggest" role="listbox">
            {flat.map(({ group, opt }, i) => {
              const head = group !== lastGroup ? <div className="suggest-group">{group.label}</div> : null;
              lastGroup = group;
              const ok = p.target == null || compatible(opt.schema, p.target);
              return (
                <div key={`${group.label}:${opt.path}`}>
                  {head}
                  <div role="option" aria-selected={i === active} className={`suggest-item ${i === active ? "active" : ""} ${ok ? "" : "bad"}`}
                    onMouseDown={(e) => { e.preventDefault(); pick(i); }} onMouseEnter={() => setActive(i)}
                    title={ok ? undefined : "type does not match this input"}>
                    <span>{opt.path}</span>
                    <span className="t">{typeLabel(opt.schema)}</span>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>
      {p.description && <span className="field-help">{p.description}</span>}
      {p.issues.map((i, k) => {
        const fix = p.onFix?.(i);
        return (
          <div key={k} className={`issue ${i.level}`}>
            <Icon name="alert" size={14} />
            <span>{i.message}</span>
            {fix && !p.readOnly && <button className="small" onClick={fix}><Icon name="link" size={13} /> Connect</button>}
          </div>
        );
      })}
      {p.value.trim() && (
        <div className="row">
          <button className="ghost small" onClick={runPreview}><Icon name="eye" size={13} /> Preview with sample data</button>
        </div>
      )}
      {preview && <div className="preview" style={preview.ok ? undefined : { color: "var(--err)" }}>{preview.text}</div>}
    </div>
  );
}

/**
 * A text template input: Jinja placeholders over the same context as expressions, e.g.
 * "Summarise for {{ params.audience }}: {{ nodes.fetch.outputs.text }}". Values are inserted
 * from the same suggestions; the preview renders it on sample data.
 */
export function TemplateField(p: Props) {
  const ref = useRef<HTMLTextAreaElement>(null);
  const [preview, setPreview] = useState<{ ok: boolean; text: string } | null>(null);

  const insert = (key: string) => {
    const [gi, oi] = key.split(":").map(Number);
    const group = p.groups[gi];
    const opt = group?.options[oi];
    if (!opt) return;
    const el = ref.current;
    const at = el ? el.selectionStart : p.value.length;
    const end = el ? el.selectionEnd : p.value.length;
    const snippet = `{{ ${opt.path} }}`;
    p.onChange(p.value.slice(0, at) + snippet + p.value.slice(end));
    p.onPick?.(group);
    setPreview(null);
    requestAnimationFrame(() => {
      el?.focus();
      el?.setSelectionRange(at + snippet.length, at + snippet.length);
    });
  };
  const runPreview = async () => {
    try {
      const { result } = await api.post<{ result: string }>("/workflows/mapping/evaluate", { template: p.value, context: p.sampleContext() });
      setPreview({ ok: true, text: result });
    } catch (e) {
      setPreview({ ok: false, text: (e as Error).message });
    }
  };

  return (
    <div className="mapping">
      <div className="field-label">
        <code>{p.label}</code>
        {p.required && <span className="req" title="required">*</span>}
        {p.target !== undefined && <span className="type">{typeLabel(p.target)}</span>}
        <span className="spacer" />
        {p.extra}
      </div>
      <textarea
        ref={ref}
        className="code-input template-input"
        rows={Math.min(14, Math.max(4, p.value.split("\n").length + 1))}
        value={p.value}
        disabled={p.readOnly}
        spellCheck={false}
        aria-label={`Template for ${p.label}`}
        placeholder={"Text with placeholders, e.g.\nSummarise for {{ params.audience }}:\n{{ nodes.fetch.outputs.text }}"}
        onChange={(e) => { p.onChange(e.target.value); setPreview(null); }}
      />
      {!p.readOnly && (
        <div className="row">
          <select className="small" value="" aria-label={`Insert a value into ${p.label}`} onChange={(e) => e.target.value && insert(e.target.value)}>
            <option value="">Insert a value…</option>
            {p.groups.map((g, gi) => (
              <optgroup key={gi} label={g.label}>
                {g.options.slice(0, 60).map((o, oi) => <option key={o.path} value={`${gi}:${oi}`}>{o.path} · {typeLabel(o.schema)}</option>)}
              </optgroup>
            ))}
          </select>
          <span className="faint small-text" title={"Jinja syntax: {% for x in list %}…{% endfor %}, {% if cond %}…{% endif %}, filters such as | join(', '), | upper, | json"}>Jinja: {"{% for %}, {% if %}, | json"}</span>
        </div>
      )}
      {p.description && <span className="field-help">{p.description}</span>}
      {p.issues.map((i, k) => {
        const fix = p.onFix?.(i);
        return (
          <div key={k} className={`issue ${i.level}`}>
            <Icon name="alert" size={14} />
            <span>{i.message}</span>
            {fix && !p.readOnly && <button className="small" onClick={fix}><Icon name="link" size={13} /> Connect</button>}
          </div>
        );
      })}
      {p.value.trim() && (
        <div className="row">
          <button className="ghost small" onClick={runPreview}><Icon name="eye" size={13} /> Preview with sample data</button>
        </div>
      )}
      {preview && <div className="preview template-preview" style={preview.ok ? undefined : { color: "var(--err)" }}>{preview.text}</div>}
    </div>
  );
}
