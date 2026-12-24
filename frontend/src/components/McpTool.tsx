import { useState } from "react";
import { Link } from "react-router";
import { api, type Instance } from "../api";
import { ErrorText, Icon, useToast } from "./ui";

/** Offer the instance as a tool of Flowforge's MCP server, and show how to connect a client. */
export function McpTool({ inst, editable, onChange }: { inst: Instance; editable: boolean; onChange: (i: Instance) => void }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const server = `${window.location.origin}/api/mcp`;
  const claudeCode = `claude mcp add --transport http flowforge ${server} \\\n  --header "Authorization: Bearer <your API token>"`;

  const toggle = async (on: boolean) => {
    setBusy(true);
    setError(undefined);
    try {
      onChange(await api.put<Instance>(`/instances/${inst.id}`, { mcp_enabled: on }));
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  const copy = (text: string) => navigator.clipboard?.writeText(text).then(() => toast("Copied"), () => {});

  return (
    <section className="panel pad stack">
      <div className="row">
        <h2>MCP tool</h2>
        <span className="spacer" />
        {editable && !inst.mcp_enabled && <button onClick={() => toggle(true)} disabled={busy}><Icon name="link" /> Offer as a tool</button>}
        {editable && inst.mcp_enabled && <button className="danger ghost" onClick={() => toggle(false)} disabled={busy}>Stop offering</button>}
      </div>
      <p className="muted small-text">
        Flowforge is an MCP server: any MCP client or agent can call this instance as a tool, with the workflow's
        parameters as arguments (saved values are defaults; files go inline, base64). The call waits for the run and
        returns its outputs. Add the server's address in the client and sign in to Flowforge when it asks (the standard
        MCP sign-in), or give it a personal API token in a header. Tools run as you, as an editor.
      </p>
      {!inst.mcp_enabled ? <span className="small-text muted">Not offered.</span> : (
        <div className="stack tight">
          <div className="row small-text"><span className="muted">Tool</span> <code>{inst.mcp_tool}</code></div>
          <div className="row small-text">
            <span className="muted">Server</span> <code style={{ wordBreak: "break-all" }}>{server}</code>
            <button className="ghost small" onClick={() => copy(server)}>Copy</button>
          </div>
          <span className="small-text muted">A client that takes a header, with an API token (e.g. Claude Code):</span>
          <pre className="code small-text">{claudeCode}</pre>
          <span className="field-help">Create the token on your <Link to="/account">Account</Link> page.</span>
        </div>
      )}
      <ErrorText error={error} />
    </section>
  );
}
