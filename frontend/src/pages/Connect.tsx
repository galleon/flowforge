import { useEffect, useState } from "react";
import { Navigate, useLocation, useSearchParams } from "react-router";
import { api, ApiError } from "../api";
import { useAuth } from "../auth";
import { ErrorText } from "../components/ui";

interface Pending {
  client_name: string;
  client_uri: string | null;
  client_id: string;
  verified_by_url: boolean;
  redirect_host: string;
  user: string;
  user_id: string;
  role: string;
}

/** The consent step of the MCP sign-in flow (/oauth/authorize sends the browser here). */
export function Connect() {
  // Also cover client-side navigation from an embedded page and dev servers.
  if (window.self !== window.top) return <p>Open Flowforge in a separate tab to connect an app.</p>;
  return <ConsentFor />;
}

/** Starts afresh for each account signed in, so the details shown are never the previous account's. */
function ConsentFor() {
  const { user } = useAuth();
  return <Consent key={user?.id ?? ""} />;
}

function Consent() {
  const { user, ready, logout } = useAuth();
  const location = useLocation();
  const [search] = useSearchParams();
  const request = search.get("request") ?? "";
  const [pending, setPending] = useState<Pending>();
  const [error, setError] = useState<unknown>();
  const [busy, setBusy] = useState(false);

  const load = () => api.get<Pending>(`/oauth/requests/${encodeURIComponent(request)}`).then(setPending, setError);
  useEffect(() => {
    if (!user || !request) return;
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [user, request]);

  if (!ready) return null;
  if (!user) return <Navigate to="/login" state={{ from: location.pathname + location.search }} replace />;

  const answer = async (approve: boolean) => {
    setBusy(true);
    setError(undefined);
    try {
      const { redirect } = await api.post<{ redirect: string }>(`/oauth/requests/${encodeURIComponent(request)}`,
        { approve, user_id: pending?.user_id });
      window.location.assign(redirect);
    } catch (e) {
      setError(e);
      setBusy(false);
      // Another tab signed in as someone else: show the account the answer would now be for.
      if (e instanceof ApiError && e.status === 409) await load();
    }
  };

  return (
    <div className="login-wrap">
      <div className="panel login">
        <div className="panel-body">
          <div className="brand" style={{ padding: 0 }}>
            <span className="brand-mark">F</span> Flowforge
          </div>
          {!request && <p>This page is part of connecting an app to Flowforge. Start from the app.</p>}
          {pending && (
            <>
              <h1 style={{ fontSize: 18, margin: 0 }}>
                <span dir="auto">{pending.client_name}</span> wants to use your Flowforge workflows as {pending.user}
              </h1>
              <ul className="small-text" style={{ margin: 0, paddingLeft: 18 }}>
                <li>run the instances offered as MCP tools, as you;</li>
                <li>see the status and results of any run you can see, given its ID (not only the runs it started);</li>
                <li>approve or reject requests waiting for you.</li>
              </ul>
              {pending.role === "viewer" && (
                <p className="notice small-text">As a viewer you can connect, but the app will find no workflows to run.</p>
              )}
              <p className="muted small-text" style={{ margin: 0 }}>
                {pending.verified_by_url
                  ? <>The app is identified by <code style={{ wordBreak: "break-all" }}>{pending.client_id}</code>.</>
                  : <>The app chose its own name: allow it only if you started this from that app.</>}
                {" "}You will go back to <strong>{pending.redirect_host}</strong>. You can disconnect it at any time on your
                Account page.
              </p>
              <div className="row">
                <button className="primary" disabled={busy} onClick={() => answer(true)}>Allow</button>
                <button disabled={busy} onClick={() => answer(false)}>Cancel</button>
                <span className="spacer" />
                <button className="ghost small" onClick={logout}>Not {pending.user}?</button>
              </div>
            </>
          )}
          <ErrorText error={error} />
        </div>
      </div>
    </div>
  );
}
