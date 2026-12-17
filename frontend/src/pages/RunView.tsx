import { Background, Controls, MarkerType, ReactFlow, ReactFlowProvider, type Edge } from "@xyflow/react";
import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router";
import { api, ApiError, readEvents, TERMINAL, type Approval, type NodeRun, type Run, type Service, type StreamEvent, type Usage } from "../api";
import { atLeast, useAuth } from "../auth";
import { ApprovalCard } from "../components/ApprovalCard";
import { EditorContext } from "../components/editor/context";
import { FlowNode, type FFNode } from "../components/editor/FlowNode";
import { OutputFiles } from "../components/Files";
import { cost, duration, Empty, ErrorText, Icon, JsonView, StatusBadge, timeAgo, tokens, UsageText, useToast } from "../components/ui";

const nodeTypes = { service: FlowNode };

/** Update a node (item -1) or one of its loop items (created if new), keeping logs and items. */
function patchUnit(nodes: NodeRun[], nodeId: string, item: number, f: (n: NodeRun) => NodeRun): NodeRun[] {
  return nodes.map((n) => {
    if (n.node_id !== nodeId) return n;
    if (item < 0) return { ...f(n), items: n.items };
    const items = [...n.items];
    const at = items.findIndex((i) => i.item === item);
    const base = at >= 0 ? items[at] : ({ node_id: nodeId, item, items: [], logs: [], warnings: [] } as unknown as NodeRun);
    const next = { ...f(base), items: [] };
    if (at >= 0) items[at] = next;
    else items.push(next), items.sort((a, b) => a.item - b.item);
    return { ...n, items };
  });
}
const ORDER = ["failed", "waiting", "running", "retrying", "cancelled", "succeeded", "pending", "skipped"];

export function RunView() {
  return (
    <ReactFlowProvider>
      <RunPage />
    </ReactFlowProvider>
  );
}

