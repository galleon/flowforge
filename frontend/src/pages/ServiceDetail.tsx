import { useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router";
import { api, readEvents, type JobStatus, type Service, type StreamEvent, type TestResult } from "../api";
import { atLeast, canEdit, useAuth } from "../auth";
import { JsonInput, SchemaForm, SchemaTable } from "../components/SchemaForm";
import { OutputFiles } from "../components/Files";
import { ErrorText, HealthDot, Icon, JsonView, ModeBadge, timeAgo, useLoad, useToast } from "../components/ui";
import { defaultValue } from "../lib/schema";

export function ServiceDetail() {
  const { id } = useParams();
  const { user } = useAuth();
  const navigate = useNavigate();
  const toast = useToast();
  const { data: s, error, setData } = useLoad(() => api.get<Service>(`/services/${id}`), [id]);
  const [busy, setBusy] = useState("");

  if (error) return <div className="page"><ErrorText error={error} /></div>;
  if (!s) return null;
  const editable = canEdit(user, s.owner_id);

  const act = async (what: string, fn: () => Promise<void>) => {
    setBusy(what);
    try {
      await fn();
    } catch (e) {
      toast((e as Error).message, "error");
    } finally {
      setBusy("");
    }
  };

  return (
    <div className="page">
      <div className="crumb"><Link to="/services">Services</Link> /</div>
      <div className="page-head">
        <div>
          <div className="row">
            <h1>{s.title}</h1>
            <ModeBadge mode={s.mode} />
          </div>
          <p><code>{s.name}@{s.version}</code> · {s.adapter} · owner {s.owner_email ?? "—"}</p>
        </div>
        <div className="row wrap">
          <span className="row small-text muted" title={s.last_checked_at ?? ""}>
            <HealthDot health={s.last_health} /> {s.last_health ?? "unknown"} · {timeAgo(s.last_checked_at)}
          </span>
          <button disabled={!!busy} onClick={() => act("health", async () => {
            const r = await api.post<{ status: string; checked_at: string }>(`/services/${s.id}/health`);
            setData({ ...s, last_health: r.status, last_checked_at: r.checked_at });
          })}><Icon name="heart" /> {busy === "health" ? "Checking…" : "Check health"}</button>
          {editable && (
            <>
              <button disabled={!!busy} onClick={() => act("refresh", async () => {
                setData(await api.post<Service>(`/services/${s.id}/refresh`));
                toast("Manifest refreshed");
              })}><Icon name="refresh" /> Refresh manifest</button>
              <button className="danger" disabled={!!busy} onClick={() => confirm(`Delete ${s.name}@${s.version}?`) && act("delete", async () => {
                await api.del(`/services/${s.id}`);
                toast("Service deleted");
                navigate("/services");
              })}><Icon name="trash" /> Delete</button>
            </>
          )}
        </div>
      </div>
      {s.description && <p style={{ marginBottom: 20, maxWidth: 760 }}>{s.description}</p>}
      <CacheInfo serviceId={s.id} canClear={atLeast(user, "editor")} />

      <div className="two-col">
        <div className="stack">
          <div className="panel">
            <div className="panel-head"><h3>Inputs</h3></div>
            <SchemaTable schema={s.manifest.input_schema} />
          </div>
          <div className="panel">
            <div className="panel-head"><h3>Outputs</h3></div>
            <SchemaTable schema={s.manifest.output_schema} />
          </div>
          <div className="panel">
            <div className="panel-head"><h3>Config</h3></div>
            <SchemaTable schema={s.manifest.config_schema} />
          </div>
          <details className="panel">
            <summary className="panel-head" style={{ cursor: "pointer" }}><h3>Raw manifest & adapter</h3></summary>
            <div className="panel-body stack">
              <JsonView value={s.manifest} />
              <JsonView value={{ adapter: s.adapter, adapter_config: s.adapter_config, has_auth_token: s.has_auth_token }} />
            </div>
          </details>
        </div>
        {atLeast(user, "editor") ? (
          <TestConsole service={s} />
        ) : (
          <div className="panel panel-body muted">Viewers can browse services; testing them needs the editor role.</div>
        )}
      </div>
    </div>
  );
}

// --------------------------------------------------------------------- test console
interface Run {
  result?: TestResult;
  job?: Partial<JobStatus>;
  events: StreamEvent[];
  error?: unknown;
  done: boolean;
}

function TestConsole({ service: s }: { service: Service }) {
  const [inputs, setInputs] = useState<any>(() => defaultValue(s.manifest.input_schema) ?? {});
  const [config, setConfig] = useState<any>(() => defaultValue(s.manifest.config_schema) ?? {});
  const [raw, setRaw] = useState(false);
  const [run, setRun] = useState<Run | null>(null);
  const abort = useRef<AbortController | null>(null);
  useEffect(() => () => abort.current?.abort(), []);

  const follow = async (jobId: string, ctl: AbortController) => {
    const update = (patch: Partial<Run>) => setRun((r) => (r ? { ...r, ...patch } : r));
    const base = `/services/${s.id}/jobs/${jobId}`;
    try {
      // Stream services (and async ones that offer it) push events; otherwise poll.
      let streamed = false;
      try {
        await readEvents(`${base}/stream`, (ev) => {
          streamed = true;
          setRun((r) => {
            if (!r) return r;
            const job = { ...r.job };
            if (ev.event === "progress") Object.assign(job, { status: "running", progress: ev.data.progress, message: ev.data.message });
            if (ev.event === "result") Object.assign(job, { status: "succeeded", outputs: ev.data.outputs, progress: 1 });
            if (ev.event === "error") Object.assign(job, { status: "failed", error: ev.data.error });
            if (ev.event === "cancelled") Object.assign(job, { status: "cancelled" });
            if (ev.event === "data" && job.status === "queued") job.status = "running";
            return { ...r, job, events: [...r.events.slice(-499), ev] };
          });
        }, ctl.signal);
      } catch (e) {
        if (s.mode === "stream") throw e;
      }
      if (!streamed && !ctl.signal.aborted) {
        for (;;) {
          const st = await api.get<JobStatus>(base);
          update({ job: st });
          if (["succeeded", "failed", "cancelled"].includes(st.status) || ctl.signal.aborted) break;
          await new Promise((r) => setTimeout(r, 1000));
        }
      }
    } catch (e) {
      update({ error: e });
    } finally {
      update({ done: true });
    }
  };

  const start = async () => {
    abort.current?.abort();
    const ctl = new AbortController();
    abort.current = ctl;
    setRun({ events: [], done: false });
    try {
      const result = await api.post<TestResult>(`/services/${s.id}/test`, { inputs, config });
      if (result.job_id) {
        setRun({ result, job: { job_id: result.job_id, status: result.status }, events: [], done: false });
        await follow(result.job_id, ctl);
      } else {
        setRun({ result, events: [], done: true });
      }
    } catch (e) {
      setRun({ error: e, events: [], done: true });
    }
  };

  const cancel = async () => {
    const id = run?.job?.job_id;
    if (id) await api.post(`/services/${s.id}/jobs/${id}/cancel`).catch(() => {});
  };

  const running = run && !run.done;
  const status = run?.job?.status ?? run?.result?.status;
  const outputs = run?.job?.outputs ?? run?.result?.outputs;
  const dataEvents = run?.events.filter((e) => e.event === "data") ?? [];

  return (
    <div className="panel" style={{ position: "sticky", top: 16 }}>
      <div className="panel-head">
        <h3>Test console</h3>
        <span className="spacer" />
        <label className="row small-text muted"><input type="checkbox" checked={raw} onChange={(e) => setRaw(e.target.checked)} /> JSON</label>
      </div>
      <div className="panel-body stack">
        <div className="stack tight">
          <strong className="small-text">Inputs</strong>
          {raw ? <JsonInput value={inputs} onChange={(v) => setInputs(v ?? {})} rows={6} />
            : <SchemaForm schema={s.manifest.input_schema} value={inputs} onChange={setInputs} />}
        </div>
        {s.manifest.config_schema && (
          <div className="stack tight">
            <strong className="small-text">Config</strong>
            {raw ? <JsonInput value={config} onChange={(v) => setConfig(v ?? {})} rows={4} />
              : <SchemaForm schema={s.manifest.config_schema} value={config} onChange={setConfig} />}
          </div>
        )}
        <div className="row">
          <button className="primary" onClick={start} disabled={!!running}><Icon name="play" /> {running ? "Running…" : "Run"}</button>
          {running && run?.job?.job_id && <button onClick={cancel}><Icon name="stop" /> Cancel</button>}
          <span className="spacer" />
          {status && <span className={`badge ${status === "succeeded" ? "ok" : status === "failed" ? "err" : status === "cancelled" ? "warn" : "accent"}`}>{status}</span>}
          {run?.result && !run.result.job_id && <span className="faint small-text">{run.result.duration_ms} ms</span>}
        </div>
        {run?.job && run.job.progress != null && (
          <div className="stack tight">
            <div className="progress"><div style={{ width: `${Math.round((run.job.progress ?? 0) * 100)}%` }} /></div>
            {run.job.message && <span className="small-text muted">{run.job.message}</span>}
          </div>
        )}
        <ErrorText error={run?.error} />
        {run?.job?.error && <JsonView value={run.job.error} />}
        {run?.result?.output_warnings?.length ? (
          <div className="issue warning"><Icon name="alert" /> Outputs do not match the schema: {run.result.output_warnings.join("; ")}</div>
        ) : null}
        {outputs && (
          <div className="stack tight">
            <strong className="small-text">Outputs</strong>
            <JsonView value={outputs} />
          </div>
        )}
        {outputs && <OutputFiles outputs={outputs} />}
        {run && run.events.length > 0 && (
          <div className="stack tight">
            <strong className="small-text">Events <span className="faint">({dataEvents.length} data)</span></strong>
            <EventLog events={run.events} />
          </div>
        )}
      </div>
    </div>
  );
}

function EventLog({ events }: { events: StreamEvent[] }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    ref.current?.scrollTo({ top: ref.current.scrollHeight });
  }, [events.length]);
  return (
    <div className="event-log" ref={ref}>
      {events.map((e, i) => (
        <div key={i} className={`ev ev-${e.event}`}>
          <span className="ev-name">{e.event}</span>
          <span>{e.event === "log" ? e.data.message : e.event === "data" ? JSON.stringify(e.data.data) : JSON.stringify(e.data)}</span>
        </div>
      ))}
    </div>
  );
}

/** Cached outputs of this service (nodes with "Reuse earlier results"); shown once there are some. */
function CacheInfo({ serviceId, canClear }: { serviceId: string; canClear: boolean }) {
  const toast = useToast();
  const { data, reload } = useLoad(() => api.get<{ entries: number; hits: number; last_hit_at: string | null }>(`/services/${serviceId}/cache`), [serviceId]);
  if (!data?.entries) return null;
  return (
    <div className="row small-text muted" style={{ marginBottom: 16 }}>
      <Icon name="refresh" size={14} />
      <span>Cache: {data.entries} result{data.entries > 1 ? "s" : ""}, reused {data.hits} time{data.hits === 1 ? "" : "s"}{data.last_hit_at ? `, last ${timeAgo(data.last_hit_at)}` : ""}</span>
      {canClear && (
        <button className="ghost small" onClick={async () => {
          try {
            await api.del(`/services/${serviceId}/cache`);
            toast("Cache cleared");
            reload();
          } catch (e) {
            toast((e as Error).message, "error");
          }
        }}>Clear</button>
      )}
    </div>
  );
}
