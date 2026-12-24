import { useEffect, useMemo, useState } from "react";
import { ExperienceEditor } from "./ExperienceEditor";
import { Link } from "react-router";
import type { Graph, GraphNode, Issue, JSONSchema, Service, VersionSummary } from "../../api";
import { ancestors, descendants } from "../../lib/graph";
import { exampleValue, isRequired, nodeOutputSchema, properties, schemaPaths, secretFields, typeLabel, types, type PathOption } from "../../lib/schema";
import { JsonInput, SchemaForm } from "../SchemaForm";
import { Icon, ModeBadge, timeAgo } from "../ui";
import { MappingField, TemplateField, type OptionGroup } from "./MappingField";

export interface EditorActions {
  updateNode: (id: string, patch: Partial<GraphNode>) => void;
  renameNode: (from: string, to: string) => string | null;
  removeNode: (id: string) => void;
  addEdge: (source: string, target: string) => void;
  setParamsSchema: (s: JSONSchema) => void;
  setExperience: (value: Graph["chat_experience"]) => void;
  setOutputs: (o: Record<string, string>) => void;
  select: (id: string | null) => void;
}

interface Common {
  graph: Graph;
  services: Map<string, Service>;
  issues: Issue[];
  readOnly: boolean;
  actions: EditorActions;
  sampleParams: unknown;
}

const isLoop = (n: GraphNode | undefined) => !!n?.for_each?.trim();

/** The paths a node's outputs offer: a loop's outputs are a list, one entry per item. */
function outputPaths(n: GraphNode, schema: JSONSchema | undefined): PathOption[] {
  const prefix = `nodes.${n.id}.outputs`;
  if (!isLoop(n)) return schemaPaths(schema, prefix);
  return [
    { path: prefix, schema: { type: "array", items: schema ?? {} } },
    ...schemaPaths(schema, `${prefix}[*]`).map((o) => ({ path: o.path, schema: { type: "array", items: o.schema } })),
  ];
}

/** What `item` is in a loop, when its list is a plain path we know the schema of. */
const STREAM = /^nodes\.([a-z_][a-z0-9_]*)\.stream$/;

function itemSchema(graph: Graph, services: Map<string, Service>, node: GraphNode): JSONSchema | null {
  const expr = node.for_each?.trim();
  if (!expr) return null;
  const src = STREAM.exec(expr)?.[1];
  if (src) {
    const s = graph.nodes.find((n) => n.id === src);
    return (s && services.get(s.service_id)?.manifest.stream_schema) ?? {};
  }
  const all = [...schemaPaths(graph.params_schema, "params"),
    ...graph.nodes.flatMap((n) => outputPaths(n, nodeOutputSchema(services.get(n.service_id)?.manifest.output_schema, n.config)))];
  const list = all.find((o) => o.path === expr)?.schema;
  return list?.items ?? {};
}

function sampleContext(graph: Graph, services: Map<string, Service>, params: unknown, forNode?: GraphNode) {
  const nodes: Record<string, unknown> = {};
  for (const n of graph.nodes) {
    const one = exampleValue(nodeOutputSchema(services.get(n.service_id)?.manifest.output_schema, n.config));
    nodes[n.id] = { outputs: isLoop(n) ? [one] : one };
  }
  const ctx: Record<string, unknown> = { params, nodes };
  if (forNode && isLoop(forNode)) {
    ctx.item = exampleValue(itemSchema(graph, services, forNode)) ?? null;
    ctx.index = 0;
  }
  return ctx;
}

/** Suggestion groups: params, then every node that can feed `forNode` without a cycle. */
function optionGroups(graph: Graph, services: Map<string, Service>, forNode: string | null, withItem = false): OptionGroup[] {
  const groups: OptionGroup[] = [{ label: "Parameters", options: schemaPaths(graph.params_schema, "params") }];
  const me = forNode ? graph.nodes.find((n) => n.id === forNode) : undefined;
  if (withItem && me && isLoop(me)) {
    const item = itemSchema(graph, services, me) ?? {};
    groups.unshift({ label: "Loop item", options: [
      { path: "item", schema: item }, { path: "index", schema: { type: "integer" } }, ...schemaPaths(item, "item")] });
  }
  const below = forNode ? descendants(graph.edges, forNode) : new Set<string>();
  const above = forNode ? ancestors(graph.edges, forNode) : null;
  for (const n of graph.nodes) {
    if (n.id === forNode || below.has(n.id)) continue;
    const svc = services.get(n.service_id);
    const label = `${n.label || n.id}${above && !above.has(n.id) ? " · adds an edge" : ""}`;
    groups.push({ label, nodeId: n.id, options: outputPaths(n, nodeOutputSchema(svc?.manifest.output_schema, n.config)) });
  }
  return groups.filter((g) => g.options.length);
}

