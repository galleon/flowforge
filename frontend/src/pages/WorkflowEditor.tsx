import {
  addEdge as rfAddEdge,
  Background,
  Controls,
  MarkerType,
  MiniMap,
  ReactFlow,
  ReactFlowProvider,
  useEdgesState,
  useNodesState,
  useReactFlow,
  type Connection,
  type Edge,
} from "@xyflow/react";
import { useCallback, useEffect, useMemo, useRef, useState, type DragEvent } from "react";
import { Link, useBlocker, useParams } from "react-router";
import {
  api,
  type DraftResult,
  type Graph,
  type GraphNode,
  type Issue,
  type JSONSchema,
  type Service,
  type ServiceSummary,
  type Version,
  type VersionSummary,
  type Workflow,
} from "../api";
import { atLeast, canEdit, useAuth } from "../auth";
import { EditorContext } from "../components/editor/context";
import { FlowNode, type FFNode } from "../components/editor/FlowNode";
import { NodePanel, VersionsPanel, WorkflowPanel, type EditorActions } from "../components/editor/Inspector";
import { RunDialog } from "../components/RunDialog";
import { Dialog, ErrorText, Icon, ModeBadge, useToast } from "../components/ui";
import { wouldCycle } from "../lib/graph";
import { exampleValue, NODE_ID, properties, renameRefs, uniqueId } from "../lib/schema";

const nodeTypes = { service: FlowNode };
const DND_TYPE = "application/x-flowforge-service";

const toRfNodes = (g: Graph): FFNode[] =>
  g.nodes.map((n) => ({ id: n.id, type: "service", position: n.position, data: { node: n } }));
const toRfEdges = (g: Graph): Edge[] =>
  g.edges.map((e) => ({ id: `${e.source}->${e.target}`, source: e.source, target: e.target, markerEnd: { type: MarkerType.ArrowClosed } }));

/** Stable JSON for dirty checks (key order independent of edit order). */
function canonical(v: unknown): string {
  return JSON.stringify(v, (_, x) =>
    x && typeof x === "object" && !Array.isArray(x) ? Object.fromEntries(Object.entries(x).sort(([a], [b]) => a.localeCompare(b))) : x,
  );
}

export function WorkflowEditor() {
  return (
    <ReactFlowProvider>
      <Editor />
    </ReactFlowProvider>
  );
}

