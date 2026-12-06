import { useState } from "react";
import { Link, useNavigate } from "react-router";
import { api, type AdapterKind, type Service, type ServiceSummary } from "../api";
import { atLeast, useAuth } from "../auth";
import { JsonInput, SchemaForm } from "../components/SchemaForm";
import { Dialog, Empty, ErrorText, HealthDot, Icon, ModeBadge, useLoad, useToast } from "../components/ui";
import { defaultValue } from "../lib/schema";

export function Services() {
  const { user } = useAuth();
  const [q, setQ] = useState("");
  const [mode, setMode] = useState("");
  const [registering, setRegistering] = useState(false);
  const { data, error, loading, reload } = useLoad(
    () => api.get<ServiceSummary[]>(`/services?${new URLSearchParams({ ...(q && { q }), ...(mode && { mode }) })}`),
    [q, mode],
  );

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Services</h1>
          <p>Everything a workflow node can call, each behind the same typed contract.</p>
        </div>
        {atLeast(user, "editor") && (
          <button className="primary" onClick={() => setRegistering(true)}>
            <Icon name="plus" /> Register service
          </button>
        )}
      </div>
      <div className="toolbar">
        <input type="search" placeholder="Search name, title, description…" value={q} onChange={(e) => setQ(e.target.value)} aria-label="Search services" />
        <select value={mode} onChange={(e) => setMode(e.target.value)} aria-label="Mode">
          <option value="">All modes</option>
          <option value="sync">sync</option>
          <option value="async">async</option>
          <option value="stream">stream</option>
        </select>
      </div>
      <ErrorText error={error} />
      {!loading && data?.length === 0 ? (
        <Empty title={q || mode ? "No service matches" : "No services yet"}>
          {!q && !mode && <span>Register one from its URL: SDK services describe themselves.</span>}
        </Empty>
      ) : (
        <div className="grid-cards">
          {data?.map((s) => (
            <Link key={s.id} to={`/services/${s.id}`} className="panel card">
              <div className="card-title">
                <HealthDot health={s.last_health} />
                <span style={{ flex: 1, minWidth: 0, overflow: "hidden", textOverflow: "ellipsis" }}>{s.title}</span>
                <ModeBadge mode={s.mode} />
              </div>
              <code className="faint">{s.name}@{s.version}</code>
              <p className="card-desc">{s.description || "No description."}</p>
              <div className="row wrap">
                <span className="badge">{s.adapter}</span>
                {s.tags.map((t) => <span key={t} className="tag">{t}</span>)}
              </div>
            </Link>
          ))}
        </div>
      )}
      {registering && <RegisterDialog onClose={() => setRegistering(false)} onDone={reload} />}
    </div>
  );
}

function RegisterDialog({ onClose, onDone }: { onClose: () => void; onDone: () => void }) {
  const navigate = useNavigate();
  const toast = useToast();
  const [tab, setTab] = useState<"url" | "adapter">("url");
  const [baseUrl, setBaseUrl] = useState("http://");
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const adapters = useLoad(() => api.get<AdapterKind[]>("/services/adapters"), []);
  const [kind, setKind] = useState("native");
  const [config, setConfig] = useState<any>({});
  const [manifest, setManifest] = useState<any>(undefined);
  const adapter = adapters.data?.find((a) => a.kind === kind);

  const submit = async () => {
    setBusy(true);
    setError(undefined);
    try {
      const s =
        tab === "url"
          ? await api.post<Service>("/services/import", { base_url: baseUrl.trim(), auth_token: token || null })
          : await api.post<Service>("/services", { adapter: kind, adapter_config: config, auth_token: token || null, manifest: manifest ?? null });
      toast(`Registered ${s.name}@${s.version}`);
      onDone();
      navigate(`/services/${s.id}`);
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog title="Register a service" onClose={onClose}
      footer={<>
        <button onClick={onClose}>Cancel</button>
        <button className="primary" onClick={submit} disabled={busy}>{busy ? "Contacting service…" : "Register"}</button>
      </>}>
      <div className="tabs">
        <button className={`tab ${tab === "url" ? "active" : ""}`} onClick={() => setTab("url")}>From URL</button>
        <button className={`tab ${tab === "adapter" ? "active" : ""}`} onClick={() => setTab("adapter")}>With an adapter</button>
      </div>
      {tab === "url" ? (
        <>
          <p className="muted small-text">For services built with the SDK (or anything that implements the contract): the manifest is read from <code>GET /describe</code>.</p>
          <label className="field">
            <span className="field-label">Base URL</span>
            <input value={baseUrl} onChange={(e) => setBaseUrl(e.target.value)} placeholder="http://text-stats:8000" autoFocus />
            <span className="field-help">As reachable from the API server (inside Docker Compose: the service name).</span>
          </label>
        </>
      ) : (
        <>
          <label className="field">
            <span className="field-label">Adapter</span>
            <select value={kind} onChange={(e) => { setKind(e.target.value); setConfig(defaultValue(adapters.data?.find((a) => a.kind === e.target.value)?.config_schema) ?? {}); }}>
              {adapters.data?.map((a) => <option key={a.kind} value={a.kind}>{a.kind}</option>)}
            </select>
          </label>
          {adapter && <SchemaForm schema={adapter.config_schema} value={config} onChange={setConfig} />}
          <label className="field">
            <span className="field-label">Manifest (optional JSON)</span>
            <JsonInput value={manifest} onChange={setManifest} rows={5} />
            <span className="field-help">Leave empty for native services: it is fetched from the service.</span>
          </label>
        </>
      )}
      <label className="field">
        <span className="field-label">Bearer token (optional)</span>
        <input type="password" value={token} onChange={(e) => setToken(e.target.value)} autoComplete="off" />
        <span className="field-help">Sent on every call to the service. Stored encrypted, never shown again.</span>
      </label>
      <ErrorText error={error} />
    </Dialog>
  );
}
