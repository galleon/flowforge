import { useState } from "react";
import { Navigate } from "react-router";
import { api, type Role, type User } from "../api";
import { atLeast, useAuth } from "../auth";
import { Dialog, ErrorText, Icon, timeAgo, useLoad, useToast } from "../components/ui";

export function Users() {
  const { user: me } = useAuth();
  const toast = useToast();
  const { data, error, reload, setData } = useLoad(() => api.get<User[]>("/users"), []);
  const [creating, setCreating] = useState(false);
  if (!atLeast(me, "admin")) return <Navigate to="/services" replace />;

  const patch = async (u: User, body: Partial<User>) => {
    try {
      const updated = await api.patch<User>(`/users/${u.id}`, body);
      setData(data?.map((x) => (x.id === u.id ? updated : x)));
    } catch (e) {
      toast((e as Error).message, "error");
    }
  };

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Users</h1>
          <p><strong>Admins</strong> manage everything, <strong>editors</strong> create services and workflows and edit their own, <strong>viewers</strong> read.</p>
        </div>
        <button className="primary" onClick={() => setCreating(true)}><Icon name="plus" /> Add user</button>
      </div>
      <ErrorText error={error} />
      <div className="panel" style={{ overflowX: "auto" }}>
        <table>
          <thead><tr><th>User</th><th>Role</th><th>Active</th><th>Created</th><th /></tr></thead>
          <tbody>
            {data?.map((u) => (
              <tr key={u.id}>
                <td><strong>{u.full_name || u.email}</strong>{u.full_name && <div className="muted small-text">{u.email}</div>}</td>
                <td>
                  <select value={u.role} onChange={(e) => patch(u, { role: e.target.value as Role })} aria-label={`Role of ${u.email}`}>
                    <option value="viewer">viewer</option>
                    <option value="editor">editor</option>
                    <option value="admin">admin</option>
                  </select>
                </td>
                <td><input type="checkbox" checked={u.is_active} disabled={u.id === me?.id} onChange={(e) => patch(u, { is_active: e.target.checked })} aria-label="Active" /></td>
                <td className="muted">{timeAgo(u.created_at)}</td>
                <td style={{ textAlign: "right" }}>
                  {u.id !== me?.id && (
                    <button className="ghost small danger" onClick={async () => {
                      if (!confirm(`Delete ${u.email}?`)) return;
                      try {
                        await api.del(`/users/${u.id}`);
                        reload();
                      } catch (e) {
                        toast((e as Error).message, "error");
                      }
                    }}>Delete</button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <McpClients />
      {creating && <CreateUser onClose={() => setCreating(false)} onDone={reload} />}
    </div>
  );
}

function CreateUser({ onClose, onDone }: { onClose: () => void; onDone: () => void }) {
  const [form, setForm] = useState({ email: "", full_name: "", password: "", role: "editor" as Role });
  const [error, setError] = useState<unknown>();
  const set = (k: keyof typeof form) => (e: { target: { value: string } }) => setForm({ ...form, [k]: e.target.value });
  const submit = async () => {
    try {
      await api.post("/users", { ...form, full_name: form.full_name || null });
      onDone();
      onClose();
    } catch (e) {
      setError(e);
    }
  };
  return (
    <Dialog title="Add user" onClose={onClose} footer={<><button onClick={onClose}>Cancel</button><button className="primary" onClick={submit}>Create</button></>}>
      <label className="field"><span className="field-label">Email</span><input type="email" value={form.email} onChange={set("email")} autoFocus /></label>
      <label className="field"><span className="field-label">Full name</span><input value={form.full_name} onChange={set("full_name")} /></label>
      <label className="field"><span className="field-label">Password</span><input type="password" value={form.password} onChange={set("password")} autoComplete="new-password" /><span className="field-help">At least 8 characters.</span></label>
      <label className="field">
        <span className="field-label">Role</span>
        <select value={form.role} onChange={set("role")}><option value="viewer">viewer</option><option value="editor">editor</option><option value="admin">admin</option></select>
      </label>
      <ErrorText error={error} />
    </Dialog>
  );
}

interface McpClient {
  client_id: string; name: string; client_uri: string | null; redirect_uris: string[]; verified_by_url: boolean; blocked: boolean;
  created_at: string; users: number; last_used_at: string | null;
}

/** Apps that sign users in to the MCP server with OAuth: revoking one signs all its users out. */
function McpClients() {
  const toast = useToast();
  const { data, error, reload } = useLoad(() => api.get<McpClient[]>("/oauth/clients"), []);
  const changeAccess = async (c: McpClient) => {
    const action = c.blocked ? "Unblock" : c.verified_by_url ? "Block" : "Revoke";
    const effect = c.blocked ? "Users can sign in again with new consent."
      : c.verified_by_url ? "Everyone is signed out and this URL stays blocked until you unblock it."
      : "Everyone is signed out and the app must register again.";
    if (!confirm(`${action} ${c.name}? ${effect}`)) return;
    try {
      const query = `?client_id=${encodeURIComponent(c.client_id)}`;
      if (c.blocked) await api.post(`/oauth/clients/unblock${query}`);
      else await api.del(`/oauth/clients${query}`);
      reload();
    } catch (e) {
      toast((e as Error).message, "error");
    }
  };
  return (
    <section className="panel" style={{ marginTop: 16, overflowX: "auto" }}>
      <div className="panel-head"><h2>MCP apps</h2></div>
      <div className="panel-body stack">
        <p className="muted small-text">
          Apps registered for the standard MCP sign-in flow. Registrations nobody connected are forgotten after a day.
        </p>
        <ErrorText error={error} />
        {data && !data.length && <span className="small-text muted">None.</span>}
        {!!data?.length && (
          <table>
            <thead><tr><th>App</th><th>Returns to</th><th>Users</th><th>Last used</th><th /></tr></thead>
            <tbody>
              {data.map((c) => (
                <tr key={c.client_id}>
                  <td>
                    <strong dir="auto">{c.name}</strong>
                    <div className="muted small-text" style={{ wordBreak: "break-all" }}>
                      {c.verified_by_url ? c.client_id : `registered ${timeAgo(c.created_at)}`}
                    </div>
                  </td>
                  <td className="small-text" style={{ wordBreak: "break-all" }}>{c.redirect_uris.join(", ")}</td>
                  <td>{c.users}</td>
                  <td className="muted">{c.last_used_at ? timeAgo(c.last_used_at) : "never"}</td>
                  <td style={{ textAlign: "right" }}><button className="ghost small danger" onClick={() => changeAccess(c)}>
                    {c.blocked ? "Unblock" : c.verified_by_url ? "Block" : "Revoke"}
                  </button></td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
    </section>
  );
}
