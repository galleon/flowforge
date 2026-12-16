import { useEffect, useMemo, useState } from "react";
import { Link, useBlocker, useNavigate, useParams } from "react-router";
import { api, type Graph, type Instance, type JSONSchema, type RunSummary, type Service, type Version, type VersionSummary, type Workflow } from "../api";
import type { ReactNode } from "react";
import { atLeast, useAuth } from "../auth";
import { RunDialog } from "../components/RunDialog";
import { Schedules } from "../components/Schedules";
import { ChatAssistant } from "../components/ChatAssistant";
import { McpTool } from "../components/McpTool";
import { Webhook } from "../components/Webhook";
import { JsonInput, SchemaForm } from "../components/SchemaForm";
import { Dialog, duration, Empty, ErrorText, Icon, StatusBadge, timeAgo, UsageText, useLoad, useToast } from "../components/ui";
import { properties, secretFields } from "../lib/schema";

type Settings = Pick<Instance, "name" | "description" | "version" | "params" | "config">;
type SecretEdits = Record<string, Record<string, string | null>>; // value: set, null: remove

const pick = (i: Instance): Settings => ({ name: i.name, description: i.description, version: i.version, params: i.params, config: i.config });

/** The config form of one node: the service's non-secret fields, showing the workflow's values as defaults. */
function overrideSchema(schema: JSONSchema | null | undefined, base: Record<string, unknown>): JSONSchema | null {
  if (!schema) return null;
  const secrets = secretFields(schema);
  const props = Object.fromEntries(properties(schema).filter(([k]) => !secrets.has(k))
    .map(([k, p]) => [k, k in base ? { ...p, default: base[k] } : p]));
  return Object.keys(props).length ? { type: "object", properties: props } : null;
}