/** "For each" over what a stream node emits: offered for stream nodes that can feed this one. */
function streamGroups(graph: Graph, services: Map<string, Service>, forNode: string): OptionGroup[] {
  const below = descendants(graph.edges, forNode);
  return graph.nodes
    .filter((n) => n.id !== forNode && !below.has(n.id) && !n.for_each?.trim() && services.get(n.service_id)?.mode === "stream")
    .map((n) => ({
      label: `${n.label || n.id} · stream, while it runs`, nodeId: n.id,
      options: [{ path: `nodes.${n.id}.stream`, schema: { type: "array", items: services.get(n.service_id)?.manifest.stream_schema ?? {} } }],
    }));
}

const fixFor = (actions: EditorActions, nodeId: string | null) => (i: Issue) => {
  const m = /node '([a-z0-9_]+)' is not upstream/.exec(i.message) ?? /connect '([a-z0-9_]+)' to this node/.exec(i.message);
  return m && nodeId ? () => actions.addEdge(m[1], nodeId) : null;
};

// ------------------------------------------------------------------------ node panel
export function NodePanel({ node, ...c }: Common & { node: GraphNode }) {
  const svc = c.services.get(node.service_id);
  const [idDraft, setIdDraft] = useState(node.id);
  const [idError, setIdError] = useState<string | null>(null);
  useEffect(() => { setIdDraft(node.id); setIdError(null); }, [node.id]);

  const groups = useMemo(() => optionGroups(c.graph, c.services, node.id, true), [c.graph, c.services, node.id]);
  const plainGroups = useMemo(() => optionGroups(c.graph, c.services, node.id), [c.graph, c.services, node.id]);
  const above = useMemo(() => ancestors(c.graph.edges, node.id), [c.graph.edges, node.id]);
  const mine = c.issues.filter((i) => i.node_id === node.id);
  const general = mine.filter((i) => !i.field || i.field === "edges");
  const secrets = secretFields(svc?.manifest.config_schema);
  const relaxedConfig = svc?.manifest.config_schema ? { ...svc.manifest.config_schema, required: [] } : null;
  const configIssues = mine.filter((i) => i.field?.startsWith("config"));

  const commitId = () => {
    if (idDraft === node.id) return;
    setIdError(c.actions.renameNode(node.id, idDraft));
  };

  return (
    <>
      <section>
        <div className="row">
          <h3>Node</h3>
          <span className="spacer" />
          {!c.readOnly && (
            <button className="ghost small danger" onClick={() => c.actions.removeNode(node.id)}><Icon name="trash" size={13} /> Remove</button>
          )}
        </div>
        <label className="field">
          <span className="field-label">Id <span className="faint">used in mappings as <code>nodes.{node.id}</code></span></span>
          <input className="code-input" value={idDraft} disabled={c.readOnly} onChange={(e) => setIdDraft(e.target.value)}
            onBlur={commitId} onKeyDown={(e) => e.key === "Enter" && commitId()} />
          {idError && <span className="error-text small-text">{idError}</span>}
        </label>
        <label className="field">
          <span className="field-label">Label</span>
          <input value={node.label} disabled={c.readOnly} placeholder={node.id} onChange={(e) => c.actions.updateNode(node.id, { label: e.target.value })} />
        </label>
        <div className="row small-text">
          {svc ? (
            <>
              <ModeBadge mode={svc.mode} />
              <Link to={`/services/${svc.id}`}><code>{svc.name}@{svc.version}</code></Link>
            </>
          ) : (
            <span className="error-text">Service {node.service ?? node.service_id} is not registered.</span>
          )}
        </div>
        {general.map((i, k) => (
          <div key={k} className={`issue ${i.level}`}><Icon name="alert" size={14} /><span>{i.message}</span></div>
        ))}
      </section>

      {svc && (
        <section>
          <h3>Inputs</h3>
          {properties(svc.manifest.input_schema).length === 0 && <p className="muted small-text">This service takes no inputs.</p>}
          {properties(svc.manifest.input_schema).map(([name, prop]) => {
            const templates = node.templates ?? {};
            const isTemplate = name in templates;
            const common = {
              label: name,
              required: isRequired(svc.manifest.input_schema, name),
              target: prop,
              description: prop.description,
              readOnly: c.readOnly,
              groups,
              issues: mine.filter((i) => i.field === `inputs.${name}`),
              onPick: (g: OptionGroup) => g.nodeId && !above.has(g.nodeId) && c.actions.addEdge(g.nodeId, node.id),
              onFix: fixFor(c.actions, node.id),
              sampleContext: () => sampleContext(c.graph, c.services, c.sampleParams, node),
              // Templates give text: offered for text inputs (or untyped ones), and kept visible if set.
              extra: !c.readOnly && (isTemplate || !types(prop) || types(prop)!.includes("string")) && (
                <ModeSwitch template={isTemplate} onChange={(toTemplate) => {
                  const inputs = { ...node.inputs };
                  const tpls = { ...templates };
                  if (toTemplate) {
                    const expr = inputs[name]?.trim();
                    tpls[name] = expr ? `{{ ${expr} }}` : "";
                    delete inputs[name];
                  } else {
                    const only = /^\{\{\s*([^{}]+?)\s*\}\}$/.exec(tpls[name] ?? "");
                    if (only) inputs[name] = only[1];
                    delete tpls[name];
                  }
                  c.actions.updateNode(node.id, { inputs, templates: tpls });
                }} />
              ),
            };
            return isTemplate ? (
              <TemplateField key={name} {...common} value={templates[name] ?? ""}
                onChange={(v) => c.actions.updateNode(node.id, { templates: { ...templates, [name]: v } })} />
            ) : (
              <MappingField key={name} {...common} value={node.inputs[name] ?? ""}
                onChange={(v) => {
                  const inputs = { ...node.inputs, [name]: v };
                  if (!v) delete inputs[name];
                  c.actions.updateNode(node.id, { inputs });
                }} />
            );
          })}
        </section>
      )}

      <section>
        <h3>Control</h3>
        <MappingField
          label="Run only when"
          description="Skip this node when the expression is false, null or empty, e.g. params.enabled or nodes.check.outputs.ok. Leave empty to always run."
          value={node.when ?? ""}
          readOnly={c.readOnly}
          groups={plainGroups}
          issues={mine.filter((i) => i.field === "when")}
          onChange={(v) => c.actions.updateNode(node.id, { when: v })}
          onPick={(g) => g.nodeId && !above.has(g.nodeId) && c.actions.addEdge(g.nodeId, node.id)}
          onFix={fixFor(c.actions, node.id)}
          sampleContext={() => sampleContext(c.graph, c.services, c.sampleParams)}
        />
        <MappingField
          label="For each"
          target={{ type: "array" }}
          description="Run once per element of this list; inputs can use item and index. The outputs become a list, one entry per item. With nodes.<stream node>.stream, items start as that node emits them, while it runs."
          value={node.for_each ?? ""}
          readOnly={c.readOnly}
          groups={[
            ...streamGroups(c.graph, c.services, node.id),
            ...plainGroups.map((g) => ({ ...g, options: g.options.filter((o) => types(o.schema)?.includes("array")) })),
          ].filter((g) => g.options.length)}
          issues={mine.filter((i) => i.field === "for_each")}
          onChange={(v) => c.actions.updateNode(node.id, { for_each: v })}
          onPick={(g) => g.nodeId && !above.has(g.nodeId) && c.actions.addEdge(g.nodeId, node.id)}
          onFix={fixFor(c.actions, node.id)}
          sampleContext={() => sampleContext(c.graph, c.services, c.sampleParams)}
        />
        {isLoop(node) && (
          <label className="field">
            <span className="field-label">Items at the same time</span>
            <input type="number" min={1} max={100} value={node.max_parallel ?? 4} disabled={c.readOnly}
              onChange={(e) => c.actions.updateNode(node.id, { max_parallel: Math.max(1, Math.min(100, Number(e.target.value) || 1)) })} />
          </label>
        )}
        {above.size > 0 && (
          <label className="field">
            <span className="field-label">When an upstream node was skipped</span>
            <select value={node.trigger ?? "all_succeeded"} disabled={c.readOnly}
              onChange={(e) => c.actions.updateNode(node.id, { trigger: e.target.value as GraphNode["trigger"] })}>
              <option value="all_succeeded">Skip this node too</option>
              <option value="none_failed">Run anyway (its outputs are null)</option>
            </select>
            <span className="field-help">“Run anyway” joins branches after a condition, e.g. <code>nodes.a.outputs.x || nodes.b.outputs.x</code>. A failed upstream node always skips this one.</span>
          </label>
        )}
      </section>

      <section>
        <h3>Execution</h3>
        <div className="two-col" style={{ gap: 10 }}>
          <label className="field">
            <span className="field-label">Retries</span>
            <input type="number" min={0} max={20} value={node.retries ?? 2} disabled={c.readOnly}
              onChange={(e) => c.actions.updateNode(node.id, { retries: Math.max(0, Math.min(20, Number(e.target.value) || 0)) })} />
          </label>
          <label className="field">
            <span className="field-label">Timeout (s)</span>
            <input type="number" min={1} placeholder="24 h" value={node.timeout_s ?? ""} disabled={c.readOnly}
              onChange={(e) => c.actions.updateNode(node.id, { timeout_s: e.target.value ? Number(e.target.value) : null })} />
          </label>
        </div>
        <p className="field-help">Retries apply to failures the service marks as retryable (timeouts, unreachable, overload). The timeout bounds one attempt.</p>
        <label className="row small-text">
          <input type="checkbox" checked={!!node.cache} disabled={c.readOnly}
            onChange={(e) => c.actions.updateNode(node.id, { cache: e.target.checked })} />
          Reuse earlier results
        </label>
        {node.cache && (
          <label className="field">
            <span className="field-label">Keep results for (s)</span>
            <input type="number" min={1} placeholder="forever" value={node.cache_ttl_s ?? ""} disabled={c.readOnly}
              onChange={(e) => c.actions.updateNode(node.id, { cache_ttl_s: e.target.value ? Number(e.target.value) : null })} />
          </label>
        )}
        <p className="field-help">With the same service version, inputs (files by content) and config, the outputs of an earlier call are reused instead of calling the service: for slow or paid calls (LLM, embeddings). Only for services whose answer depends on nothing else.</p>
      </section>

      {svc?.manifest.config_schema && (
        <section>
          <h3>Config</h3>
          <p className="field-help">Defaults for this node. Required values and secrets can also come from the workflow instance (step 3).</p>
          <SchemaForm schema={relaxedConfig} value={node.config} disabled={c.readOnly}
            hidden={secrets} hiddenNote="Secret: set it on an instance (Instances), never stored in the workflow."
            onChange={(v) => c.actions.updateNode(node.id, { config: v ?? {} })} />
          {configIssues.map((i, k) => (
            <div key={k} className={`issue ${i.level}`}><Icon name="alert" size={14} /><span>{i.message}</span></div>
          ))}
        </section>
      )}
    </>
  );
}

