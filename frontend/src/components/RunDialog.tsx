import { useEffect, useState } from "react";
import { useNavigate } from "react-router";
import { api, type Instance, type Run, type Version, type VersionSummary } from "../api";
import { defaultValue, properties } from "../lib/schema";
import { JsonInput, SchemaForm } from "./SchemaForm";
import { Dialog, ErrorText, Icon } from "./ui";

/**
 * Start a run: either with an instance's settings (version, parameters, config, secrets) or with
 * the workflow's own settings and a version of your choice. Opens the run page.
 */
export function RunDialog({ workflowId, latest, instance: preset, onClose }: {
  workflowId: string; latest: number; instance?: Instance; onClose: () => void;
}) {
  const navigate = useNavigate();
  const [versions, setVersions] = useState<VersionSummary[]>([]);
  const [instances, setInstances] = useState<Instance[]>(preset ? [preset] : []);
  const [instanceId, setInstanceId] = useState(preset?.id ?? "");
  const instance = instances.find((i) => i.id === instanceId);
  const [chosenVersion, setVersion] = useState(latest);
  const version = instance?.resolved_version ?? chosenVersion;
  const [graph, setGraph] = useState<Version["graph"] | null>(null);
  const [params, setParams] = useState<any>({});
  const [raw, setRaw] = useState(false);
  const [error, setError] = useState<unknown>();
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api.get<VersionSummary[]>(`/workflows/${workflowId}/versions`).then(setVersions).catch(setError);
    if (!preset) api.get<Instance[]>(`/instances?workflow_id=${workflowId}`).then(setInstances).catch(() => {});
  }, [workflowId, preset]);
  useEffect(() => {
    setGraph(null);
    api.get<Version>(`/workflows/${workflowId}/versions/${version}`).then((v) => {
      setGraph(v.graph);
      setParams({ ...(defaultValue(v.graph.params_schema) ?? {}), ...(instance?.params ?? {}) });
    }).catch(setError);
  }, [workflowId, version, instance]);

  const start = async () => {
    setBusy(true);
    setError(undefined);
    try {
      const run = instance
        ? await api.post<Run>(`/instances/${instance.id}/runs`, { params })
        : await api.post<Run>(`/workflows/${workflowId}/runs`, { version, params });
      navigate(`/runs/${run.id}`);
    } catch (e) {
      setError(e);
      setBusy(false);
    }
  };

  const hasParams = properties(graph?.params_schema).length > 0;
  const blocking = instance?.issues.filter((i) => i.level === "error" && i.field !== "params") ?? [];
  return (
    <Dialog title={instance ? `Run ${instance.name}` : "Run workflow"} onClose={onClose}
      footer={<>
        <button onClick={onClose}>Cancel</button>
        <button className="primary" onClick={start} disabled={busy || !graph || blocking.length > 0}>
          <Icon name="play" /> {busy ? "Starting…" : "Start run"}
        </button>
      </>}>
      {!preset && instances.length > 0 && (
        <label className="field">
          <span className="field-label">Settings</span>
          <select value={instanceId} onChange={(e) => setInstanceId(e.target.value)}>
            <option value="">The workflow's own (no secrets)</option>
            {instances.map((i) => <option key={i.id} value={i.id}>Instance: {i.name}</option>)}
          </select>
          <span className="field-help">An instance brings its saved parameters, config overrides and secrets.</span>
        </label>
      )}
      <label className="field">
        <span className="field-label">Version</span>
        <select value={version} disabled={!!instance} onChange={(e) => setVersion(Number(e.target.value))}>
          {(versions.length ? versions : [{ version, comment: "" } as VersionSummary]).map((v) => (
            <option key={v.version} value={v.version}>v{v.version}{v.version === latest ? " (latest)" : ""}{v.comment ? ` · ${v.comment}` : ""}</option>
          ))}
        </select>
        {instance && <span className="field-help">Set by the instance ({instance.version ? `pinned to v${instance.version}` : "follows the latest"}).</span>}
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
      {blocking.map((i, k) => (
        <div key={k} className="issue error"><Icon name="alert" size={14} /><span>{i.node_id ? <strong>{i.node_id}: </strong> : null}{i.message}</span></div>
      ))}
      <ErrorText error={error} />
    </Dialog>
  );
}
