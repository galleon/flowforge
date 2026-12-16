// One approval request: what to decide, and the decision (or the controls to take it).
import { useState } from "react";
import { Link } from "react-router";
import { api, type Approval } from "../api";
import { approvalsChanged, timeLeft } from "../lib/approvals";
import { JsonInput } from "./SchemaForm";
import { ErrorText, Icon, JsonView, StatusBadge, timeAgo } from "./ui";

export function ApprovalCard({ approval, onChange, showRun = true }: {
  approval: Approval; onChange: (a: Approval) => void; showRun?: boolean;
}) {
  const a = approval;
  const [comment, setComment] = useState("");
  const [data, setData] = useState<unknown>(a.data);
  const [edited, setEdited] = useState(false);
  const [busy, setBusy] = useState<"approve" | "reject" | null>(null);
  const [error, setError] = useState<unknown>();
  const pending = a.status === "pending";
  const hasData = a.data !== null && a.data !== undefined;
  const isText = typeof a.data === "string"; // (a draft message, say: edited as text, not as a JSON string)

  const decide = async (approve: boolean) => {
    setBusy(approve ? "approve" : "reject");
    setError(undefined);
    try {
      const body: Record<string, unknown> = { approve, comment: comment.trim() || null };
      if (approve && a.editable && edited) body.data = data;
      onChange(await api.post<Approval>(`/approvals/${a.id}/decision`, body));
      approvalsChanged();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(null);
    }
  };

  const left = pending ? timeLeft(a.expires_at) : null;
  return (
    <article className={`panel approval ${a.status}`} aria-labelledby={`ap-${a.id}`}>
      <header className="approval-head">
        <h2 id={`ap-${a.id}`}>{a.title || "Approval"}</h2>
        <StatusBadge status={a.status} />
      </header>
      <p className="approval-meta small-text muted">
        {showRun && <><Link to={`/runs/${a.run_id}`}>{a.workflow_title}</Link>{a.instance_name && <> · {a.instance_name}</>} · </>}
        {a.kind === "tool" ? <>agent <code>{a.node_id}</code> → <code>{a.tool}</code></> : <>node <code>{a.node_id}</code></>}
        {a.item !== null && <> · item {a.item}</>}
        {a.requested_by && <> · run by {a.requested_by}</>} · {timeAgo(a.created_at)}
        {left && <> · <span title={a.expires_at ?? ""}><Icon name="clock" size={12} /> expires {left}</span></>}
      </p>
      {a.details && (a.kind === "tool"
        ? <blockquote className="approval-details agent-said"><span className="small-text muted">The agent said</span>{a.details}</blockquote>
        : <p className="approval-details">{a.details}</p>)}
      {hasData && (
        <div className="approval-data">
          <div className="field-label small-text">{a.kind === "tool" ? "Arguments" : isText ? "Text" : "Data"}
            {pending && a.editable && a.can_decide ? ` (you may edit ${isText ? "it" : "them"} before approving)` : ""}</div>
          {pending && a.editable && a.can_decide
            ? (isText
              ? <textarea aria-label="Text" className="approval-text" value={data as string}
                  rows={Math.min(18, Math.max(4, (data as string).split("\n").length + 1))}
                  onChange={(e) => { setData(e.target.value); setEdited(true); }} disabled={!!busy} />
              : <JsonInput value={data} rows={6} onChange={(v) => { setData(v); setEdited(true); }} />)
            : (() => {
              const shown = a.status === "approved" && a.editable ? a.result_data : a.data;
              return typeof shown === "string" ? <div className="approval-text shown">{shown}</div> : <JsonView value={shown} />;
            })()}
        </div>
      )}

      {pending && a.can_decide && (
        <div className="approval-actions">
          <textarea aria-label="Comment" rows={2} placeholder="Comment (optional): why, for the run's record" value={comment}
            onChange={(e) => setComment(e.target.value)} disabled={!!busy} />
          <div className="row">
            <button className="primary" onClick={() => decide(true)} disabled={!!busy}>
              <Icon name="check" /> {busy === "approve" ? "Approving…" : "Approve"}
            </button>
            <button className="danger" onClick={() => decide(false)} disabled={!!busy}>
              <Icon name="x" /> {busy === "reject" ? "Rejecting…" : "Reject"}
            </button>
          </div>
          <ErrorText error={error} />
        </div>
      )}
      {pending && !a.can_decide && (
        <p className="small-text muted">
          Waiting for {a.approvers.length ? a.approvers.join(", ") : "an editor or admin"}.
        </p>
      )}
      {!pending && (
        <p className="small-text">
          {a.status === "approved" && <>Approved by <strong>{a.decided_by}</strong></>}
          {a.status === "rejected" && <>Rejected by <strong>{a.decided_by}</strong></>}
          {a.status === "expired" && <>Expired{a.comment ? `: ${a.comment}` : " (counted as rejected)"}</>}
          {a.status === "cancelled" && <>Withdrawn: the run ended first</>}
          {a.decided_at && <span className="muted"> · {timeAgo(a.decided_at)}</span>}
          {a.comment && (a.status === "approved" || a.status === "rejected") && <span className="approval-comment">“{a.comment}”</span>}
        </p>
      )}
    </article>
  );
}
