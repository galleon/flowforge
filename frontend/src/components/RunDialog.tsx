import { useEffect, useState } from "react";
import { useNavigate } from "react-router";
import { api, type Run, type Version, type VersionSummary } from "../api";
import { defaultValue, properties } from "../lib/schema";
import { JsonInput, SchemaForm } from "./SchemaForm";
import { Dialog, ErrorText, Icon } from "./ui";

/** Pick a published version, fill its run parameters, start a run and open it. */
export function RunDialog({ workflowId, latest, onClose }: { workflowId: string; latest: number; onClose: () => void }) {
  const navigate = useNavigate();
  const [versions, setVersions] = useState<VersionSummary[]>([]);
  const [version, setVersion] = useState(latest);
  const [graph, setGraph] = useState<Version["graph"] | null>(null);
  const [params, setParams] = useState<any>({});
  const [raw, setRaw] = useState(false);
  const [error, setError] = useState<unknown>();
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api.get<VersionSummary[]>(`/workflows/${workflowId}/versions`).then(setVersions).catch(setError);
  }, [workflowId]);
  useEffect(() => {
    setGraph(null);
    api.get<Version>(`/workflows/${workflowId}/versions/${version}`).then((v) => {
      setGraph(v.graph);
      setParams(defaultValue(v.graph.params_schema) ?? {});
    }).catch(setError);
  }, [workflowId, version]);

  const start = async () => {
    setBusy(true);
    setError(undefined);
    try {
      const run = await api.post<Run>(`/workflows/${workflowId}/runs`, { version, params });
      navigate(`/runs/${run.id}`);
    } catch (e) {
      setError(e);
      setBusy(false);
    }
  };

  const hasParams = properties(graph?.params_schema).length > 0;
  return (
    <Dialog title="Run workflow" onClose={onClose}
      footer={<>
        <button onClick={onClose}>Cancel</button>
        <button className="primary" onClick={start} disabled={busy || !graph}><Icon name="play" /> {busy ? "Starting…" : "Start run"}</button>
      </>}>
      <label className="field">
        <span className="field-label">Version</span>
        <select value={version} onChange={(e) => setVersion(Number(e.target.value))}>
          {(versions.length ? versions : [{ version: latest, comment: "" } as VersionSummary]).map((v) => (
            <option key={v.version} value={v.version}>v{v.version}{v.version === latest ? " (latest)" : ""}{v.comment ? ` · ${v.comment}` : ""}</option>
          ))}
        </select>
      </label>
      <div className="stack tight">
        <div className="row">
          <strong className="small-text">Parameters</strong>
          <span className="spacer" />
          {hasParams && <label className="row small-text muted"><input type="checkbox" checked={raw} onChange={(e) => setRaw(e.target.checked)} /> JSON</label>}
        </div>
        {!graph ? <span className="muted small-text">Loading…</span>
          : !hasParams ? <span className="muted small-text">This version takes no parameters.</span>
          : raw ? <JsonInput value={params} onChange={(v) => setParams(v ?? {})} rows={6} />
          : <SchemaForm schema={graph.params_schema} value={params} onChange={setParams} />}
      </div>
      <ErrorText error={error} />
    </Dialog>
  );
}
