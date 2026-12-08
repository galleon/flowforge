import { useState } from "react";
import { Link } from "react-router";
import { api, type Overlap, type Schedule } from "../api";
import { ErrorText, Icon, StatusBadge, timeAgo, useLoad, useToast } from "./ui";

const PRESETS: [string, string][] = [
  ["Every hour", "0 * * * *"],
  ["Every day at 06:00", "0 6 * * *"],
  ["Weekdays at 09:00", "0 9 * * 1-5"],
  ["Mondays at 08:00", "0 8 * * 1"],
  ["First day of the month, 07:00", "0 7 1 * *"],
];
const OVERLAP: Record<Overlap, string> = {
  skip: "Skip it",
  buffer_one: "Run it once the previous run ends",
  allow_all: "Run it anyway",
};

function when(iso: string): string {
  const d = new Date(iso);
  const mins = Math.round((d.getTime() - Date.now()) / 60000);
  const rel = mins < 60 ? `in ${mins} min` : mins < 48 * 60 ? `in ${Math.round(mins / 60)} h` : `in ${Math.round(mins / 1440)} days`;
  return `${d.toLocaleString([], { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" })} (${rel})`;
}

/** The schedules of an instance: list, add, pause, run now, delete. */
export function Schedules({ instanceId, canAdd, blocked }: { instanceId: string; canAdd: boolean; blocked: string | null }) {
  const toast = useToast();
  const { data, error, reload } = useLoad(() => api.get<Schedule[]>(`/schedules?instance_id=${instanceId}`), [instanceId]);
  const localTz = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  const [adding, setAdding] = useState(false);
  const [cron, setCron] = useState(PRESETS[1][1]);
  const [tz, setTz] = useState(localTz);
  const [overlap, setOverlap] = useState<Overlap>("skip");
  const [addError, setAddError] = useState<unknown>();

  const act = async (fn: () => Promise<unknown>, done: string) => {
    try {
      await fn();
      toast(done);
      reload();
    } catch (e) {
      toast((e as Error).message, "error");
    }
  };
  const add = async () => {
    setAddError(undefined);
    try {
      await api.post(`/instances/${instanceId}/schedules`, { cron, timezone: tz, overlap });
      setAdding(false);
      reload();
      toast("Schedule added");
    } catch (e) {
      setAddError(e);
    }
  };

  return (
    <section className="panel pad stack">
      <div className="row">
        <h2>Schedules</h2>
        <span className="spacer" />
        {canAdd && !adding && <button className="small" onClick={() => setAdding(true)}><Icon name="plus" size={13} /> Add schedule</button>}
      </div>
      <ErrorText error={error} />
      {blocked && data && data.length > 0 && (
        <div className="issue warning"><Icon name="alert" size={14} /><span>Scheduled runs will fail until this is fixed: {blocked}</span></div>
      )}
      {data?.length === 0 && !adding && <p className="muted small-text">Not scheduled. Add a schedule to run this instance automatically.</p>}
      {data?.map((s) => (
        <div key={s.id} className="schedule">
          <div className="row wrap">
            <Icon name="clock" size={15} />
            <code>{s.cron}</code>
            <span className="muted small-text">{s.timezone}</span>
            {s.paused && <span className="badge warn">paused</span>}
            <span className="spacer" />
            {s.can_edit && (
              <button className="ghost small" onClick={() => act(() => api.put(`/schedules/${s.id}`, { paused: !s.paused }), s.paused ? "Resumed" : "Paused")}>
                {s.paused ? "Resume" : "Pause"}
              </button>
            )}
            {canAdd && (
              <button className="ghost small" onClick={() => act(() => api.post(`/schedules/${s.id}/trigger`), "Run started: see Recent runs")}>
                <Icon name="play" size={13} /> Run now
              </button>
            )}
            {s.can_edit && (
              <button className="ghost small danger" title="Delete schedule" aria-label="Delete schedule"
                onClick={() => act(() => api.del(`/schedules/${s.id}`), "Schedule deleted")}><Icon name="trash" size={13} /></button>
            )}
          </div>
          <dl className="kv">
            <dt>Next</dt>
            <dd>{s.paused ? "—" : s.next_runs.length ? <span title={s.next_runs.map(when).join("\n")}>{when(s.next_runs[0])}</span>
              : s.engine_error ? <span className="error-text">engine unreachable</span> : "—"}</dd>
            <dt>Last</dt>
            <dd>{s.last_run ? <><StatusBadge status={s.last_run.status} /> <Link to={`/runs/${s.last_run.id}`}>{timeAgo(s.last_run.created_at)}</Link></> : "never"}</dd>
            <dt>If still running</dt><dd>{OVERLAP[s.overlap as Overlap] ?? s.overlap}</dd>
          </dl>
        </div>
      ))}
      {adding && (
        <div className="schedule stack tight">
          <div className="two-col">
            <label className="field">
              <span className="field-label">When</span>
              <select value={PRESETS.some(([, c]) => c === cron) ? cron : ""} onChange={(e) => e.target.value && setCron(e.target.value)}>
                {PRESETS.map(([label, c]) => <option key={c} value={c}>{label}</option>)}
                <option value="">Custom…</option>
              </select>
            </label>
            <label className="field">
              <span className="field-label">Cron expression</span>
              <input className="code-input" value={cron} onChange={(e) => setCron(e.target.value)} placeholder="minute hour day month weekday" />
            </label>
          </div>
          <div className="two-col">
            <label className="field">
              <span className="field-label">Time zone</span>
              <input value={tz} onChange={(e) => setTz(e.target.value)} placeholder="Europe/Paris" />
            </label>
            <label className="field">
              <span className="field-label">If the previous run is still going</span>
              <select value={overlap} onChange={(e) => setOverlap(e.target.value as Overlap)}>
                {Object.entries(OVERLAP).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
              </select>
            </label>
          </div>
          <p className="field-help">Five fields: minute, hour, day of month, month, day of week (<code>0 9 * * 1-5</code>: 09:00 on weekdays), or <code>@hourly</code>, <code>@daily</code>, <code>@weekly</code>.</p>
          <ErrorText error={addError} />
          <div className="row">
            <button onClick={() => { setAdding(false); setAddError(undefined); }}>Cancel</button>
            <button className="primary" onClick={add} disabled={!cron.trim() || !tz.trim()}>Add schedule</button>
          </div>
        </div>
      )}
    </section>
  );
}