function RunPage() {
  const { id } = useParams();
  const { user } = useAuth();
  const toast = useToast();
  const [run, setRun] = useState<Run | null>(null);
  const [error, setError] = useState<unknown>();
  const [services, setServices] = useState<Map<string, Service>>(new Map());
  const [selected, setSelected] = useState<string | null>(null);
  const [cancelling, setCancelling] = useState(false);
  const navigate = useNavigate();

  // Live updates: a snapshot, then changes as they happen. If the stream cannot be opened (an old
  // proxy, say), poll instead; if it drops before the run is over, reconnect (new snapshot).
  const [live, setLive] = useState(false);
  useEffect(() => {
    const ctrl = new AbortController();
    let finished = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const apply = (e: StreamEvent) => {
      if (e.event === "snapshot") setRun(e.data as Run);
      else if (e.event === "run") setRun((r) => r && { ...r, ...e.data });
      else if (e.event === "node") setRun((r) => r && { ...r, nodes: patchUnit(r.nodes, e.data.node_id, e.data.item ?? -1, (n) => ({ ...n, ...e.data })) });
      else if (e.event === "logs") setRun((r) => r && {
        ...r, nodes: patchUnit(r.nodes, e.data.node_id, e.data.item ?? -1,
          (n) => ({ ...n, logs: e.data.reset ? e.data.entries : [...n.logs, ...e.data.entries].slice(-500) })),
      });
      else if (e.event === "end") finished = true;
    };
    const poll = async () => {
      try {
        const r = await api.get<Run>(`/runs/${id}`);
        setRun(r);
        if (!TERMINAL.includes(r.status)) timer = setTimeout(poll, 1000);
      } catch (e) {
        setError(e);
      }
    };
    const connect = async (attempt: number) => {
      try {
        setLive(true);
        await readEvents(`/runs/${id}/events`, apply, ctrl.signal);
        setLive(false);
        if (!finished && !ctrl.signal.aborted) timer = setTimeout(() => connect(0), 500);
      } catch (e) {
        setLive(false);
        if (ctrl.signal.aborted) return;
        if (e instanceof ApiError && e.status === 404) setError(e);
        else if (attempt < 3) timer = setTimeout(() => connect(attempt + 1), 1000 * (attempt + 1));
        else poll();
      }
    };
    connect(0);
    return () => {
      ctrl.abort();
      clearTimeout(timer);
    };
  }, [id]);

  const serviceIds = useMemo(() => [...new Set(run?.graph.nodes.map((n) => n.service_id) ?? [])].join(","), [run?.graph]);
  useEffect(() => {
    if (!serviceIds) return;
    Promise.all(serviceIds.split(",").map((sid) => api.get<Service>(`/services/${sid}`).catch(() => null)))
      .then((list) => setServices(new Map(list.filter((s): s is Service => !!s).map((s) => [s.id, s]))));
  }, [serviceIds]);

  const state = useMemo(() => new Map((run?.nodes ?? []).map((n) => [n.node_id, n])), [run]);
  const nodes: FFNode[] = useMemo(() => (run?.graph.nodes ?? []).map((n) => ({
    id: n.id, type: "service", position: n.position, data: { node: n }, selected: n.id === selected, draggable: false,
  })), [run?.graph, selected]);
  const edges: Edge[] = useMemo(() => (run?.graph.edges ?? []).map((e) => {
    const s = state.get(e.source)?.status;
    return {
      id: `${e.source}->${e.target}`, source: e.source, target: e.target, markerEnd: { type: MarkerType.ArrowClosed },
      animated: s === "succeeded" && state.get(e.target)?.status === "running",
    };
  }), [run?.graph, state]);

  if (error instanceof ApiError && error.status === 404) {
    return (
      <div className="page">
        <Empty title="Run not found">
          <span>It doesn't exist, or it isn't yours: you see the runs you started, the runs of your instances and the ones you are asked to approve. <Link to="/runs">All your runs</Link></span>
        </Empty>
      </div>
    );
  }
  if (error) return <div className="page"><ErrorText error={error} /></div>;
  if (!run) return null;

  const done = TERMINAL.includes(run.status);
  const node = selected ? state.get(selected) : undefined;
  const counts = ORDER.map((s) => [s, run.nodes.filter((n) => n.status === s).length] as const).filter(([, c]) => c);

  const cancel = async () => {
    setCancelling(true);
    try {
      await api.post(`/runs/${run.id}/cancel`);
      toast("Cancellation requested");
    } catch (e) {
      toast((e as Error).message, "error");
      setCancelling(false);
    }
  };

  const remove = async () => {
    if (!confirm("Delete this run, its files and large values, and the uploads only it used? This cannot be undone.")) return;
    try {
      const out = await api.del(`/runs/${run.id}`) as unknown as { uploads: string[] };
      toast(`Run deleted${out?.uploads?.length ? `, with ${out.uploads.length} upload${out.uploads.length === 1 ? "" : "s"} only it used` : ""}`);
      navigate("/runs");
    } catch (e) {
      toast((e as Error).message, "error");
    }
  };

  return (
    <EditorContext.Provider value={{ services, issuesByNode: new Map(), readOnly: true, runState: state }}>
      <div className="editor">
        <div className="editor-bar">
          <div className="editor-title">
            <span className="crumb">
              <Link to="/runs">Runs</Link> / <Link to={`/workflows/${run.workflow_id}`}>{run.workflow_name}</Link> · v{run.version}
              {run.instance_name && <> · <Link to={`/instances/${run.instance_id}`}>{run.instance_name}</Link></>}
            </span>
            <h1>{run.workflow_title}</h1>
          </div>
          <StatusBadge status={run.status} />
          {live && !done && <span className="live-dot" title="Updates arrive as they happen">live</span>}
          <span className="small-text muted">
            {run.created_by_email ?? "—"} · {timeAgo(run.created_at)} · {duration(run.started_at, run.finished_at)}
            {run.usage && <> · <UsageText usage={run.usage} /></>}
          </span>
          <span className="spacer" />
          <span className="row small-text muted">{counts.map(([s, c]) => <span key={s}>{c} {s}</span>)}</span>
          {!done && atLeast(user, "editor") && (
            <button className="danger" onClick={cancel} disabled={cancelling}><Icon name="stop" /> {cancelling ? "Cancelling…" : "Cancel run"}</button>
          )}
          {done && atLeast(user, "editor") && (
            <button className="ghost danger" onClick={remove} title="Delete the run and its files"><Icon name="trash" /> Delete</button>
          )}
        </div>

        <div className="run-body">
          <div className="canvas">
            <ReactFlow<FFNode, Edge>
              nodes={nodes}
              edges={edges}
              nodeTypes={nodeTypes}
              nodesDraggable={false}
              nodesConnectable={false}
              onNodeClick={(_, n) => setSelected(n.id)}
              onPaneClick={() => setSelected(null)}
              fitView
              fitViewOptions={{ padding: 0.25, maxZoom: 1 }}
              proOptions={{ hideAttribution: true }}
            >
              <Background gap={20} size={1.2} />
              <Controls showInteractive={false} />
            </ReactFlow>
          </div>

          <aside className="run-side" aria-label="Run details">
            {node ? <NodeDetails node={node} onBack={() => setSelected(null)} /> : (
              <>
                <RunApprovals runId={run.id} waiting={run.nodes.filter((n) => n.status === "waiting").length} />
                <section>
                  <h3>Nodes</h3>
                  <div className="node-list">
                    {[...run.nodes].sort((a, b) => (a.started_at ?? "~").localeCompare(b.started_at ?? "~")).map((n) => (
                      <div key={n.node_id} className="node-item" onClick={() => setSelected(n.node_id)}>
                        <code>{n.node_id}</code>
                        <span className="faint small-text">
                          {n.started_at ? duration(n.started_at, n.finished_at) : ""}
                          {n.usage && <> · <UsageText usage={n.usage} /></>}
                        </span>
                        <span className="row tight">{n.cached && <CachedBadge />}<StatusBadge status={n.status} attempt={n.attempt} /></span>
                      </div>
                    ))}
                  </div>
                </section>
                {run.error && (
                  <section>
                    <h3>Errors</h3>
                    {Object.entries(run.error.nodes ?? {}).map(([n, m]) => (
                      <div key={n} className="issue error clickable" onClick={() => setSelected(n)}><Icon name="alert" size={14} /><span><strong>{n}</strong>: {m}</span></div>
                    ))}
                    {Object.entries(run.error.outputs ?? {}).map(([n, m]) => (
                      <div key={n} className="issue error"><Icon name="alert" size={14} /><span>output <strong>{n}</strong>: {m}</span></div>
                    ))}
                    {run.error.message && <div className="issue error"><Icon name="alert" size={14} /><span>{run.error.message}</span></div>}
                  </section>
                )}
                <section>
                  <h3>Outputs</h3>
                  {run.outputs && Object.keys(run.outputs).length ? <><JsonView value={run.outputs} /><OutputFiles outputs={run.outputs} /></>
                    : <p className="muted small-text">{done ? "This workflow declares no outputs." : "Available when the run finishes."}</p>}
                </section>
                {(Object.keys(run.config).length > 0 || Object.keys(run.secrets).length > 0) && (
                  <section>
                    <h3>Instance settings</h3>
                    {Object.keys(run.config).length > 0 && <JsonView value={run.config} />}
                    {Object.entries(run.secrets).map(([n, fields]) => (
                      <div key={n} className="small-text muted"><Icon name="key" size={12} /> <code>{n}</code>: {fields.join(", ")} (secret, not shown)</div>
                    ))}
                  </section>
                )}
                <section>
                  <h3>Parameters</h3>
                  {Object.keys(run.params).length ? <><JsonView value={run.params} /><OutputFiles outputs={run.params} /></> : <p className="muted small-text">None.</p>}
                </section>
              </>
            )}
          </aside>
        </div>
      </div>
    </EditorContext.Provider>
  );
}

