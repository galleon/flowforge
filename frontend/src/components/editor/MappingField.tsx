// A JMESPath expression input with path suggestions, type hints, issues and a preview.
import { useMemo, useState } from "react";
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
