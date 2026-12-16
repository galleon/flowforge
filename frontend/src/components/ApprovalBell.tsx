// The bell in the sidebar: how many requests wait for you, and a panel to decide them quickly.
// Requests whose data can be edited are opened in full (Review) rather than decided from the panel.
import { useEffect, useRef, useState } from "react";
import { Link, useLocation } from "react-router";
import { api, type Approval } from "../api";
import { approvalsChanged, timeLeft, usePending } from "../lib/approvals";
import { Icon, useToast } from "./ui";

export function ApprovalBell() {
  const { list } = usePending();
  const [open, setOpen] = useState(false);
  const wrap = useRef<HTMLDivElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const location = useLocation();

  useEffect(() => setOpen(false), [location.pathname]);
  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (wrap.current && !wrap.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setOpen(false);
        button.current?.focus();
      }
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const n = list.length;
  return (
    <div className="bell" ref={wrap}>
      <button ref={button} className={`ghost bell-button ${n ? "has" : ""}`} aria-expanded={open} aria-haspopup="dialog"
        aria-label={n ? `Approvals: ${n} waiting for you` : "Approvals: nothing waiting"} title="Approvals"
        onClick={() => setOpen((o) => !o)}>
        <Icon name="bell" size={18} />
        {n > 0 && <span className="bell-count" aria-hidden="true">{n > 99 ? "99+" : n}</span>}
      </button>
      {open && (
        <div className="bell-panel" role="dialog" aria-label="Approvals waiting for you">
          <div className="bell-head">
            <strong>Waiting for you</strong>
            <Link to="/approvals" className="small-text">All approvals</Link>
          </div>
          {n === 0 ? <p className="bell-empty muted small-text">Nothing to decide. Requests appear here when a run reaches an approval node.</p> : (
            <ul className="bell-list">
              {list.map((a) => <BellItem key={a.id} a={a} />)}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}

function BellItem({ a }: { a: Approval }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const left = timeLeft(a.expires_at);
  const quick = !a.editable; // editable data deserves the full view
  const decide = async (approve: boolean) => {
    setBusy(true);
    try {
      await api.post(`/approvals/${a.id}/decision`, { approve });
      toast(`${approve ? "Approved" : "Rejected"}: ${a.title}`);
      approvalsChanged();
    } catch (e) {
      toast((e as Error).message, "error");
      setBusy(false);
    }
  };
  return (
    <li className="bell-item">
      <Link to={`/approvals/${a.id}`} className="bell-title">{a.title}</Link>
      <span className="small-text muted">
        {a.workflow_title}{left && <> · expires {left}</>}
      </span>
      <div className="row tight">
        {quick ? (
          <>
            <button className="small primary" disabled={busy} onClick={() => decide(true)}><Icon name="check" size={13} /> Approve</button>
            <button className="small" disabled={busy} onClick={() => decide(false)}><Icon name="x" size={13} /> Reject</button>
            <Link to={`/approvals/${a.id}`} className="small-text bell-more">Details</Link>
          </>
        ) : (
          <Link to={`/approvals/${a.id}`} className="btn small primary">Review</Link>
        )}
      </div>
    </li>
  );
}