/** The requests this run waits for, decidable right here. */
function RunApprovals({ runId, waiting }: { runId: string; waiting: number }) {
  const [list, setList] = useState<Approval[]>([]);
  useEffect(() => {
    if (!waiting) {
      setList([]);
      return;
    }
    let live = true;
    api.get<Approval[]>(`/approvals?run_id=${runId}`).then((a) => live && setList(a)).catch(() => {});
    return () => { live = false; };
  }, [runId, waiting]);
  if (!list.length) return null;
  return (
    <section className="run-approvals">
      <h3>Waiting for approval</h3>
      <div className="stack">
        {list.map((a) => <ApprovalCard key={a.id} approval={a} showRun={false}
          onChange={(x) => setList((l) => l.map((y) => (y.id === x.id ? x : y)))} />)}
      </div>
    </section>
  );
}

function NodeDetails({ node, onBack }: { node: NodeRun; onBack: () => void }) {
  const [itemIdx, setItemIdx] = useState<number | null>(null);
  const item = itemIdx != null ? node.items.find((i) => i.item === itemIdx) : undefined;
  useEffect(() => setItemIdx(null), [node.node_id]);
  if (item) return <UnitDetails n={item} title={<><code>{node.node_id}</code> · item {item.item}</>} back="← Loop" onBack={() => setItemIdx(null)} />;
  return (
    <UnitDetails n={node} title={<code>{node.node_id}</code>} back="← All nodes" onBack={onBack}>
      {node.item_count != null && node.items.length > 0 && (
        <section>
          <h3>Items</h3>
          <div className="item-list">
            {node.items.map((i) => (
              <div key={i.item} className="node-item" onClick={() => setItemIdx(i.item)}>
                <span><code>#{i.item}</code> <span className="faint small-text">{summary(i.inputs)}</span></span>
                <span className="faint small-text">{i.started_at ? duration(i.started_at, i.finished_at) : ""}</span>
                <span className="row tight">{i.cached && <CachedBadge />}<StatusBadge status={i.status} attempt={i.attempt} /></span>
              </div>
            ))}
          </div>
        </section>
      )}
    </UnitDetails>
  );
}