// -------------------------------------------------------------------- workflow panel
export function WorkflowPanel(c: Common & {
  title: string;
  description: string;
  onMeta: (patch: { title?: string; description?: string }) => void;
  canEditMeta: boolean;
  setSampleParams: (v: unknown) => void;
}) {
  const groups = useMemo(() => optionGroups(c.graph, c.services, null), [c.graph, c.services]);
  const [title, setTitle] = useState(c.title);
  const [description, setDescription] = useState(c.description);
  useEffect(() => { setTitle(c.title); setDescription(c.description); }, [c.title, c.description]);
  const outputs = Object.entries(c.graph.outputs);
  const [newOut, setNewOut] = useState("");

  return (
    <>
      <section>
        <h3>Workflow</h3>
        <label className="field">
          <span className="field-label">Title</span>
          <input value={title} disabled={!c.canEditMeta} onChange={(e) => setTitle(e.target.value)} onBlur={() => title !== c.title && c.onMeta({ title })} />
        </label>
        <label className="field">
          <span className="field-label">Description</span>
          <textarea rows={2} value={description} disabled={!c.canEditMeta} onChange={(e) => setDescription(e.target.value)}
            onBlur={() => description !== c.description && c.onMeta({ description })} />
        </label>
        {!c.readOnly && <p className="field-help">Drag services from the left onto the canvas, connect them, then click a node to map its inputs.</p>}
      </section>

      <IssuesSection issues={c.issues} select={c.actions.select} />

      {(c.graph.chat_experience || (properties(c.graph.params_schema).some(([key]) => key === "message") && "reply" in c.graph.outputs)) &&
        <ExperienceEditor value={c.graph.chat_experience} change={c.actions.setExperience} readOnly={c.readOnly} />}

      <section>
        <h3>Run parameters</h3>
        <p className="field-help">What a run of this workflow takes as input. Reference them as <code>params.&lt;name&gt;</code>.</p>
        <ParamsEditor schema={c.graph.params_schema} onChange={c.actions.setParamsSchema} readOnly={c.readOnly} />
      </section>

      <section>
        <h3>Workflow outputs</h3>
        <p className="field-help">Optional: what a run returns, picked from node outputs.</p>
        {outputs.map(([name, expr]) => (
          <MappingField key={name} label={name} value={expr} readOnly={c.readOnly} groups={groups}
            issues={c.issues.filter((i) => i.field === `outputs.${name}`)}
            onChange={(v) => c.actions.setOutputs({ ...c.graph.outputs, [name]: v })}
            sampleContext={() => sampleContext(c.graph, c.services, c.sampleParams)}
            extra={!c.readOnly && (
              <button className="ghost icon" aria-label={`Remove output ${name}`} onClick={() => {
                const o = { ...c.graph.outputs };
                delete o[name];
                c.actions.setOutputs(o);
              }}><Icon name="x" size={14} /></button>
            )} />
        ))}
        {!c.readOnly && (
          <form className="row" onSubmit={(e) => {
            e.preventDefault();
            const n = newOut.trim();
            if (!n || n in c.graph.outputs) return;
            c.actions.setOutputs({ ...c.graph.outputs, [n]: "" });
            setNewOut("");
          }}>
            <input className="code-input" placeholder="output name" value={newOut} onChange={(e) => setNewOut(e.target.value)} />
            <button className="small" disabled={!newOut.trim()}><Icon name="plus" size={13} /> Add</button>
          </form>
        )}
      </section>

      <section>
        <h3>Sample parameters</h3>
        <p className="field-help">Used by “Preview with sample data”. Node outputs are sampled from their schemas.</p>
        <JsonInput value={c.sampleParams} onChange={c.setSampleParams} rows={4} />
      </section>
    </>
  );
}

