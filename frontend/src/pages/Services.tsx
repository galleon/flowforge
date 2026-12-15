import { useState, type ReactNode } from "react";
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
  const [tab, setTab] = useState<RegisterTab>("url");
  const [baseUrl, setBaseUrl] = useState("http://");
  const [token, setToken] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const adapters = useLoad(() => api.get<AdapterKind[]>("/services/adapters"), []);
  const [kind, setKind] = useState("native");
  const [config, setConfig] = useState<any>({});
  const [manifest, setManifest] = useState<any>(undefined);
  const adapter = adapters.data?.find((a) => a.kind === kind);

  if (tab === "openapi") {
    return (
      <OpenAPIImport onClose={onClose} onDone={onDone}
        tabs={<Tabs tab={tab} setTab={setTab} />} />
    );
  }
  if (tab === "mcp") {
    return <McpImport onClose={onClose} onDone={onDone} tabs={<Tabs tab={tab} setTab={setTab} />} />;
  }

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
      <Tabs tab={tab} setTab={setTab} />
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

type RegisterTab = "url" | "openapi" | "mcp" | "adapter";

function Tabs({ tab, setTab }: { tab: RegisterTab; setTab: (t: RegisterTab) => void }) {
  const tabs: [RegisterTab, string][] = [["url", "From URL"], ["openapi", "From OpenAPI"], ["mcp", "From MCP server"], ["adapter", "With an adapter"]];
  return (
    <div className="tabs">
      {tabs.map(([t, label]) => (
        <button key={t} className={`tab ${tab === t ? "active" : ""}`} onClick={() => setTab(t)}>{label}</button>
      ))}
    </div>
  );
}

interface OpenAPIOperation {
  key: string;
  name: string;
  title: string;
  method: string;
  path: string;
  summary: string;
  supported: boolean;
  reason: string | null;
  registered: string | null;
  manifest: { version: string; config_schema?: unknown } | null;
}
interface OpenAPIPreview {
  title: string | null;
  version: string | null;
  base_url: string | null;
  prefix: string;
  operations: OpenAPIOperation[];
}

