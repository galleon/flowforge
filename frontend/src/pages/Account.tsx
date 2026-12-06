import { useState, type FormEvent } from "react";
import { api } from "../api";
import { useAuth } from "../auth";
import { ErrorText, useToast } from "../components/ui";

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
    </div>
  );
}