function IssuesSection({ issues, select }: { issues: Issue[]; select: (id: string | null) => void }) {
  if (!issues.length) {
    return (
      <section>
        <div className="row small-text" style={{ color: "var(--ok)" }}><Icon name="check" /> No issues: ready to publish.</div>
      </section>
    );
  }
  return (
    <section>
      <h3>Issues ({issues.length})</h3>
      {issues.map((i, k) => (
        <div key={k} className={`issue ${i.level} ${i.node_id ? "clickable" : ""}`} onClick={() => i.node_id && select(i.node_id)}>
          <Icon name="alert" size={14} />
          <span>{i.node_id && <strong>{i.node_id}</strong>}{i.node_id && i.field ? ` · ${i.field}` : !i.node_id && i.field ? <strong>{i.field}</strong> : ""}{(i.node_id || i.field) && ": "}{i.message}</span>
        </div>
      ))}
    </section>
  );
}

// ------------------------------------------------------------------ params editor
const PARAM_TYPES = ["string", "integer", "number", "boolean", "array", "object", "file"];

/** The type picker's value for a parameter: "file" for artifacts, else its JSON type. */
const paramType = (p: JSONSchema) => (p.format === "artifact" ? "file" : typeof p.type === "string" ? p.type : "");

function ParamsEditor({ schema, onChange, readOnly }: { schema: JSONSchema; onChange: (s: JSONSchema) => void; readOnly: boolean }) {
  const [asJson, setAsJson] = useState(false);
  const [newName, setNewName] = useState("");
  const props = properties(schema);
  const required: string[] = Array.isArray(schema.required) ? schema.required : [];

  const setProp = (name: string, patch: JSONSchema | null, rename?: string) => {
    const next: Record<string, JSONSchema> = {};
    for (const [k, p] of props) {
      if (k !== name) next[k] = p;
      else if (patch) {
        const merged: JSONSchema = { ...p, ...patch };
        if (patch.format === undefined && "type" in patch && p.format === "artifact") delete merged.format;
        next[rename ?? k] = merged;
      }
    }
    let req = required.filter((r) => r !== name || (patch && !rename));
    if (rename && required.includes(name)) req = [...req, rename];
    const out: JSONSchema = { ...schema, type: "object", properties: next };
    if (req.length) out.required = req;
    else delete out.required;
    onChange(out);
  };

  if (asJson) {
    return (
      <div className="stack tight">
        <JsonInput value={schema} onChange={(v) => v && onChange(v)} rows={8} disabled={readOnly} />
        <div><button className="ghost small" onClick={() => setAsJson(false)}>Back to the field list</button></div>
      </div>
    );
  }
  return (
    <div className="stack tight">
      {props.map(([name, p]) => (
        <div key={name} className="stack tight" style={{ gap: 4 }}>
          <div className="param-row">
            <code title={p.description}>{name}</code>
            <select value={paramType(p)} disabled={readOnly} aria-label={`Type of ${name}`}
              onChange={(e) => setProp(name, e.target.value === "file" ? { type: "object", format: "artifact" } : { type: e.target.value })}>
              {!paramType(p) && <option value="">{typeLabel(p)}</option>}
              {PARAM_TYPES.map((t) => <option key={t} value={t}>{t}</option>)}
            </select>
            <label className="row small-text" title="required">
              <input type="checkbox" checked={required.includes(name)} disabled={readOnly} onChange={(e) => {
                const req = e.target.checked ? [...required, name] : required.filter((r) => r !== name);
                const out: JSONSchema = { ...schema, required: req };
                if (!req.length) delete out.required;
                onChange(out);
              }} /> req.
            </label>
            {!readOnly ? <button className="ghost icon" aria-label={`Remove ${name}`} onClick={() => setProp(name, null)}><Icon name="x" size={14} /></button> : <span />}
          </div>
          <input placeholder="description" value={p.description ?? ""} disabled={readOnly} style={{ minHeight: 28, fontSize: 12 }}
            onChange={(e) => setProp(name, { description: e.target.value || undefined })} />
        </div>
      ))}
      {!readOnly && (
        <form className="row" onSubmit={(e) => {
          e.preventDefault();
          const n = newName.trim();
          if (!n || props.some(([k]) => k === n)) return;
          onChange({ ...schema, type: "object", properties: { ...(schema.properties ?? {}), [n]: { type: "string" } } });
          setNewName("");
        }}>
          <input className="code-input" placeholder="parameter name" value={newName} onChange={(e) => setNewName(e.target.value)} />
          <button className="small" disabled={!newName.trim()}><Icon name="plus" size={13} /> Add</button>
        </form>
      )}
      <div><button className="ghost small" onClick={() => setAsJson(true)}>Edit as JSON Schema</button></div>
    </div>
  );
}