/** Import an OpenAPI 3 document: one `rest` service per chosen operation. */
function OpenAPIImport({ onClose, onDone, tabs }: { onClose: () => void; onDone: () => void; tabs: ReactNode }) {
  const navigate = useNavigate();
  const toast = useToast();
  const [url, setUrl] = useState("http://");
  const [baseUrl, setBaseUrl] = useState("");
  const [prefix, setPrefix] = useState<string | null>(null);
  const [token, setToken] = useState("");
  const [preview, setPreview] = useState<OpenAPIPreview | null>(null);
  const [chosen, setChosen] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const source = () => ({ url: url.trim(), base_url: baseUrl.trim() || null, prefix });

  const load = async () => {
    setBusy(true);
    setError(undefined);
    try {
      const p = await api.post<OpenAPIPreview>("/services/openapi/preview", source());
      setPreview(p);
      setPrefix(p.prefix);
      setChosen(new Set(p.operations.filter((o) => o.supported && !o.registered).map((o) => o.key)));
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  const submit = async () => {
    setBusy(true);
    setError(undefined);
    try {
      const r = await api.post<{ created: Service[]; skipped: { key: string; reason: string }[] }>("/services/openapi/import", {
        ...source(), operations: [...chosen], auth_token: token || null,
      });
      toast(`Registered ${r.created.length} service${r.created.length === 1 ? "" : "s"}` +
        (r.skipped.length ? `, skipped ${r.skipped.length}: ${r.skipped.map((x) => `${x.key} (${x.reason})`).join("; ")}` : ""),
        r.skipped.length ? "error" : undefined);
      onDone();
      if (r.created.length === 1) navigate(`/services/${r.created[0].id}`);
      else onClose();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  const toggle = (key: string) => setChosen((c) => {
    const n = new Set(c);
    if (n.has(key)) n.delete(key); else n.add(key);
    return n;
  });
  const needsKey = preview?.operations.some((o) => chosen.has(o.key) && o.manifest?.config_schema);

  return (
    <Dialog title="Register a service" onClose={onClose} wide
      footer={<>
        <button onClick={onClose}>Cancel</button>
        {preview
          ? <button className="primary" onClick={submit} disabled={busy || chosen.size === 0}>
              {busy ? "Registering…" : `Register ${chosen.size} service${chosen.size === 1 ? "" : "s"}`}</button>
          : <button className="primary" onClick={load} disabled={busy || !url.trim()}>{busy ? "Reading…" : "Read document"}</button>}
      </>}>
      {tabs}
      <p className="muted small-text">Any HTTP API with an OpenAPI 3 description (JSON or YAML): each operation becomes a service, its parameters and body the inputs, its response the outputs.</p>
      <label className="field">
        <span className="field-label">OpenAPI document URL</span>
        <input value={url} autoFocus placeholder="http://bookshelf:8000/openapi.json"
          onChange={(e) => { setUrl(e.target.value); setPreview(null); }}
          onKeyDown={(e) => e.key === "Enter" && !preview && load()} />
        <span className="field-help">As reachable from the API server (inside Docker Compose: the service name).</span>
      </label>
      {preview && (
        <>
          <div className="two-col">
            <label className="field">
              <span className="field-label">API base URL</span>
              <input value={baseUrl || preview.base_url || ""} placeholder="https://api.example.com/v1"
                onChange={(e) => setBaseUrl(e.target.value)} onBlur={() => baseUrl && load()} />
              <span className="field-help">From the document's servers; change it if the API lives elsewhere.</span>
            </label>
            <label className="field">
              <span className="field-label">Name prefix</span>
              <input value={prefix ?? ""} onChange={(e) => setPrefix(e.target.value)} onBlur={load} />
              <span className="field-help">Service names are prefix-operation, e.g. {preview.operations[0]?.name ?? "api-get-item"}.</span>
            </label>
          </div>
          <div className="row small-text">
            <strong>{preview.title}</strong><span className="badge">v{preview.version}</span>
            <span className="muted">{preview.operations.length} operations</span>
            <span className="spacer" />
            <button className="ghost small" onClick={() => setChosen(new Set(preview.operations.filter((o) => o.supported && !o.registered).map((o) => o.key)))}>All</button>
            <button className="ghost small" onClick={() => setChosen(new Set())}>None</button>
          </div>
          <div className="op-list">
            {preview.operations.map((o) => (
              <label key={o.key} className={`op ${o.supported ? "" : "disabled"}`} title={o.reason ?? o.summary}>
                <input type="checkbox" checked={chosen.has(o.key)} disabled={!o.supported || !!o.registered} onChange={() => toggle(o.key)} />
                <span className={`method m-${o.method.toLowerCase()}`}>{o.method}</span>
                <code className="op-path">{o.path}</code>
                <span className="op-title">{o.title}</span>
                <span className="spacer" />
                {o.registered ? <Link className="small-text" to={`/services/${o.registered}`} onClick={onClose}>registered</Link>
                  : !o.supported ? <span className="small-text error-text">{o.reason}</span>
                  : <code className="small-text muted">{o.name}</code>}
              </label>
            ))}
          </div>
          <label className="field">
            <span className="field-label">API key or token (optional)</span>
            <input type="password" value={token} onChange={(e) => setToken(e.target.value)} autoComplete="off" />
            <span className="field-help">
              {needsKey ? "Some operations need a key. Set it here for everyone, or per instance (secret api_key). " : ""}
              Stored encrypted, never shown again.
            </span>
          </label>
        </>
      )}
      <ErrorText error={error} />
    </Dialog>
  );
}

interface McpTool {
  tool: string;
  name: string;
  version: string;
  title: string;
  description: string;
  structured: boolean;
  read_only: boolean;
  registered: string | null;
}
interface McpPreview {
  name: string | null;
  version: string | null;
  instructions: string | null;
  prefix: string;
  tools: McpTool[];
}

/** Import an MCP server (streamable HTTP): one `mcp` service per chosen tool. */
function McpImport({ onClose, onDone, tabs }: { onClose: () => void; onDone: () => void; tabs: ReactNode }) {
  const navigate = useNavigate();
  const toast = useToast();
  const [url, setUrl] = useState("http://");
  const [prefix, setPrefix] = useState<string | null>(null);
  const [token, setToken] = useState("");
  const [preview, setPreview] = useState<McpPreview | null>(null);
  const [chosen, setChosen] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const source = () => ({ url: url.trim(), prefix, auth_token: token || null });

  const load = async () => {
    setBusy(true);
    setError(undefined);
    try {
      const p = await api.post<McpPreview>("/services/mcp/preview", source());
      setPreview(p);
      setPrefix(p.prefix);
      setChosen(new Set(p.tools.filter((t) => !t.registered).map((t) => t.tool)));
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  const submit = async () => {
    setBusy(true);
    setError(undefined);
    try {
      const r = await api.post<{ created: Service[]; skipped: { tool: string; reason: string }[] }>("/services/mcp/import", {
        ...source(), tools: [...chosen],
      });
      toast(`Registered ${r.created.length} service${r.created.length === 1 ? "" : "s"}` +
        (r.skipped.length ? `, skipped ${r.skipped.length}: ${r.skipped.map((x) => `${x.tool} (${x.reason})`).join("; ")}` : ""),
        r.skipped.length ? "error" : undefined);
      onDone();
      if (r.created.length === 1) navigate(`/services/${r.created[0].id}`);
      else onClose();
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  const toggle = (tool: string) => setChosen((c) => {
    const n = new Set(c);
    if (n.has(tool)) n.delete(tool); else n.add(tool);
    return n;
  });

  return (
    <Dialog title="Register a service" onClose={onClose} wide
      footer={<>
        <button onClick={onClose}>Cancel</button>
        {preview
          ? <button className="primary" onClick={submit} disabled={busy || chosen.size === 0}>
              {busy ? "Registering…" : `Register ${chosen.size} tool${chosen.size === 1 ? "" : "s"}`}</button>
          : <button className="primary" onClick={load} disabled={busy || !url.trim()}>{busy ? "Connecting…" : "List tools"}</button>}
      </>}>
      {tabs}
      <p className="muted small-text">An MCP server over streamable HTTP: each tool becomes a service, its input schema the inputs. Tools that declare an output schema give typed outputs; the others give their text (and its JSON, when it is JSON).</p>
      <label className="field">
        <span className="field-label">MCP endpoint URL</span>
        <input value={url} autoFocus placeholder="http://odoo-mcp:8000/mcp"
          onChange={(e) => { setUrl(e.target.value); setPreview(null); }}
          onKeyDown={(e) => e.key === "Enter" && !preview && load()} />
        <span className="field-help">As reachable from the API server and the workers.</span>
      </label>
      <label className="field">
        <span className="field-label">Bearer token (optional)</span>
        <input type="password" value={token} onChange={(e) => setToken(e.target.value)} autoComplete="off" />
        <span className="field-help">Sent to the server on every call. Stored encrypted, never shown again.</span>
      </label>
      {preview && (
        <>
          <label className="field">
            <span className="field-label">Name prefix</span>
            <input value={prefix ?? ""} onChange={(e) => setPrefix(e.target.value)} onBlur={load} />
            <span className="field-help">Service names are prefix.tool, e.g. {preview.tools[0]?.name ?? "server.tool"}.</span>
          </label>
          <div className="row small-text">
            <strong>{preview.name}</strong>{preview.version && <span className="badge">v{preview.version}</span>}
            <span className="muted">{preview.tools.length} tools</span>
            <span className="spacer" />
            <button className="ghost small" onClick={() => setChosen(new Set(preview.tools.filter((t) => !t.registered).map((t) => t.tool)))}>All</button>
            <button className="ghost small" onClick={() => setChosen(new Set())}>None</button>
          </div>
          <div className="op-list">
            {preview.tools.map((t) => (
              <label key={t.tool} className="op" title={t.description}>
                <input type="checkbox" checked={chosen.has(t.tool)} disabled={!!t.registered} onChange={() => toggle(t.tool)} />
                <code className="op-path">{t.tool}</code>
                <span className="op-title">{t.title !== t.tool ? t.title : t.description.split("\n")[0].slice(0, 80)}</span>
                <span className="spacer" />
                {t.read_only && <span className="badge">read-only</span>}
                {t.structured && <span className="badge" title="Declares an output schema: typed outputs">typed</span>}
                {t.registered ? <Link className="small-text" to={`/services/${t.registered}`} onClick={onClose}>registered</Link>
                  : <code className="small-text muted">{t.name}</code>}
              </label>
            ))}
          </div>
        </>
      )}
      <ErrorText error={error} />
    </Dialog>
  );
}