function summary(v: unknown): string {
  const text = v == null ? "" : JSON.stringify(Object.values(v as object).length === 1 ? Object.values(v as object)[0] : v);
  return text.length > 40 ? `${text.slice(0, 40)}…` : text;
}

function UnitDetails({ n, title, back, onBack, children }: {
  n: NodeRun; title: React.ReactNode; back: string; onBack: () => void; children?: React.ReactNode;
}) {
  return (
    <>
      <section>
        <div className="row">
          <button className="ghost small" onClick={onBack}>{back}</button>
          <span className="spacer" />
          {n.cached && <CachedBadge />}
          <StatusBadge status={n.status} attempt={n.attempt} />
        </div>
        <h2>{title}</h2>
        <dl className="kv">
          <dt>Attempt</dt><dd>{n.attempt || "—"}</dd>
          <dt>Started</dt><dd>{n.started_at ? new Date(n.started_at).toLocaleTimeString() : "—"}</dd>
          <dt>Duration</dt><dd>{duration(n.started_at, n.finished_at)}</dd>
          {n.job_id && <><dt>Job</dt><dd><code className="small-text">{n.job_id}</code></dd></>}
        </dl>
        {n.status === "running" && n.progress != null && (
          <div className="stack tight">
            <div className="progress"><div style={{ width: `${Math.round(n.progress * 100)}%` }} /></div>
            {n.message && <span className="small-text muted">{n.message}</span>}
          </div>
        )}
        {n.status === "skipped" && <p className="muted small-text">{n.message ?? "Not run: an upstream node did not succeed."}</p>}
        {n.item_count != null && <p className="small-text muted">Loop over {n.item_count} item{n.item_count === 1 ? "" : "s"}.</p>}
      </section>
      {n.usage && <UsageTable usage={n.usage} />}
      {children}
      {n.error && (
        <section>
          <h3>Error</h3>
          <div className="issue error"><Icon name="alert" size={14} /><span>{n.error.message ?? JSON.stringify(n.error)}{n.error.code ? ` (${n.error.code})` : ""}</span></div>
          {n.status === "retrying" && <p className="muted small-text">Will be retried.</p>}
        </section>
      )}
      {n.warnings.length > 0 && (
        <section>
          <h3>Warnings</h3>
          {n.warnings.map((w, i) => <div key={i} className="issue warning"><Icon name="alert" size={14} /><span>{w}</span></div>)}
        </section>
      )}
      <section>
        <h3>Inputs</h3>
        {n.inputs ? <><JsonView value={n.inputs} /><OutputFiles outputs={n.inputs} /></>
          : <p className="muted small-text">{n.item_count != null ? "Each item has its own inputs: pick one above." : "Not resolved yet."}</p>}
      </section>
      <section>
        <h3>Outputs</h3>
        {n.outputs ? <><JsonView value={n.outputs} /><OutputFiles outputs={n.outputs} /></> : <p className="muted small-text">None yet.</p>}
      </section>
      {n.logs.length > 0 && (
        <section>
          <h3>Logs</h3>
          <LogView logs={n.logs} total={n.log_count} />
        </section>
      )}
    </>
  );
}

