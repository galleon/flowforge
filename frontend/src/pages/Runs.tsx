import { useEffect } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { api, TERMINAL, type RunSummary, type WorkflowSummary } from "../api";
import { atLeast, useAuth } from "../auth";
import { duration, Empty, ErrorText, Icon, StatusBadge, timeAgo, UsageText, useLoad } from "../components/ui";

export function Runs() {
  const navigate = useNavigate();
  const [search, setSearch] = useSearchParams();
  const workflow = search.get("workflow") ?? "";
  const status = search.get("status") ?? "";
  const { user } = useAuth();
  const admin = atLeast(user, "admin");
  const mine = admin && search.get("by") === "me";
  const workflows = useLoad(() => api.get<WorkflowSummary[]>("/workflows"), []);
  const { data, error, loading, reload } = useLoad(
    () => api.get<RunSummary[]>(`/runs?${new URLSearchParams({ ...(workflow && { workflow_id: workflow }), ...(status && { status }), ...(mine && { mine: "true" }), limit: "100" })}`),
    [workflow, status, mine],
  );

  // Refresh while something is still running.
  const active = data?.some((r) => !TERMINAL.includes(r.status));
  useEffect(() => {
    if (!active) return;
    const t = setInterval(reload, 2000);
    return () => clearInterval(t);
  }, [active, reload]);

  const set = (k: string, v: string) => {
    const next = new URLSearchParams(search);
    if (v) next.set(k, v);
    else next.delete(k);
    setSearch(next, { replace: true });
  };

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Runs</h1>
          <p>Executions of published workflow versions. Start one from a workflow's editor.{" "}
            {admin ? "As an admin, you see every run." : "You see the runs you started, the runs of your instances and the ones you are asked to approve."}</p>
        </div>
      </div>
      <div className="toolbar">
        <select value={workflow} onChange={(e) => set("workflow", e.target.value)} aria-label="Workflow">
          <option value="">All workflows</option>
          {workflows.data?.map((w) => <option key={w.id} value={w.id}>{w.title}</option>)}
        </select>
        <select value={status} onChange={(e) => set("status", e.target.value)} aria-label="Status">
          <option value="">Any status</option>
          {["queued", "running", "succeeded", "failed", "cancelled"].map((s) => <option key={s} value={s}>{s}</option>)}
        </select>
        {admin && (
          <select value={mine ? "me" : ""} onChange={(e) => set("by", e.target.value)} aria-label="Started by">
            <option value="">Started by anyone</option>
            <option value="me">Started by me</option>
          </select>
        )}
      </div>
      <ErrorText error={error} />
      {!loading && data?.length === 0 ? (
        <Empty title="No runs yet"><span>Publish a workflow, then use <strong>Run</strong> in its editor.</span></Empty>
      ) : (
        <div className="panel" style={{ overflowX: "auto" }}>
          <table>
            <thead><tr><th>Workflow</th><th>Instance</th><th>Status</th><th>Started</th><th>Duration</th><th>Model usage</th><th>By</th></tr></thead>
            <tbody>
              {data?.map((r) => (
                <tr key={r.id} className="clickable" onClick={() => navigate(`/runs/${r.id}`)}>
                  <td>
                    <Link to={`/runs/${r.id}`} onClick={(e) => e.stopPropagation()}><strong>{r.workflow_title}</strong></Link>{" "}
                    <span className="badge">v{r.version}</span>
                  </td>
                  <td>{r.instance_name ? <Link to={`/instances/${r.instance_id}`} onClick={(e) => e.stopPropagation()}>{r.instance_name}</Link> : <span className="faint">—</span>}</td>
                  <td><StatusBadge status={r.status} />{r.schedule_id && <span className="faint" title="Started by a schedule"> <Icon name="clock" size={12} /></span>}</td>
                  <td className="muted" title={r.created_at}>{timeAgo(r.created_at)}</td>
                  <td className="muted">{duration(r.started_at, r.finished_at)}</td>
                  <td className="muted"><UsageText usage={r.usage} /></td>
                  <td className="muted">{r.created_by_email ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