export function InstanceView() {
  const { id } = useParams();
  const { user } = useAuth();
  const toast = useToast();
  const navigate = useNavigate();
  const [inst, setInst] = useState<Instance | null>(null);
  const [draft, setDraft] = useState<Settings | null>(null);
  const [secretEdits, setSecretEdits] = useState<SecretEdits>({});
  const [error, setError] = useState<unknown>();
  const [saveError, setSaveError] = useState<unknown>();
  const [saving, setSaving] = useState(false);
  const [workflow, setWorkflow] = useState<Workflow | null>(null);
  const [versions, setVersions] = useState<VersionSummary[]>([]);
  const [graph, setGraph] = useState<Graph | null>(null);
  const [services, setServices] = useState<Map<string, Service>>(new Map());
  const [running, setRunning] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [rawParams, setRawParams] = useState(false);
  const runs = useLoad(() => api.get<RunSummary[]>(`/runs?instance_id=${id}&limit=10`), [id]);

  const load = (i: Instance) => {
    setInst(i);
    setDraft(pick(i));
    setSecretEdits({});
  };
  useEffect(() => {
    api.get<Instance>(`/instances/${id}`).then((i) => {
      load(i);
      api.get<Workflow>(`/workflows/${i.workflow_id}`).then(setWorkflow).catch(setError);
      api.get<VersionSummary[]>(`/workflows/${i.workflow_id}/versions`).then(setVersions).catch(() => {});
    }).catch(setError);
  }, [id]);

  // The graph of the version the draft would run.
  const target = draft?.version ?? workflow?.latest_version ?? null;
  useEffect(() => {
    if (!inst || !target) return;
    api.get<Version>(`/workflows/${inst.workflow_id}/versions/${target}`).then((v) => setGraph(v.graph)).catch(setError);
  }, [inst?.workflow_id, target]);
  const serviceIds = useMemo(() => [...new Set(graph?.nodes.map((n) => n.service_id) ?? [])].sort().join(","), [graph]);
  useEffect(() => {
    if (!serviceIds) return;
    Promise.all(serviceIds.split(",").map((sid) => api.get<Service>(`/services/${sid}`).catch(() => null)))
      .then((list) => setServices(new Map(list.filter((s): s is Service => !!s).map((s) => [s.id, s]))));
  }, [serviceIds]);

  const dirty = !!inst && !!draft && (JSON.stringify(pick(inst)) !== JSON.stringify(draft) || Object.keys(secretEdits).length > 0);
  const blocker = useBlocker(({ currentLocation, nextLocation }) => dirty && !saving && currentLocation.pathname !== nextLocation.pathname);

  if (error) return <div className="page"><ErrorText error={error} /></div>;
  if (!inst || !draft) return null;
  const editable = inst.can_edit;
  const set = (patch: Partial<Settings>) => setDraft({ ...draft, ...patch });

  const save = async () => {
    setSaving(true);
    setSaveError(undefined);
    try {
      const body: Record<string, unknown> = { ...draft, follow_latest: draft.version === null };
      if (Object.keys(secretEdits).length) body.secrets = secretEdits;
      load(await api.put<Instance>(`/instances/${inst.id}`, body));
      toast("Instance saved");
    } catch (e) {
      setSaveError(e);
    } finally {
      setSaving(false);
    }
  };
  const remove = async () => {
    try {
      await api.del(`/instances/${inst.id}`);
      navigate("/instances");
    } catch (e) {
      toast((e as Error).message, "error");
      setDeleting(false);
    }
  };

  const setSecret = (node: string, field: string, value: string | null | undefined) => {
    const next = { ...secretEdits, [node]: { ...(secretEdits[node] ?? {}) } };
    if (value === undefined) delete next[node][field];
    else next[node][field] = value;
    if (!Object.keys(next[node]).length) delete next[node];
    setSecretEdits(next);
  };

  const nodesWithSettings = (graph?.nodes ?? []).map((n) => {
    const schema = services.get(n.service_id)?.manifest.config_schema;
    return { node: n, svc: services.get(n.service_id), form: overrideSchema(schema, n.config), secrets: [...secretFields(schema)].sort(),
      required: new Set<string>(schema?.required ?? []) };
  }).filter((x) => x.form || x.secrets.length);
  const errors = inst.issues.filter((i) => i.level === "error");
  const hasParams = properties(graph?.params_schema).length > 0;

  return (
    <div className="page narrow">
      <div className="page-head">
        <div>
          <span className="crumb"><Link to="/instances">Instances</Link> / <Link to={`/workflows/${inst.workflow_id}`}>{inst.workflow_name}</Link></span>
          <h1>{inst.name}</h1>
          <p>{inst.owner_email ?? "—"} · updated {timeAgo(inst.updated_at)}</p>
        </div>
        <div className="row">
          {editable && <button className="danger ghost" onClick={() => setDeleting(true)}><Icon name="trash" /> Delete</button>}
          {editable && <button onClick={save} disabled={!dirty || saving}>{saving ? "Saving…" : "Save"}</button>}
          {atLeast(user, "editor") && (
            <button className="primary" onClick={() => setRunning(true)} disabled={dirty || !inst.resolved_version || errors.length > 0}
              title={dirty ? "Save your changes first" : errors.length ? "Fix the problems below first" : "Run with these settings"}>
              <Icon name="play" /> Run
            </button>
          )}
        </div>
      </div>
      {!editable && <p className="notice">Only the owner of this instance or an admin can change it.</p>}
      <ErrorText error={saveError} />

      {(inst.issues.length > 0 || dirty) && (
        <section className="panel pad stack tight">
          {dirty && <p className="small-text muted">Unsaved changes: problems are checked again when you save.</p>}
          {inst.issues.map((i, k) => (
            <div key={k} className={`issue ${i.level}`}><Icon name="alert" size={14} /><span>{i.node_id ? <strong>{i.node_id}: </strong> : null}{i.message}</span></div>
          ))}
        </section>
      )}

      <section className="panel pad stack">
        <h2>General</h2>
        <div className="two-col">
          <label className="field">
            <span className="field-label">Name</span>
            <input value={draft.name} disabled={!editable} onChange={(e) => set({ name: e.target.value })} />
          </label>
          <label className="field">
            <span className="field-label">Version</span>
            <select value={draft.version ?? ""} disabled={!editable}
              onChange={(e) => set({ version: e.target.value ? Number(e.target.value) : null })}>
              <option value="">Latest{workflow?.latest_version ? ` (currently v${workflow.latest_version})` : ""}</option>
              {versions.map((v) => <option key={v.version} value={v.version}>v{v.version}{v.comment ? ` · ${v.comment}` : ""}</option>)}
            </select>
          </label>
        </div>
        <label className="field">
          <span className="field-label">Description</span>
          <input value={draft.description} disabled={!editable} placeholder="What this instance is for"
            onChange={(e) => set({ description: e.target.value })} />
        </label>
      </section>

      <section className="panel pad stack">
        <div className="row">
          <h2>Parameters</h2>
          <span className="spacer" />
          {hasParams && <label className="row small-text muted"><input type="checkbox" checked={rawParams} onChange={(e) => setRawParams(e.target.checked)} /> JSON</label>}
        </div>
        {!graph ? <span className="muted small-text">Loading…</span>
          : !hasParams ? <span className="muted small-text">This version takes no parameters.</span>
          : rawParams ? <JsonInput value={draft.params} disabled={!editable} onChange={(v) => set({ params: v ?? {} })} rows={6} />
          : <SchemaForm schema={graph.params_schema} value={draft.params} disabled={!editable} onChange={(v) => set({ params: v })} />}
        {hasParams && <p className="field-help">Saved values; they can still be changed when starting a run.</p>}
      </section>

      <Schedules instanceId={inst.id} canAdd={atLeast(user, "editor")}
        blocked={errors.length ? errors.map((i) => i.message).join("; ") : null} />

      <Webhook inst={inst} editable={editable} params={graph?.params_schema}
        onChange={(i) => { setInst(i); }} />

      <McpTool inst={inst} editable={editable} onChange={setInst} />
      <ChatAssistant inst={inst} editable={editable} onChange={setInst} />

      <section className="panel pad stack">
        <div className="stack tight">
          <h2>Node settings</h2>
          <p className="field-help">This instance runs every node with the workflow's settings. Open a node to change some
            of them for this instance only: empty fields keep the workflow's value, shown in grey.</p>
        </div>
        {graph && nodesWithSettings.length === 0 && <span className="muted small-text">No node of this version has config or secrets.</span>}
        <div className="node-cards">
          {nodesWithSettings.map(({ node, svc, form, secrets, required }) => {
            const overrides = draft.config[node.id] ?? {};
            const count = Object.keys(overrides).length;
            const stored = inst.secrets[node.id] ?? [];
            const missing = secrets.filter((f) => required.has(f) && !stored.includes(f) && !secretEdits[node.id]?.[f]);
            return (
              <NodeCard key={node.id} id={node.id} service={svc ? `${svc.name}@${svc.version}` : ""}
                initiallyOpen={count > 0 || missing.length > 0}
                status={<>
                  {count > 0 ? <span className="badge accent">{count} override{count === 1 ? "" : "s"}</span>
                    : <span className="small-text faint">workflow settings</span>}
                  {missing.length > 0 && <span className="badge err">secret needed</span>}
                  {stored.length > 0 && <span className="badge ok"><Icon name="key" size={11} /> {stored.length}</span>}
                </>}>
                {form && (
                  <SchemaForm schema={form} value={overrides} disabled={!editable}
                    onChange={(v) => {
                      const config = { ...draft.config };
                      if (v && Object.keys(v).length) config[node.id] = v; else delete config[node.id];
                      set({ config });
                    }} />
                )}
                {secrets.map((field) => (
                  <SecretField key={`${field}@${inst.updated_at}`} field={field} required={required.has(field)} disabled={!editable}
                    isSet={stored.includes(field)} edit={secretEdits[node.id]?.[field]}
                    onChange={(v) => setSecret(node.id, field, v)} />
                ))}
              </NodeCard>
            );
          })}
        </div>
      </section>

      <section className="stack tight">
        <div className="row">
          <h2>Recent runs</h2>
          <span className="spacer" />
          <Link to={`/runs?workflow=${inst.workflow_id}`} className="small-text">All runs of this workflow</Link>
        </div>
        {runs.data?.length === 0 ? <Empty title="Not run yet" /> : (
          <div className="panel" style={{ overflowX: "auto" }}>
            <table>
              <thead><tr><th>Status</th><th>Trigger</th><th>Version</th><th>Started</th><th>Duration</th><th>Model usage</th><th>By</th></tr></thead>
              <tbody>
                {runs.data?.map((r) => (
                  <tr key={r.id} className="clickable" onClick={() => navigate(`/runs/${r.id}`)}>
                    <td><StatusBadge status={r.status} /></td>
                    <td><Trigger run={r} /></td>
                    <td><span className="badge">v{r.version}</span></td>
                    <td className="muted">{timeAgo(r.created_at)}</td>
                    <td className="muted">{duration(r.started_at, r.finished_at)}</td>
                    <td className="muted"><UsageText usage={r.usage} /></td>
                    <td className="muted">{r.created_by_email ?? "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {running && inst.resolved_version && (
        <RunDialog workflowId={inst.workflow_id} latest={workflow?.latest_version ?? inst.resolved_version} instance={inst} onClose={() => setRunning(false)} />
      )}
      {deleting && (
        <Dialog title={`Delete instance ${inst.name}?`} onClose={() => setDeleting(false)}
          footer={<><button onClick={() => setDeleting(false)}>Cancel</button><button className="danger" onClick={remove}>Delete</button></>}>
          <p>Its settings and secrets are deleted. Past runs stay in the run history.</p>
        </Dialog>
      )}
      {blocker.state === "blocked" && (
        <Dialog title="Leave without saving?" onClose={() => blocker.reset()}
          footer={<><button onClick={() => blocker.reset()}>Stay</button><button className="danger" onClick={() => blocker.proceed()}>Leave</button></>}>
          <p>Your changes to this instance are not saved.</p>
        </Dialog>
      )}
    </div>
  );
}

/** What started a run. */
function Trigger({ run }: { run: RunSummary }) {
  const t = run.trigger ?? (run.schedule_id ? "schedule" : "manual");
  const icon = t === "schedule" ? "clock" : t === "webhook" || t === "mcp" ? "link" : "play";
  return <span className="trigger"><Icon name={icon} size={12} /> {t}</span>;
}

/** One node's settings, folded to a one-line summary until opened. */
function NodeCard({ id, service, status, initiallyOpen, children }: {
  id: string; service: string; status: ReactNode; initiallyOpen: boolean; children: ReactNode;
}) {
  const [open, setOpen] = useState(initiallyOpen);
  return (
    <div className={`node-card${open ? " open" : ""}`}>
      <button type="button" className="node-card-head" aria-expanded={open} onClick={() => setOpen(!open)}>
        <span className="chev"><Icon name="chevron" size={14} /></span>
        <code>{id}</code>
        <span className="faint small-text">{service}</span>
        <span className="spacer" />
        {status}
      </button>
      {open && <div className="node-card-body">{children}</div>}
    </div>
  );
}

/** A write-only field: shows whether a value is stored, lets you replace or remove it. */
function SecretField({ field, required, isSet, edit, disabled, onChange }: {
  field: string; required: boolean; isSet: boolean; edit: string | null | undefined; disabled: boolean;
  onChange: (v: string | null | undefined) => void;
}) {
  const [open, setOpen] = useState(false);
  const status = edit === null ? <span className="badge warn">will be removed</span>
    : edit !== undefined ? <span className="badge accent">new value, not saved</span>
    : isSet ? <span className="badge ok">set</span>
    : <span className={`badge ${required ? "err" : ""}`}>not set{required ? " · required" : " · optional"}</span>;
  return (
    <div className="secret-field">
      <span className="row"><Icon name="key" size={14} /><span className="field-label">{field}</span>{status}</span>
      {open || edit ? (
        <div className="row">
          <input type="password" autoComplete="new-password" aria-label={`Secret ${field}`} autoFocus
            placeholder={isSet ? "New value" : "Value"} value={edit ?? ""} onChange={(e) => onChange(e.target.value || undefined)} />
          <button className="ghost small" onClick={() => { onChange(undefined); setOpen(false); }}>Cancel</button>
        </div>
      ) : !disabled && (
        <div className="row">
          <button className="small" onClick={() => setOpen(true)}>{isSet ? "Replace" : "Set"}</button>
          {isSet && edit !== null && <button className="ghost small" onClick={() => onChange(null)}>Remove</button>}
          {edit === null && <button className="ghost small" onClick={() => onChange(undefined)}>Keep</button>}
        </div>
      )}
    </div>
  );
}
