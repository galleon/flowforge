import { useState } from "react";
import { useNavigate } from "react-router";
import { api, type Workflow, type WorkflowSummary } from "../api";
import { atLeast, useAuth } from "../auth";
import { Dialog, Empty, ErrorText, Icon, timeAgo, useLoad } from "../components/ui";

export function Workflows() {
  const { user } = useAuth();
  const navigate = useNavigate();
  const [q, setQ] = useState("");
  const [creating, setCreating] = useState(false);
  const { data, error, loading } = useLoad(() => api.get<WorkflowSummary[]>(`/workflows${q ? `?q=${encodeURIComponent(q)}` : ""}`), [q]);

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Workflows</h1>
          <p>Graphs of services. Edit a draft, publish immutable versions.</p>
        </div>
        {atLeast(user, "editor") && (
          <button className="primary" onClick={() => setCreating(true)}><Icon name="plus" /> New workflow</button>
        )}
      </div>
      <div className="toolbar">
        <input type="search" placeholder="Search workflows…" value={q} onChange={(e) => setQ(e.target.value)} aria-label="Search workflows" />
      </div>
      <ErrorText error={error} />
      {!loading && data?.length === 0 ? (
        <Empty title={q ? "No workflow matches" : "No workflows yet"}>
          {!q && atLeast(user, "editor") && <button className="primary" onClick={() => setCreating(true)}>Create the first one</button>}
        </Empty>
      ) : (
        <div className="panel" style={{ overflowX: "auto" }}>
          <table>
            <thead>
              <tr><th>Workflow</th><th>Nodes</th><th>Published</th><th>Owner</th><th>Updated</th></tr>
            </thead>
            <tbody>
              {data?.map((w) => (
                <tr key={w.id} className="clickable" onClick={() => navigate(`/workflows/${w.id}`)}>
                  <td>
                    <strong>{w.title}</strong> <code className="faint">{w.name}</code>
                    {w.description && <div className="muted small-text">{w.description}</div>}
                  </td>
                  <td>{w.node_count}</td>
                  <td>{w.latest_version ? <span className="badge ok">v{w.latest_version}</span> : <span className="badge">draft only</span>}</td>
                  <td className="muted">{w.owner_email ?? "—"}</td>
                  <td className="muted">{timeAgo(w.updated_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {creating && <CreateDialog onClose={() => setCreating(false)} />}
    </div>
  );
}

function CreateDialog({ onClose }: { onClose: () => void }) {
  const navigate = useNavigate();
  const [title, setTitle] = useState("");
  const [name, setName] = useState("");
  const [touched, setTouched] = useState(false);
  const [description, setDescription] = useState("");
  const [error, setError] = useState<unknown>();
  const slug = (t: string) => t.toLowerCase().replace(/[^a-z0-9\-_.]+/g, "-").replace(/^-+|-+$/g, "");
  const effectiveName = touched ? name : slug(title);

  const submit = async () => {
    try {
      const w = await api.post<Workflow>("/workflows", { name: effectiveName, title: title || effectiveName, description });
      navigate(`/workflows/${w.id}`);
    } catch (e) {
      setError(e);
    }
  };

  return (
    <Dialog title="New workflow" onClose={onClose}
      footer={<><button onClick={onClose}>Cancel</button><button className="primary" onClick={submit} disabled={!effectiveName}>Create</button></>}>
      <label className="field">
        <span className="field-label">Title</span>
        <input value={title} onChange={(e) => setTitle(e.target.value)} autoFocus placeholder="Invoice extraction" />
      </label>
      <label className="field">
        <span className="field-label">Name</span>
        <input className="code-input" value={effectiveName} onChange={(e) => { setTouched(true); setName(e.target.value); }} />
        <span className="field-help">Unique slug: lower case, digits, <code>-_.</code></span>
      </label>
      <label className="field">
        <span className="field-label">Description</span>
        <textarea rows={2} value={description} onChange={(e) => setDescription(e.target.value)} />
      </label>
      <ErrorText error={error} />
    </Dialog>
  );
}
