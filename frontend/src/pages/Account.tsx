import { useState, type FormEvent } from "react";
import { api, ApiError } from "../api";
import { useAuth } from "../auth";
import { ErrorText, timeAgo, useLoad, useToast } from "../components/ui";

interface ConnectedApp { client_id: string; client_name: string; client_uri: string | null; created_at: string; last_used_at: string | null }
interface ApiToken { id: string; name: string; prefix: string; created_at: string; last_used_at: string | null; expires_at: string | null }

export function Account() {
  const { user } = useAuth();
  const toast = useToast();
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [error, setError] = useState<unknown>();

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setError(undefined);
    try {
      await api.post("/auth/me/password", { current_password: current, new_password: next });
      setCurrent("");
      setNext("");
      toast("Password changed");
    } catch (err) {
      setError(err);
    }
  };

  return (
    <div className="page" style={{ maxWidth: 560 }}>
      <div className="page-head">
        <div>
          <h1>Account</h1>
          <p>{user?.email} · {user?.role}</p>
        </div>
      </div>
      <form className="panel" onSubmit={submit}>
        <div className="panel-head"><h2>Change password</h2></div>
        <div className="panel-body stack">
          <label className="field"><span className="field-label">Current password</span>
            <input type="password" autoComplete="current-password" value={current} onChange={(e) => setCurrent(e.target.value)} required /></label>
          <label className="field"><span className="field-label">New password</span>
            <input type="password" autoComplete="new-password" minLength={8} value={next} onChange={(e) => setNext(e.target.value)} required />
            <span className="field-help">At least 8 characters.</span></label>
          <ErrorText error={error} />
          <div><button className="primary">Change password</button></div>
        </div>
      </form>
      <ConnectedApps />
      <ApiTokens />
    </div>
  );
}

function ApiTokens() {
  const toast = useToast();
  const { data, error, reload } = useLoad(() => api.get<ApiToken[]>("/me/tokens"), []);
  const [name, setName] = useState("");
  const [days, setDays] = useState("");
  const [created, setCreated] = useState<{ name: string; token: string } | null>(null);
  const [err, setErr] = useState<unknown>();

  const create = async (e: FormEvent) => {
    e.preventDefault();
    setErr(undefined);
    try {
      const t = await api.post<ApiToken & { token: string }>("/me/tokens", { name, expires_in_days: days ? Number(days) : null });
      setCreated({ name: t.name, token: t.token });
      setName("");
      reload();
    } catch (x) {
      setErr(x);
    }
  };
  const revoke = async (t: ApiToken) => {
    if (!confirm(`Revoke "${t.name}"? Clients using it are signed out at once.`)) return;
    try { await api.del(`/me/tokens/${t.id}`); reload(); } catch (x) { toast((x as Error).message, "error"); }
  };

  return (
    <section className="panel" style={{ marginTop: 16 }}>
      <div className="panel-head"><h2>API tokens</h2></div>
      <div className="panel-body stack">
        <p className="muted small-text">
          Sign in from scripts, and from MCP clients that take a header, without your password:
          <code> Authorization: Bearer ffk_…</code>. A token acts as you, with your role. Revoke it when it is no longer used.
        </p>
        {created && (
          <div className="stack tight">
            <p className="notice">Copy the token for "{created.name}" now: it is not shown again.</p>
            <div className="row">
              <code className="small-text" style={{ wordBreak: "break-all" }}>{created.token}</code>
              <button className="ghost small" onClick={() => navigator.clipboard?.writeText(created.token).then(() => toast("Copied"), () => {})}>Copy</button>
            </div>
          </div>
        )}
        <ErrorText error={error ?? err} />
        {!!data?.length && (
          <table>
            <thead><tr><th>Name</th><th>Token</th><th>Last used</th><th>Expires</th><th /></tr></thead>
            <tbody>
              {data.map((t) => (
                <tr key={t.id}>
                  <td>{t.name}</td>
                  <td><code className="small-text">{t.prefix}…</code></td>
                  <td className="muted">{t.last_used_at ? timeAgo(t.last_used_at) : "never"}</td>
                  <td className="muted">{t.expires_at ? new Date(t.expires_at).toLocaleDateString() : "never"}</td>
                  <td style={{ textAlign: "right" }}><button className="ghost small danger" onClick={() => revoke(t)}>Revoke</button></td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        <form className="row" onSubmit={create} style={{ flexWrap: "wrap" }}>
          <input value={name} onChange={(e) => setName(e.target.value)} placeholder="What for, e.g. Claude Code on my laptop" required maxLength={100} style={{ flex: "1 1 220px" }} />
          <select value={days} onChange={(e) => setDays(e.target.value)} aria-label="Expires" style={{ width: "auto" }}>
            <option value="">Never expires</option><option value="30">30 days</option><option value="90">90 days</option><option value="365">1 year</option>
          </select>
          <button className="primary">Create token</button>
        </form>
      </div>
    </section>
  );
}

/** Apps signed in with the standard MCP sign-in flow (OAuth). */
function ConnectedApps() {
  const toast = useToast();
  const { user, refresh } = useAuth();
  const { data, error, reload } = useLoad(() => api.get<ConnectedApp[]>("/me/apps"), [user?.id]);
  const disconnect = async (a: ConnectedApp) => {
    if (!user || !confirm(`Disconnect ${a.client_name}? It is signed out at once.`)) return;
    try {
      // Names the account shown: if another tab signed in as someone else, nothing is disconnected (409).
      await api.del(`/me/apps?${new URLSearchParams({ client_id: a.client_id, user_id: user.id })}`);
    } catch (x) {
      toast((x as Error).message, "error");
      if (x instanceof ApiError && x.status === 409) await refresh();
    }
    reload();
  };
  return (
    <section className="panel" style={{ marginTop: 16 }}>
      <div className="panel-head"><h2>Connected apps</h2></div>
      <div className="panel-body stack">
        <p className="muted small-text">
          Apps you allowed to use your workflows as MCP tools, after signing in to Flowforge from the app.
        </p>
        <ErrorText error={error} />
        {data && !data.length && <span className="small-text muted">None.</span>}
        {!!data?.length && (
          <table>
            <thead><tr><th>App</th><th>Connected</th><th>Last used</th><th /></tr></thead>
            <tbody>
              {data.map((a) => (
                <tr key={a.client_id}>
                  <td dir="auto">{a.client_name}{a.client_uri && <div className="muted small-text">{a.client_uri}</div>}</td>
                  <td className="muted">{timeAgo(a.created_at)}</td>
                  <td className="muted">{a.last_used_at ? timeAgo(a.last_used_at) : "never"}</td>
                  <td style={{ textAlign: "right" }}><button className="ghost small danger" onClick={() => disconnect(a)}>Disconnect</button></td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </section>
  );
}
