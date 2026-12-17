import { useEffect, useMemo, useState } from "react";
import {
  api, type Dashboard, type GroupKey, type MetricInfo, type MetricsCatalog, type MetricsQuery, type MetricsResult,
  type Widget, type WorkflowSummary,
} from "../api";
import { atLeast, useAuth } from "../auth";
import { ChartTable, formatValue, Sparkline, TimeChart, type Series } from "../components/charts";
import { Dialog, ErrorText, Icon, useLoad, useToast } from "../components/ui";

const RANGES = [7, 30, 90, 365];
const TZ = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
const OTHER = "__other__";

function isoDay(d: Date): string {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

function windowOf(days: number): { start: string; end: string } {
  const end = new Date();
  const start = new Date(end);
  start.setDate(end.getDate() - (days - 1));
  return { start: isoDay(start), end: isoDay(end) };
}

// Color follows the entity: a key keeps its slot for the whole session; "Other" is neutral gray,
// statuses wear the status colors (with their labels in legends and tooltips).
const SLOTS = 7;
const assigned = new Map<string, number>();
const STATUS: Record<string, string> = {
  succeeded: "var(--st-good)", failed: "var(--st-critical)", cancelled: "var(--viz-muted)",
  running: "var(--series-1)", queued: "var(--series-7)",
};

function colors(group: GroupKey | null | undefined, keys: string[]): Record<string, string> {
  const out: Record<string, string> = {};
  const used = new Set<number>();
  for (const k of keys) {
    if (k === OTHER) { out[k] = "var(--viz-muted)"; continue; }
    if (group === "status" && STATUS[k]) { out[k] = STATUS[k]; continue; }
    const id = `${group}:${k}`;
    if (!assigned.has(id)) assigned.set(id, [...assigned.keys()].filter((x) => x.startsWith(`${group}:`)).length % SLOTS);
    let slot = assigned.get(id)!;
    for (let t = 0; used.has(slot) && t < SLOTS; t++) slot = (slot + 1) % SLOTS;  // no two series share a color
    used.add(slot);
    out[k] = `var(--series-${slot + 1})`;
  }
  return out;
}

interface Scope {
  start: string;
  end: string;
  days: number;
  workflowId: string | null;
  reference: string;
}

export function Overview() {
  const toast = useToast();
  const { user } = useAuth();
  const { data: catalog, error: catError } = useLoad(() => api.get<MetricsCatalog>("/metrics/catalog"), []);
  const { data: workflows } = useLoad(() => api.get<WorkflowSummary[]>("/workflows"), []);
  const [dash, setDash] = useState<Dashboard>();
  const [error, setError] = useState<unknown>();
  const [editing, setEditing] = useState(false);
  const [editWidget, setEditWidget] = useState<Widget | "new" | null>(null);
  const [workflowId, setWorkflowId] = useState<string | null>(null);

  useEffect(() => { api.get<Dashboard>("/dashboard").then(setDash).catch(setError); }, []);

  const save = async (next: Dashboard) => {
    setDash(next);  // at once; the server confirms
    try {
      setDash(await api.put<Dashboard>("/dashboard", { settings: next.settings, widgets: next.widgets }));
    } catch (e) {
      toast((e as Error).message, "error");
    }
  };
  const reset = async () => {
    if (!confirm("Go back to the default Overview? Your widgets are removed.")) return;
    await api.del("/dashboard");
    setDash(await api.get<Dashboard>("/dashboard"));
  };

  if (error || catError) return <div className="page"><ErrorText error={error ?? catError} /></div>;
  if (!dash || !catalog) return <div className="page"><p className="muted">Loading…</p></div>;

  const metricsBy = Object.fromEntries(catalog.metrics.map((m) => [m.key, m]));
  const days = dash.settings.days;
  const scope: Scope = { ...windowOf(days), days, workflowId, reference: dash.settings.reference_model };
  const setSettings = (s: Partial<Dashboard["settings"]>) => save({ ...dash, settings: { ...dash.settings, ...s } });
  const widgets = dash.widgets;
  const move = (i: number, d: number) => {
    const w = [...widgets];
    const j = i + d;
    if (j < 0 || j >= w.length) return;
    [w[i], w[j]] = [w[j], w[i]];
    save({ ...dash, widgets: w });
  };

  return (
    <div className="page overview">
      <div className="page-head">
        <div>
          <h1>Overview</h1>
          <p>Runs, tokens and costs {atLeast(user, "admin") ? "across the platform" : "of your runs (yours, your instances' and the ones you approve)"}{dash.is_default ? "" : " · your layout"}.</p>
        </div>
        <div className="row">
          {editing && <button onClick={reset} disabled={dash.is_default}>Reset to default</button>}
          {editing && <button onClick={() => setEditWidget("new")}><Icon name="plus" /> Add widget</button>}
          <button className={editing ? "primary" : ""} onClick={() => setEditing(!editing)}>
            {editing ? <><Icon name="check" /> Done</> : <><Icon name="grid" /> Customize</>}
          </button>
        </div>
      </div>

      <div className="filter-row" role="group" aria-label="Filters for every widget">
        <div className="segmented" role="radiogroup" aria-label="Period">
          {RANGES.map((d) => (
            <button key={d} role="radio" aria-checked={days === d} className={days === d ? "on" : ""} onClick={() => setSettings({ days: d })}>
              {d === 365 ? "12 months" : `${d} days`}
            </button>
          ))}
        </div>
        <label className="filter">
          <span>Workflow</span>
          <select value={workflowId ?? ""} onChange={(e) => setWorkflowId(e.target.value || null)}>
            <option value="">All workflows</option>
            {workflows?.map((w) => <option key={w.id} value={w.id}>{w.title || w.name}</option>)}
          </select>
        </label>
        <label className="filter" title={`Claude equivalent and savings price every model call's tokens at this model's list prices (as of ${catalog.prices_as_of}). An estimate: tokenizers differ.`}>
          <span>Claude reference</span>
          <select value={dash.settings.reference_model} onChange={(e) => setSettings({ reference_model: e.target.value })}>
            {catalog.reference_models.map((m) => (
              <option key={m.key} value={m.key}>{m.key} (${m.prices.input} / ${m.prices.output})</option>
            ))}
          </select>
        </label>
      </div>

      {widgets.length === 0 && (
        <div className="panel empty-dash">
          <p className="muted">No widgets. {editing ? "Add one." : "Customize the page to add some."}</p>
        </div>
      )}
      <div className="widget-grid">
        {widgets.map((w, i) => (
          <WidgetCard key={w.id} widget={w} scope={scope} metrics={metricsBy} catalog={catalog} editing={editing}
            onEdit={() => setEditWidget(w)}
            onRemove={() => save({ ...dash, widgets: widgets.filter((x) => x.id !== w.id) })}
            onMove={(d) => move(i, d)} first={i === 0} last={i === widgets.length - 1} />
        ))}
      </div>

      {editWidget && (
        <WidgetDialog catalog={catalog} widget={editWidget === "new" ? null : editWidget} onClose={() => setEditWidget(null)}
          onSave={(w) => {
            const exists = widgets.some((x) => x.id === w.id);
            save({ ...dash, widgets: exists ? widgets.map((x) => (x.id === w.id ? w : x)) : [...widgets, w] });
            setEditWidget(null);
          }} />
      )}
    </div>
  );
}

// ---------------------------------------------------------------------------- widgets
function title(w: Widget, metrics: Record<string, MetricInfo>, catalog: MetricsCatalog): string {
  if (w.title) return w.title;
  const group = catalog.groups.find((g) => g.key === w.group_by)?.label.toLowerCase();
  if (w.type === "table") return group ? `By ${group}` : "Table";
  const m = metrics[w.metric ?? ""]?.label ?? w.metric ?? "";
  if (w.type === "stat") return m;
  return `${m} per day${group ? ` by ${group}` : ""}`;
}

function query(w: Widget, scope: Scope): MetricsQuery {
  const base = { start: scope.start, end: scope.end, tz: TZ, workflow_id: scope.workflowId, reference_model: scope.reference };
  if (w.type === "stat") return { ...base, metrics: [w.metric!], by_day: true, compare: true };
  if (w.type === "chart") return { ...base, metrics: [w.metric!], by_day: true, group_by: w.group_by ?? null, limit: 6 };
  return { ...base, metrics: w.metrics ?? [], group_by: w.group_by ?? null, limit: 25 };
}

function WidgetCard({ widget: w, scope, metrics, catalog, editing, onEdit, onRemove, onMove, first, last }: {
  widget: Widget; scope: Scope; metrics: Record<string, MetricInfo>; catalog: MetricsCatalog; editing: boolean;
  onEdit: () => void; onRemove: () => void; onMove: (d: number) => void; first: boolean; last: boolean;
}) {
  const q = query(w, scope);
  const key = JSON.stringify(q);
  const { data, error, loading } = useLoad(() => api.post<MetricsResult>("/metrics/query", q), [key]);
  const [asTable, setAsTable] = useState(false);
  const metric = metrics[w.metric ?? ""];
  const info = w.type === "table" ? undefined : metric?.description;

  return (
    <section className={`panel widget widget-${w.type} span-${w.width}`} aria-busy={loading}>
      <header className="widget-head">
        <h2 title={info}>{title(w, metrics, catalog)}</h2>
        <span className="spacer" />
        {w.type === "chart" && !editing && (
          <button className="ghost small" aria-pressed={asTable} onClick={() => setAsTable(!asTable)}>{asTable ? "Chart" : "Table"}</button>
        )}
        {editing && (
          <span className="row tight widget-tools">
            <button className="ghost small" disabled={first} aria-label="Move earlier" onClick={() => onMove(-1)}><span className="flip"><Icon name="chevron" size={13} /></span></button>
            <button className="ghost small" disabled={last} aria-label="Move later" onClick={() => onMove(1)}><Icon name="chevron" size={13} /></button>
            <button className="ghost small" aria-label="Edit widget" onClick={onEdit}><Icon name="pencil" size={13} /></button>
            <button className="ghost small danger" aria-label="Remove widget" onClick={onRemove}><Icon name="trash" size={13} /></button>
          </span>
        )}
      </header>
      <div className={`widget-body${loading && data ? " refreshing" : ""}`}>
        <ErrorText error={error} />
        {!data ? (!error && <div className="widget-placeholder" />) : w.type === "stat" ? (
          <Stat data={data} metric={metric} scope={scope} />
        ) : w.type === "chart" ? (
          <Chart data={data} widget={w} metric={metric} asTable={asTable} />
        ) : (
          <GroupTable data={data} widget={w} metrics={metrics} />
        )}
      </div>
    </section>
  );
}

function daily(data: MetricsResult, metric: string, group: string | null): (number | null)[] {
  const at = new Map(data.rows.filter((r) => r.group === group).map((r) => [r.day, r.values[metric]]));
  return (data.days ?? []).map((d) => (at.has(d) ? at.get(d)! : null));
}

function Stat({ data, metric, scope }: { data: MetricsResult; metric?: MetricInfo; scope: Scope }) {
  if (!metric) return null;
  const v = data.totals[metric.key];
  const prev = data.previous?.[metric.key];
  const values = daily(data, metric.key, null).map((x) => (metric.additive ? x ?? 0 : x));
  let delta: React.ReactNode = null;
  if (v != null && prev != null) {
    const diff = v - prev;
    const pct = prev !== 0 ? diff / Math.abs(prev) : null;
    const tone = diff === 0 || metric.higher_is_better == null ? "flat" : (diff > 0) === metric.higher_is_better ? "good" : "bad";
    const sign = diff > 0 ? "▲" : diff < 0 ? "▼" : "";
    const amount = metric.unit === "ratio" ? `${(Math.abs(diff) * 100).toFixed(1)} pts`
      : pct != null ? `${Math.abs(pct * 100).toFixed(pct !== 0 && Math.abs(pct) < 0.1 ? 1 : 0)}%` : `from ${formatValue(metric.unit, prev)}`;
    delta = <span className={`delta ${tone}`}>{sign} {amount} <span className="faint">vs previous {scope.days} days</span></span>;
  }
  const notes = [];
  if (metric.key === "claude_equiv_usd" || metric.key === "savings_usd") notes.push(`at ${data.reference_model} list prices`);
  if ((metric.key === "cost_usd" || metric.key === "savings_usd") && data.unpriced_calls)
    notes.push(`${data.unpriced_calls.toLocaleString()} unpriced call${data.unpriced_calls === 1 ? "" : "s"}`);
  return (
    <div className="stat">
      <div className="stat-value">{formatValue(metric.unit, v)}</div>
      {delta}
      {notes.length > 0 && <div className="faint small-text">{notes.join(" · ")}</div>}
      <Sparkline values={values} />
    </div>
  );
}

function Chart({ data, widget, metric, asTable }: { data: MetricsResult; widget: Widget; metric?: MetricInfo; asTable: boolean }) {
  const series: Series[] = useMemo(() => {
    if (!metric) return [];
    const fill = (vals: (number | null)[]) => (metric.additive ? vals.map((x) => x ?? 0) : vals);
    if (!data.groups) return [{ key: "all", label: metric.label, color: "var(--series-1)", values: fill(daily(data, metric.key, null)) }];
    const c = colors(widget.group_by, data.groups.map((g) => g.key));
    return data.groups.map((g) => ({ key: g.key, label: g.label, color: c[g.key], values: fill(daily(data, metric.key, g.key)) }));
  }, [data, metric, widget.group_by]);
  if (!metric) return <p className="muted small-text">Unknown metric {widget.metric}.</p>;
  const empty = series.every((s) => s.values.every((v) => !v));
  const form = metric.additive ? widget.form ?? "columns" : "line";
  if (asTable) return <ChartTable days={data.days ?? []} series={series} unit={metric.unit} stacked={metric.additive} />;
  return (
    <div className="chart-wrap">
      <TimeChart days={data.days ?? []} series={series} unit={metric.unit} form={form} stacked={metric.additive} legend={!!data.groups} />
      {empty && <div className="chart-empty muted small-text">Nothing in this period</div>}
    </div>
  );
}

function GroupTable({ data, widget, metrics }: { data: MetricsResult; widget: Widget; metrics: Record<string, MetricInfo> }) {
  const groupLabel = (widget.group_by ?? "").replace(/^./, (c) => c.toUpperCase());
  const cols = (widget.metrics ?? []).map((k) => metrics[k]).filter(Boolean);
  const [sort, setSort] = useState<{ key: string; desc: boolean }>({ key: cols[0]?.key ?? "", desc: true });
  const rows = [...(data.groups ?? [])].sort((a, b) => {
    if (a.key === OTHER) return 1;
    if (b.key === OTHER) return -1;
    const av = sort.key === "_label" ? a.label : a.totals[sort.key] ?? -Infinity;
    const bv = sort.key === "_label" ? b.label : b.totals[sort.key] ?? -Infinity;
    const c = av < bv ? -1 : av > bv ? 1 : 0;
    return sort.desc ? -c : c;
  });
  const head = (key: string, label: string, num: boolean) => (
    <th className={num ? "num" : ""} aria-sort={sort.key === key ? (sort.desc ? "descending" : "ascending") : "none"}>
      <button className="th-sort" onClick={() => setSort({ key, desc: sort.key === key ? !sort.desc : num })}>
        {label}{sort.key === key ? (sort.desc ? " ↓" : " ↑") : ""}
      </button>
    </th>
  );
  if (!rows.length) return <p className="muted small-text">No runs in this period.</p>;
  return (
    <div className="group-table">
      <table>
        <thead><tr>{head("_label", groupLabel, false)}{cols.map((m) => head(m.key, m.label, true))}</tr></thead>
        <tbody>
          {rows.map((g) => (
            <tr key={g.key} className={g.key === OTHER ? "other" : undefined}>
              <td>{g.label}</td>
              {cols.map((m) => <td key={m.key} className="num">{formatValue(m.unit, g.totals[m.key])}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

// ----------------------------------------------------------------------------- editor
function WidgetDialog({ catalog, widget, onClose, onSave }: {
  catalog: MetricsCatalog; widget: Widget | null; onClose: () => void; onSave: (w: Widget) => void;
}) {
  const [w, setW] = useState<Widget>(widget ?? {
    id: `w${Date.now().toString(36)}`, type: "chart", metric: "tokens", group_by: "model", form: "columns", width: 2,
    metrics: ["runs", "tokens", "cost_usd"],
  });
  const metricsBy = Object.fromEntries(catalog.metrics.map((m) => [m.key, m]));
  const chosen = w.type === "table" ? w.metrics ?? [] : w.metric ? [w.metric] : [];
  const groups = catalog.groups.filter((g) => chosen.every((k) => metricsBy[k]?.groups.includes(g.key)));
  const groupOk = !w.group_by || groups.some((g) => g.key === w.group_by);
  const metric = metricsBy[w.metric ?? ""];
  const valid = chosen.length > 0 && groupOk && (w.type !== "table" || !!w.group_by);
  const set = (p: Partial<Widget>) => setW({ ...w, ...p });

  const submit = () => {
    const clean: Widget = { id: w.id, type: w.type, title: w.title?.trim() || null, width: w.width };
    if (w.type === "table") Object.assign(clean, { metrics: w.metrics, group_by: w.group_by });
    else Object.assign(clean, { metric: w.metric });
    if (w.type === "chart") Object.assign(clean, { group_by: w.group_by ?? null, form: metric?.additive ? w.form ?? "columns" : "line" });
    onSave(clean);
  };

  return (
    <Dialog title={widget ? "Edit widget" : "Add a widget"} onClose={onClose}
      footer={<><button onClick={onClose}>Cancel</button><button className="primary" disabled={!valid} onClick={submit}>{widget ? "Save" : "Add"}</button></>}>
      <div className="segmented" role="radiogroup" aria-label="Kind of widget">
        {([["stat", "Number"], ["chart", "Chart per day"], ["table", "Table"]] as const).map(([t, label]) => (
          <button key={t} role="radio" aria-checked={w.type === t} className={w.type === t ? "on" : ""}
            onClick={() => set({ type: t, width: t === "stat" ? 1 : t === "table" ? 4 : 2, group_by: t === "stat" ? null : t === "table" ? w.group_by ?? "workflow" : w.group_by })}>
            {label}
          </button>
        ))}
      </div>
      {w.type !== "table" ? (
        <label className="field"><span className="field-label">Metric</span>
          <select value={w.metric ?? ""} onChange={(e) => set({ metric: e.target.value })}>
            {catalog.metrics.map((m) => <option key={m.key} value={m.key}>{m.label}</option>)}
          </select>
          {metric && <span className="field-help">{metric.description}</span>}
        </label>
      ) : (
        <fieldset className="field metric-picks">
          <span className="field-label">Columns</span>
          <div className="pick-grid">
            {catalog.metrics.map((m) => (
              <label key={m.key} className="row small-text">
                <input type="checkbox" checked={(w.metrics ?? []).includes(m.key)}
                  onChange={(e) => set({ metrics: e.target.checked ? [...(w.metrics ?? []), m.key] : (w.metrics ?? []).filter((k) => k !== m.key) })} />
                {m.label}
              </label>
            ))}
          </div>
        </fieldset>
      )}
      {w.type !== "stat" && (
        <label className="field"><span className="field-label">{w.type === "table" ? "One row per" : "Split by"}</span>
          <select value={w.group_by ?? ""} onChange={(e) => set({ group_by: (e.target.value || null) as GroupKey | null })}>
            {w.type === "chart" && <option value="">Nothing (one series)</option>}
            {groups.map((g) => <option key={g.key} value={g.key}>{g.label}</option>)}
            {!groupOk && <option value={w.group_by!}>{w.group_by} (not available)</option>}
          </select>
          {!groupOk && <span className="field-help error-text">These metrics can't be split by {w.group_by}.</span>}
          {w.type === "chart" && <span className="field-help">The 6 biggest, the rest as Other.</span>}
        </label>
      )}
      {w.type === "chart" && metric?.additive && (
        <label className="field"><span className="field-label">Drawn as</span>
          <select value={w.form ?? "columns"} onChange={(e) => set({ form: e.target.value as "columns" | "line" })}>
            <option value="columns">Columns (stacked)</option>
            <option value="line">Lines</option>
          </select>
        </label>
      )}
      <div className="two-col">
        <label className="field"><span className="field-label">Width</span>
          <select value={w.width} onChange={(e) => set({ width: Number(e.target.value) })}>
            <option value={1}>Quarter</option><option value={2}>Half</option><option value={3}>Three quarters</option><option value={4}>Full</option>
          </select>
        </label>
        <label className="field"><span className="field-label">Title</span>
          <input value={w.title ?? ""} onChange={(e) => set({ title: e.target.value })} placeholder="Automatic" />
        </label>
      </div>
    </Dialog>
  );
}
