import { Background, Controls, MarkerType, ReactFlow, ReactFlowProvider, type Edge } from "@xyflow/react";
import { useEffect, useMemo, useState } from "react";
import { Link, useParams } from "react-router";
import { api, TERMINAL, type NodeRun, type Run, type Service } from "../api";
import { atLeast, useAuth } from "../auth";
import { EditorContext } from "../components/editor/context";
import { FlowNode, type FFNode } from "../components/editor/FlowNode";
import { OutputFiles } from "../components/Files";
import { duration, ErrorText, Icon, JsonView, StatusBadge, timeAgo, useToast } from "../components/ui";

const nodeTypes = { service: FlowNode };
const ORDER = ["failed", "running", "retrying", "cancelled", "succeeded", "pending", "skipped"];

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

  // Poll while the run is in progress (live events come in step 3c).
  useEffect(() => {
    let live = true;
    let timer: ReturnType<typeof setTimeout>;
    const tick = async () => {
      try {
        const r = await api.get<Run>(`/runs/${id}`);
        if (!live) return;
        setRun(r);
        if (!TERMINAL.includes(r.status)) timer = setTimeout(tick, 1000);
      } catch (e) {
        if (live) setError(e);
      }
    };
    tick();
    return () => {
      live = false;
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
          <span className="small-text muted">
            {run.created_by_email ?? "—"} · {timeAgo(run.created_at)} · {duration(run.started_at, run.finished_at)}
          </span>
          <span className="spacer" />
          <span className="row small-text muted">{counts.map(([s, c]) => <span key={s}>{c} {s}</span>)}</span>
          {!done && atLeast(user, "editor") && (
            <button className="danger" onClick={cancel} disabled={cancelling}><Icon name="stop" /> {cancelling ? "Cancelling…" : "Cancel run"}</button>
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
                <section>
                  <h3>Nodes</h3>
                  <div className="node-list">
                    {[...run.nodes].sort((a, b) => (a.started_at ?? "~").localeCompare(b.started_at ?? "~")).map((n) => (
                      <div key={n.node_id} className="node-item" onClick={() => setSelected(n.node_id)}>
                        <code>{n.node_id}</code>
                        <span className="faint small-text">{n.started_at ? duration(n.started_at, n.finished_at) : ""}</span>
                        <StatusBadge status={n.status} attempt={n.attempt} />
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

function NodeDetails({ node: n, onBack }: { node: NodeRun; onBack: () => void }) {
  return (
    <>
      <section>
        <div className="row">
          <button className="ghost small" onClick={onBack}>← All nodes</button>
          <span className="spacer" />
          <StatusBadge status={n.status} attempt={n.attempt} />
        </div>
        <h2><code>{n.node_id}</code></h2>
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
        {n.status === "skipped" && <p className="muted small-text">Not run: an upstream node did not succeed.</p>}
      </section>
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
        {n.inputs ? <><JsonView value={n.inputs} /><OutputFiles outputs={n.inputs} /></> : <p className="muted small-text">Not resolved yet.</p>}
      </section>
      <section>
        <h3>Outputs</h3>
        {n.outputs ? <><JsonView value={n.outputs} /><OutputFiles outputs={n.outputs} /></> : <p className="muted small-text">None yet.</p>}
      </section>
      {n.logs.length > 0 && (
        <section>
          <h3>Logs</h3>
          <div className="event-log">
            {n.logs.map((l, i) => <div key={i} className={`ev ev-${l.level === "error" ? "error" : "log"}`}><span className="ev-name">{l.level}</span><span>{l.message}</span></div>)}
          </div>
        </section>
      )}
    </>
  );
}