/** Log lines that follow new output, unless you scrolled up to read. */
function LogView({ logs, total }: { logs: NodeRun["logs"]; total: number }) {
  const box = useRef<HTMLDivElement>(null);
  const stick = useRef(true);
  useEffect(() => {
    if (stick.current && box.current) box.current.scrollTop = box.current.scrollHeight;
  }, [logs]);
  return (
    <>
      {total > logs.length && <p className="faint small-text">Showing the last {logs.length} of {total} lines.</p>}
      <div className="event-log" ref={box}
        onScroll={(e) => { const el = e.currentTarget; stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 24; }}>
        {logs.map((l, i) => (
          <div key={i} className={`ev ev-${l.level === "error" ? "error" : l.level === "warning" ? "warn" : "log"}`}>
            <span className="ev-name">{l.level}</span><span>{l.message}</span>
          </div>
        ))}
      </div>
    </>
  );
}

function CachedBadge() {
  return <span className="badge" title="Outputs reused from an earlier call with the same inputs: the service was not called">cached</span>;
}

function UsageTable({ usage }: { usage: Usage }) {
  const rows = usage.by_model.length > 1 ? [...usage.by_model, { ...usage, model: "Total" }] : usage.by_model;
  const cache = usage.cache_read_tokens + usage.cache_write_tokens > 0;
  return (
    <section>
      <h3>Model usage</h3>
      <table className="usage-table">
        <thead><tr><th>Model</th><th>Calls</th><th>In</th><th>Out</th>{cache && <th>Cache r/w</th>}<th>Cost</th></tr></thead>
        <tbody>
          {rows.map((m) => (
            <tr key={m.model} className={m.model === "Total" && rows.length > 1 ? "total" : undefined}>
              <td><code className="small-text">{m.model}</code></td>
              <td>{m.calls}</td>
              <td title={m.input_tokens.toLocaleString()}>{tokens(m.input_tokens)}</td>
              <td title={m.output_tokens.toLocaleString()}>{tokens(m.output_tokens)}</td>
              {cache && <td>{tokens(m.cache_read_tokens)} / {tokens(m.cache_write_tokens)}</td>}
              <td title={m.unpriced ? "Some calls have no known price: set it on the Models page" : undefined}>
                {m.unpriced && m.cost_usd === 0 ? <span className="faint">unpriced</span> : <>{cost(m.cost_usd)}{m.unpriced && "+"}</>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="faint small-text">Every attempt counts. Input excludes prompt-cache reads and writes.</p>
    </section>
  );
}