// ---------------------------------------------------------------------- versions
export function VersionsPanel(p: {
  versions: VersionSummary[] | undefined;
  latest: number | null;
  viewing: number | null;
  canRestore: boolean;
  onView: (v: number | null) => void;
  onRestore: (v: number) => void;
}) {
  return (
    <section>
      <h3>Versions</h3>
      <p className="field-help">Published versions are immutable; runs (step 3) use one of them. Restoring copies a version into the draft.</p>
      <div className="versions">
        <div className={`version ${p.viewing === null ? "current" : ""}`}>
          <span className="badge accent">draft</span>
          <span className="small-text muted">editable</span>
          {p.viewing !== null && <button className="small" onClick={() => p.onView(null)}>Back to draft</button>}
        </div>
        {p.versions?.map((v) => (
          <div key={v.version} className={`version ${p.viewing === v.version ? "current" : ""}`}>
            <span className={`badge ${v.version === p.latest ? "ok" : ""}`}>v{v.version}</span>
            <div style={{ minWidth: 0 }}>
              <div className="small-text" style={{ overflow: "hidden", textOverflow: "ellipsis" }}>{v.comment || <span className="faint">no comment</span>}</div>
              <div className="faint small-text">{v.created_by_email ?? "—"} · {timeAgo(v.created_at)}</div>
            </div>
            <div className="row">
              {p.viewing !== v.version && <button className="small" onClick={() => p.onView(v.version)}>View</button>}
              {p.canRestore && <button className="small" onClick={() => p.onRestore(v.version)}>Restore</button>}
            </div>
          </div>
        ))}
        {p.versions?.length === 0 && <p className="muted small-text">Nothing published yet.</p>}
      </div>
    </section>
  );
}


/** Expression (a JMESPath value) or template (text with {{ … }} placeholders). */
function ModeSwitch({ template, onChange }: { template: boolean; onChange: (template: boolean) => void }) {
  return (
    <span className="mode-switch" role="group" aria-label="Mapping kind">
      <button className={template ? "" : "on"} onClick={() => template && onChange(false)} title="A value picked with a JMESPath expression">Value</button>
      <button className={template ? "on" : ""} onClick={() => !template && onChange(true)} title="Text with {{ … }} placeholders (Jinja)">Text</button>
    </span>
  );
}
