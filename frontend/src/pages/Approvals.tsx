// Approvals: the requests approval nodes wait for. Pending ones first (yours, then the others), decided ones below.
import { useEffect } from "react";
import { Link, useParams, useSearchParams } from "react-router";
import { api, type Approval } from "../api";
import { ApprovalCard } from "../components/ApprovalCard";
import { Empty, ErrorText, StatusBadge, timeAgo, useLoad } from "../components/ui";

export function Approvals() {
  const { id } = useParams();
  return id ? <OneApproval id={id} /> : <ApprovalList />;
}

function ApprovalList() {
  const [search, setSearch] = useSearchParams();
  const tab = search.get("tab") === "decided" ? "decided" : "pending";
  const { data, error, loading, reload, setData } = useLoad(
    () => api.get<Approval[]>(`/approvals?status=${tab}&limit=${tab === "decided" ? 100 : 500}`), [tab]);
  useEffect(() => {
    if (tab !== "pending") return;
    const t = setInterval(reload, 15_000);
    return () => clearInterval(t);
  }, [tab, reload]);

  const replace = (a: Approval) => setData((list) => list?.map((x) => (x.id === a.id ? a : x)));
  const mine = (data ?? []).filter((a) => a.status !== "pending" || a.can_decide);
  const others = (data ?? []).filter((a) => a.status === "pending" && !a.can_decide);

  return (
    <div className="page approvals-page">
      <div className="page-head">
        <div>
          <h1>Approvals</h1>
          <p>Runs paused by an approval node, waiting for a person to decide. Approve or reject: the run goes on.</p>
        </div>
      </div>
      <div className="tabs" role="tablist">
        {(["pending", "decided"] as const).map((t) => (
          <button key={t} role="tab" aria-selected={tab === t} className={`tab ${tab === t ? "active" : ""}`}
            onClick={() => setSearch(t === "pending" ? {} : { tab: t }, { replace: true })}>
            {t === "pending" ? "Waiting" : "Decided"}
          </button>
        ))}
      </div>
      <ErrorText error={error} />
      {data && tab === "pending" && (
        <div className="stack approvals-list">
          {!data.length && <Empty title="Nothing to decide">Requests appear here when a run reaches an approval node.</Empty>}
          {mine.map((a) => <ApprovalCard key={a.id} approval={a} onChange={replace} />)}
          {others.length > 0 && (
            <>
              <h2 className="section-title">Waiting for someone else</h2>
              {others.map((a) => <ApprovalCard key={a.id} approval={a} onChange={replace} />)}
            </>
          )}
        </div>
      )}
      {data && tab === "decided" && (
        data.length ? (
          <div className="panel" style={{ overflowX: "auto" }}>
            <table>
              <thead><tr><th>Request</th><th>Workflow</th><th>Decision</th><th>By</th><th>When</th></tr></thead>
              <tbody>
                {data.map((a) => (
                  <tr key={a.id}>
                    <td><Link to={`/approvals/${a.id}`}>{a.title}</Link></td>
                    <td><Link to={`/runs/${a.run_id}`}>{a.workflow_title}</Link></td>
                    <td><StatusBadge status={a.status} /></td>
                    <td className="muted">{a.status === "expired" ? "expiry" : a.decided_by ?? "—"}</td>
                    <td className="muted">{timeAgo(a.decided_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : <Empty title="No decisions yet" />
      )}
      {loading && !data && <p className="muted">Loading…</p>}
    </div>
  );
}

function OneApproval({ id }: { id: string }) {
  const { data, error, setData } = useLoad(() => api.get<Approval>(`/approvals/${id}`), [id]);
  return (
    <div className="page approvals-page">
      <p className="crumb small-text"><Link to="/approvals">Approvals</Link></p>
      <ErrorText error={error} />
      {data && <ApprovalCard approval={data} onChange={setData} />}
    </div>
  );
}
