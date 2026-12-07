import { useState } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { api, type Instance, type WorkflowSummary } from "../api";
import { atLeast, useAuth } from "../auth";
import { Dialog, Empty, ErrorText, Icon, timeAgo, useLoad } from "../components/ui";

export function Instances() {
  const { user } = useAuth();
  const navigate = useNavigate();
  const [search, setSearch] = useSearchParams();
  const workflow = search.get("workflow") ?? "";
  const [creating, setCreating] = useState(false);
  const workflows = useLoad(() => api.get<WorkflowSummary[]>("/workflows"), []);
  const { data, error, loading } = useLoad(
    () => api.get<Instance[]>(`/instances${workflow ? `?workflow_id=${workflow}` : ""}`), [workflow]);

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Instances</h1>
          <p>Saved ways to run a workflow: which version, parameter values, config overrides and secrets.</p>
        </div>
        {atLeast(user, "editor") && (
          <button className="primary" onClick={() => setCreating(true)}><Icon name="plus" /> New instance</button>
        )}
      </div>
      <div className="toolbar">
        <select value={workflow} aria-label="Workflow"
          onChange={(e) => setSearch(e.target.value ? { workflow: e.target.value } : {}, { replace: true })}>
          <option value="">All workflows</option>
          {workflows.data?.map((w) => <option key={w.id} value={w.id}>{w.title}</option>)}
        </select>
      </div>
      <ErrorText error={error} />
      {!loading && data?.length === 0 ? (
        <Empty title="No instances yet">
          <span>An instance keeps the settings of a workflow you run often, including the secrets its services need.</span>
        </Empty>
      ) : (
        <div className="panel" style={{ overflowX: "auto" }}>
          <table>
            <thead><tr><th>Instance</th><th>Workflow</th><th>Version</th><th>Status</th><th>Owner</th><th>Updated</th></tr></thead>
            <tbody>
              {data?.map((i) => {
                const errors = i.issues.filter((x) => x.level === "error").length;
                return (
                  <tr key={i.id} className="clickable" onClick={() => navigate(`/instances/${i.id}`)}>
                    <td>
                      <Link to={`/instances/${i.id}`} onClick={(e) => e.stopPropagation()}><strong>{i.name}</strong></Link>
                      {i.description && <div className="small-text muted">{i.description}</div>}
                    </td>
                    <td>{i.workflow_title}</td>
                    <td>{i.version ? <span className="badge">v{i.version}</span> : <span className="badge accent">latest{i.resolved_version ? ` (v${i.resolved_version})` : ""}</span>}</td>
                    <td>{errors ? <span className="badge err">{errors} to fix</span> : <span className="badge ok">ready</span>}</td>
                    <td className="muted">{i.owner_email ?? "—"}</td>
                    <td className="muted">{timeAgo(i.updated_at)}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      {creating && <NewInstance workflows={workflows.data ?? []} initial={workflow} onClose={() => setCreating(false)} />}
    </div>
  );
}

export function NewInstance({ workflows, initial, onClose }: { workflows: WorkflowSummary[]; initial?: string; onClose: () => void }) {
  const navigate = useNavigate();
  const [workflowId, setWorkflowId] = useState(initial || workflows[0]?.id || "");
  const [name, setName] = useState("");
  const [error, setError] = useState<unknown>();
  const create = async () => {
    try {
      const inst = await api.post<Instance>(`/workflows/${workflowId}/instances`, { name: name.trim() });
      navigate(`/instances/${inst.id}`);
    } catch (e) {
      setError(e);
    }
  };
  return (
    <Dialog title="New instance" onClose={onClose}
      footer={<><button onClick={onClose}>Cancel</button>
        <button className="primary" onClick={create} disabled={!workflowId || !name.trim()}>Create</button></>}>
      <label className="field">
        <span className="field-label">Workflow</span>
        <select value={workflowId} onChange={(e) => setWorkflowId(e.target.value)}>
          {workflows.map((w) => <option key={w.id} value={w.id}>{w.title}</option>)}
        </select>
      </label>
      <label className="field">
        <span className="field-label">Name</span>
        <input autoFocus value={name} placeholder="production" onChange={(e) => setName(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && name.trim() && workflowId && create()} />
        <span className="field-help">Unique within the workflow, e.g. the customer or environment it is for.</span>
      </label>
      <ErrorText error={error} />
    </Dialog>
  );
}