function Editor() {
  const { id } = useParams();
  const { user } = useAuth();
  const toast = useToast();
  const flow = useReactFlow();

  const [wf, setWf] = useState<Workflow | null>(null);
  const [loadError, setLoadError] = useState<unknown>();
  const [services, setServices] = useState<Map<string, Service>>(new Map());
  const [catalog, setCatalog] = useState<ServiceSummary[]>([]);
  const [paletteQ, setPaletteQ] = useState("");

  // Draft state: nodes/edges live in React Flow, the rest here.
  const [nodes, setNodes, onNodesChange] = useNodesState<FFNode>([]);
  const [edges, setEdges, onEdgesChange] = useEdgesState<Edge>([]);
  // Edges a node consumes the stream of (for each: nodes.<source>.stream) are drawn as streams.
  const shownEdges = useMemo(() => {
    const streams = new Set(nodes.flatMap((n) => {
      const m = /^\s*nodes\.([a-z_][a-z0-9_]*)\.stream\s*$/.exec(n.data.node.for_each ?? "");
      return m ? [`${m[1]}->${n.id}`] : [];
    }));
    return streams.size ? edges.map((e) => (streams.has(e.id) ? { ...e, className: "stream-edge", animated: true, label: "stream" } : e)) : edges;
  }, [edges, nodes]);
  const [paramsSchema, setParamsSchema] = useState<JSONSchema>({ type: "object", properties: {} });
  const [experience, setExperience] = useState<Graph["chat_experience"]>();
  const [outputs, setOutputs] = useState<Record<string, string>>({});
  const [saved, setSaved] = useState("");
  const [issues, setIssues] = useState<Issue[]>([]);
  const [selected, setSelected] = useState<string | null>(null);
  const [editedSample, setEditedSample] = useState<unknown>(undefined);
  const [panel, setPanel] = useState<"inspect" | "versions">("inspect");
  const [versions, setVersions] = useState<VersionSummary[]>();
  const [viewing, setViewing] = useState<Version | null>(null);
  const [publishing, setPublishing] = useState(false);
  const [running, setRunning] = useState(false);
  const [busy, setBusy] = useState(false);

  // Sample params follow the params schema until the user edits them.
  const sampleParams = editedSample !== undefined ? editedSample : exampleValue(paramsSchema) ?? {};
  const owner = canEdit(user, wf?.owner_id ?? null);
  const readOnly = !owner || viewing !== null;

  const graph: Graph = useMemo(() => ({
    params_schema: paramsSchema,
    ...(experience && { chat_experience: experience }),
    // Same defaults as the server (app/workflow.py Node), so saved and local graphs compare equal.
    nodes: nodes.map((n) => ({
      ...n.data.node, templates: n.data.node.templates ?? {}, retries: n.data.node.retries ?? 2, timeout_s: n.data.node.timeout_s ?? null,
      when: n.data.node.when ?? "", for_each: n.data.node.for_each ?? "", max_parallel: n.data.node.max_parallel ?? 4,
      trigger: n.data.node.trigger ?? "all_succeeded",
      cache: n.data.node.cache ?? false, cache_ttl_s: n.data.node.cache_ttl_s ?? null,
      position: { x: Math.round(n.position.x), y: Math.round(n.position.y) },
    })),
    edges: edges.map((e) => ({ source: e.source, target: e.target })),
    outputs,
  }), [nodes, edges, paramsSchema, outputs, experience]);
  const dirty = !!wf && canonical(graph) !== saved && viewing === null;

  const loadGraph = useCallback((g: Graph) => {
    setNodes(toRfNodes(g));
    setEdges(toRfEdges(g));
    setParamsSchema(g.params_schema);
    setOutputs(g.outputs);
    setExperience(g.chat_experience);
  }, [setNodes, setEdges]);

  const markSaved = (g: Graph) => setSaved(canonical({ ...g, nodes: g.nodes.map((n) => ({ ...n, service: n.service ?? null })) }));

  // ------------------------------------------------------------------ loading
  useEffect(() => {
    let live = true;
    (async () => {
      try {
        const [w, list] = await Promise.all([api.get<Workflow>(`/workflows/${id}`), api.get<ServiceSummary[]>("/services")]);
        const details = await Promise.all(list.map((s) => api.get<Service>(`/services/${s.id}`).catch(() => null)));
        if (!live) return;
        setCatalog(list);
        setServices(new Map(details.filter((d): d is Service => !!d).map((d) => [d.id, d])));
        setWf(w);
        loadGraph(w.draft);
        markSaved(w.draft);
        setIssues(w.issues);
        setTimeout(() => flow.fitView({ padding: 0.25, maxZoom: 1 }), 50);
      } catch (e) {
        if (live) setLoadError(e);
      }
    })();
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);

  // Saved graphs carry service refs filled by the server: keep them in the dirty check.
  useEffect(() => {
    if (!wf) return;
    setNodes((ns) => ns.map((n) => {
      const svc = services.get(n.data.node.service_id);
      const ref = svc ? `${svc.name}@${svc.version}` : n.data.node.service;
      return ref === n.data.node.service ? n : { ...n, data: { node: { ...n.data.node, service: ref } } };
    }));
  }, [services, wf, setNodes]);

  // ------------------------------------------------------- live validation
  const validationKey = useMemo(() => canonical({ ...graph, nodes: graph.nodes.map((n) => ({ ...n, position: null, label: null })) }), [graph]);
  useEffect(() => {
    if (!wf || viewing) return;
    const t = setTimeout(() => {
      api.post<{ issues: Issue[] }>("/workflows/validate", graph).then((r) => setIssues(r.issues)).catch((e) => {
        setIssues([{ level: "error", message: e.message, node_id: null, field: null }]);
      });
    }, 400);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [validationKey, viewing]);

  const issuesByNode = useMemo(() => {
    const m = new Map<string, Issue[]>();
    for (const i of issues) if (i.node_id) m.set(i.node_id, [...(m.get(i.node_id) ?? []), i]);
    return m;
  }, [issues]);
  const errorCount = issues.filter((i) => i.level === "error").length;

  // ------------------------------------------------------------------- actions
  const actions: EditorActions = useMemo(() => ({
    updateNode: (nid, patch) =>
      setNodes((ns) => ns.map((n) => (n.id === nid ? { ...n, data: { node: { ...n.data.node, ...patch } } } : n))),
    renameNode: (from, to) => {
      if (!NODE_ID.test(to)) return "Use lower case letters, digits and _ (not starting with a digit).";
      if (nodes.some((n) => n.id === to)) return `'${to}' is already used.`;
      const fix = (m: Record<string, string>) => Object.fromEntries(Object.entries(m).map(([k, v]) => [k, renameRefs(v, from, to)]));
      setNodes((ns) => ns.map((n) => {
        const node = { ...n.data.node, inputs: fix(n.data.node.inputs) };
        return n.id === from ? { ...n, id: to, data: { node: { ...node, id: to } } } : { ...n, data: { node } };
      }));
      setEdges((es) => toRfEdges({ edges: es.map((e) => ({ source: e.source === from ? to : e.source, target: e.target === from ? to : e.target })) } as Graph));
      setOutputs((o) => fix(o));
      setSelected(to);
      return null;
    },
    removeNode: (nid) => {
      setNodes((ns) => ns.filter((n) => n.id !== nid));
      setEdges((es) => es.filter((e) => e.source !== nid && e.target !== nid));
      setSelected(null);
    },
    addEdge: (source, target) =>
      setEdges((es) => {
        const plain = es.map((e) => ({ source: e.source, target: e.target }));
        if (plain.some((e) => e.source === source && e.target === target) || wouldCycle(plain, source, target)) return es;
        return rfAddEdge({ source, target, id: `${source}->${target}`, markerEnd: { type: MarkerType.ArrowClosed } }, es);
      }),
    setParamsSchema,
    setOutputs, setExperience,
    select: (nid) => {
      setSelected(nid);
      setPanel("inspect");
      setNodes((ns) => ns.map((n) => ({ ...n, selected: n.id === nid })));
      const n = nid && flow.getNode(nid);
      if (n) flow.setCenter(n.position.x + 115, n.position.y + 60, { zoom: Math.max(flow.getZoom(), 0.9), duration: 300 });
    },
  }), [nodes, setNodes, setEdges, flow]);

  const addService = useCallback((serviceId: string, position?: { x: number; y: number }) => {
    const svc = services.get(serviceId);
    if (!svc) return;
    setNodes((ns) => {
      const nid = uniqueId(svc.name, ns.map((n) => n.id));
      // Pre-map inputs that have a run parameter of the same name.
      const params = new Set(properties(paramsSchema).map(([k]) => k));
      const inputs = Object.fromEntries(properties(svc.manifest.input_schema).filter(([k]) => params.has(k)).map(([k]) => [k, `params.${k}`]));
      const pos = position ?? (() => {
        // Right of the right-most node, or in the middle of the view for the first one.
        const last = ns.reduce<FFNode | null>((a, n) => (!a || n.position.x > a.position.x ? n : a), null);
        if (last) return { x: last.position.x + 300, y: last.position.y };
        const el = document.querySelector(".canvas")?.getBoundingClientRect();
        const p = el ? flow.screenToFlowPosition({ x: el.left + el.width / 2, y: el.top + el.height / 2 }) : { x: 0, y: 0 };
        return { x: p.x - 115, y: p.y - 50 };
      })();
      const node: GraphNode = { id: nid, service_id: svc.id, service: `${svc.name}@${svc.version}`, label: "", position: pos, inputs, config: {} };
      setSelected(nid);
      return [...ns.map((n) => ({ ...n, selected: false })), { id: nid, type: "service" as const, position: pos, data: { node }, selected: true }];
    });
    if (!position) setTimeout(() => flow.fitView({ padding: 0.25, maxZoom: 1, duration: 200 }), 30);
  }, [services, paramsSchema, setNodes, flow]);

  const save = useCallback(async () => {
    if (!wf || readOnly) return null;
    setBusy(true);
    try {
      const r = await api.put<DraftResult>(`/workflows/${wf.id}/draft`, graph);
      markSaved(r.draft);
      setIssues(r.issues);
      setWf((w) => (w ? { ...w, draft_changed: r.draft_changed, updated_at: r.updated_at } : w));
      return r;
    } catch (e) {
      toast((e as Error).message, "error");
      return null;
    } finally {
      setBusy(false);
    }
  }, [wf, readOnly, graph, toast]);

  const loadVersions = useCallback(async () => {
    if (wf) setVersions(await api.get<VersionSummary[]>(`/workflows/${wf.id}/versions`));
  }, [wf]);
  useEffect(() => {
    if (panel === "versions") loadVersions();
  }, [panel, loadVersions]);

  const draftBackup = useRef<Graph | null>(null);
  const view = async (v: number | null) => {
    if (!wf) return;
    if (v === null) {
      if (draftBackup.current) loadGraph(draftBackup.current);
      draftBackup.current = null;
      setViewing(null);
      return;
    }
    const ver = await api.get<Version>(`/workflows/${wf.id}/versions/${v}`);
    if (!viewing) draftBackup.current = graph;
    setViewing(ver);
    setSelected(null);
    loadGraph(ver.graph);
    api.post<{ issues: Issue[] }>("/workflows/validate", ver.graph).then((r) => setIssues(r.issues)).catch(() => {});
  };

  const restore = async (v: number) => {
    if (!wf) return;
    if (dirty && !confirm("Replace the unsaved draft with this version?")) return;
    const r = await api.post<DraftResult>(`/workflows/${wf.id}/versions/${v}/restore`);
    draftBackup.current = null;
    setViewing(null);
    loadGraph(r.draft);
    markSaved(r.draft);
    setIssues(r.issues);
    setWf({ ...wf, draft_changed: r.draft_changed });
    toast(`Draft restored from v${v}`);
  };

  // Cmd/Ctrl+S
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key === "s") {
        e.preventDefault();
        if (dirty) save();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [dirty, save]);

  // Unsaved changes guard
  const blocker = useBlocker(({ currentLocation, nextLocation }) => dirty && currentLocation.pathname !== nextLocation.pathname);
  useEffect(() => {
    if (blocker.state === "blocked") {
      if (confirm("You have unsaved changes. Leave anyway?")) blocker.proceed();
      else blocker.reset();
    }
  }, [blocker]);
  useEffect(() => {
    if (!dirty) return;
    const onUnload = (e: BeforeUnloadEvent) => e.preventDefault();
    window.addEventListener("beforeunload", onUnload);
    return () => window.removeEventListener("beforeunload", onUnload);
  }, [dirty]);

  // ---------------------------------------------------------------- canvas events
  const onConnect = useCallback((c: Connection) => c.source && c.target && actions.addEdge(c.source, c.target), [actions]);
  const isValidConnection = useCallback(
    (c: Connection | Edge) => !wouldCycle(edges.map((e) => ({ source: e.source, target: e.target })), c.source!, c.target!),
    [edges],
  );
  const onDrop = (e: DragEvent) => {
    e.preventDefault();
    const sid = e.dataTransfer.getData(DND_TYPE);
    if (!sid || readOnly) return;
    const p = flow.screenToFlowPosition({ x: e.clientX, y: e.clientY });
    addService(sid, { x: p.x - 115, y: p.y - 30 });
  };

  if (loadError) return <div className="page"><ErrorText error={loadError} /></div>;
  if (!wf) return null;

  const upToDate = !dirty && !!wf.latest_version && !wf.draft_changed;
  const selectedNode = graph.nodes.find((n) => n.id === selected);
  const paletteItems = catalog.filter((s) => !paletteQ || `${s.name} ${s.title} ${s.tags.join(" ")}`.toLowerCase().includes(paletteQ.toLowerCase()));
  const status = viewing ? null : dirty ? "Unsaved changes" : wf.latest_version && wf.draft_changed ? `Saved · differs from v${wf.latest_version}` : "Saved";

  return (
    <EditorContext.Provider value={{ services, issuesByNode, readOnly }}>
      <div className="editor">
        <div className="editor-bar">
          <div className="editor-title">
            <span className="crumb"><Link to="/workflows">Workflows</Link> / <code>{wf.name}</code></span>
            <h1>{wf.title}</h1>
          </div>
          {wf.latest_version ? <span className="badge ok">v{wf.latest_version} published</span> : <span className="badge">never published</span>}
          {status && <span className={`small-text ${dirty ? "" : "muted"}`} style={dirty ? { color: "var(--warn)" } : undefined}>{status}</span>}
          <span className="spacer" />
          <button className="ghost" onClick={() => { actions.select(null); setPanel("inspect"); }} title="Show all issues">
            {errorCount ? <span className="badge err">{errorCount} error{errorCount > 1 ? "s" : ""}</span> : null}
            {issues.length - errorCount ? <span className="badge warn">{issues.length - errorCount} warning{issues.length - errorCount > 1 ? "s" : ""}</span> : null}
            {!issues.length && <span className="badge ok"><Icon name="check" size={12} /> valid</span>}
          </button>
          <button className={panel === "versions" ? "primary" : ""} onClick={() => setPanel(panel === "versions" ? "inspect" : "versions")}>
            <Icon name="history" /> Versions
          </button>
          <Link className="btn" to={`/instances?workflow=${wf.id}`}><Icon name="instances" /> Instances</Link>
          <Link className="btn" to={`/runs?workflow=${wf.id}`}><Icon name="runs" /> Runs</Link>
          {atLeast(user, "editor") && (
            <button onClick={() => setRunning(true)} disabled={!wf.latest_version}
              title={wf.latest_version ? "Run a published version" : "Publish a version first"}><Icon name="play" /> Run</button>
          )}
          {owner && (
            <>
              <button onClick={save} disabled={!dirty || busy} title="Save draft (⌘S)"><Icon name="save" /> Save</button>
              <button className="primary" disabled={busy || viewing !== null || errorCount > 0 || !graph.nodes.length || upToDate}
                title={errorCount ? "Fix the errors first" : !graph.nodes.length ? "Add a node first" : upToDate ? `The draft is identical to v${wf.latest_version}` : "Publish a new version"}
                onClick={() => setPublishing(true)}><Icon name="upload" /> Publish</button>
            </>
          )}
        </div>

        <div className={`editor-body ${readOnly ? "no-palette" : ""}`}>
          {!readOnly && (
            <aside className="palette" aria-label="Services">
              <input type="search" placeholder="Filter services…" value={paletteQ} onChange={(e) => setPaletteQ(e.target.value)} />
              {paletteItems.map((s) => (
                <div key={s.id} className="palette-item" draggable title="Drag onto the canvas, or double-click to add"
                  onDragStart={(e) => { e.dataTransfer.setData(DND_TYPE, s.id); e.dataTransfer.effectAllowed = "copy"; }}
                  onDoubleClick={() => addService(s.id)}>
                  <span className="name">{s.title} <span className="spacer" /><ModeBadge mode={s.mode} /></span>
                  <span className="ref">{s.name}@{s.version}</span>
                </div>
              ))}
              {catalog.length === 0 && <p className="muted small-text">No services registered. <Link to="/services">Register one</Link> first.</p>}
            </aside>
          )}

          <div className="canvas" onDrop={onDrop} onDragOver={(e) => { e.preventDefault(); e.dataTransfer.dropEffect = "copy"; }}>
            {viewing && (
              <div className="banner">
                <Icon name="eye" /> Viewing <strong>v{viewing.version}</strong> (read-only)
                {owner && <button className="small" onClick={() => restore(viewing.version)}>Restore to draft</button>}
                <button className="small" onClick={() => view(null)}>Back to draft</button>
              </div>
            )}
            {!graph.nodes.length && !readOnly && (
              <div className="banner" style={{ top: "40%" }}>Drag a service from the left to start.</div>
            )}
            <ReactFlow<FFNode, Edge>
              nodes={nodes}
              edges={shownEdges}
              nodeTypes={nodeTypes}
              onNodesChange={readOnly ? undefined : onNodesChange}
              onEdgesChange={readOnly ? undefined : onEdgesChange}
              onConnect={onConnect}
              isValidConnection={isValidConnection}
              onSelectionChange={({ nodes: sel }) => setSelected(sel.length === 1 ? sel[0].id : null)}
              onPaneClick={() => setSelected(null)}
              nodesDraggable={!readOnly}
              nodesConnectable={!readOnly}
              deleteKeyCode={readOnly ? null : ["Backspace", "Delete"]}
              defaultEdgeOptions={{ markerEnd: { type: MarkerType.ArrowClosed } }}
              minZoom={0.2}
              proOptions={{ hideAttribution: true }}
            >
              <Background gap={20} size={1.2} />
              <Controls showInteractive={false} />
              <MiniMap pannable zoomable nodeStrokeWidth={3} />
            </ReactFlow>
          </div>

          <aside className="inspector" aria-label="Inspector">
            {panel === "versions" ? (
              <VersionsPanel versions={versions} latest={wf.latest_version} viewing={viewing?.version ?? null}
                canRestore={owner} onView={view} onRestore={restore} />
            ) : selectedNode ? (
              <NodePanel node={selectedNode} graph={graph} services={services} issues={issues} readOnly={readOnly}
                actions={actions} sampleParams={sampleParams} />
            ) : (
              <WorkflowPanel graph={graph} services={services} issues={issues} readOnly={readOnly} actions={actions}
                sampleParams={sampleParams} setSampleParams={setEditedSample}
                title={wf.title} description={wf.description} canEditMeta={owner}
                onMeta={async (patch) => {
                  try {
                    const w = await api.patch<Workflow>(`/workflows/${wf.id}`, patch);
                    setWf({ ...wf, title: w.title, description: w.description });
                  } catch (e) {
                    toast((e as Error).message, "error");
                  }
                }} />
            )}
          </aside>
        </div>
      </div>

      {running && wf.latest_version && <RunDialog workflowId={wf.id} latest={wf.latest_version} onClose={() => setRunning(false)} />}
      {publishing && (
        <PublishDialog
          onClose={() => setPublishing(false)}
          next={(wf.latest_version ?? 0) + 1}
          dirty={dirty}
          onPublish={async (comment) => {
            if (dirty && !(await save())) return;
            const v = await api.post<Version>(`/workflows/${wf.id}/versions`, { comment });
            markSaved(v.graph);
            setWf({ ...wf, latest_version: v.version, draft_changed: false });
            setPublishing(false);
            if (panel === "versions") loadVersions();
            toast(`Published v${v.version}`);
          }}
        />
      )}
    </EditorContext.Provider>
  );
}

function PublishDialog(p: { onClose: () => void; next: number; dirty: boolean; onPublish: (comment: string) => Promise<void> }) {
  const [comment, setComment] = useState("");
  const [error, setError] = useState<unknown>();
  const [busy, setBusy] = useState(false);
  return (
    <Dialog title={`Publish version ${p.next}`} onClose={p.onClose}
      footer={<>
        <button onClick={p.onClose}>Cancel</button>
        <button className="primary" disabled={busy} onClick={async () => {
          setBusy(true);
          setError(undefined);
          try {
            await p.onPublish(comment);
          } catch (e) {
            setError(e);
          } finally {
            setBusy(false);
          }
        }}><Icon name="upload" /> Publish v{p.next}</button>
      </>}>
      <p className="muted">A published version is frozen: later edits go to the draft and need a new version.{p.dirty && " Unsaved changes are saved first."}</p>
      <label className="field">
        <span className="field-label">What changed?</span>
        <textarea rows={3} value={comment} onChange={(e) => setComment(e.target.value)} autoFocus placeholder="e.g. add word count step" />
      </label>
      <ErrorText error={error} />
    </Dialog>
  );
}
