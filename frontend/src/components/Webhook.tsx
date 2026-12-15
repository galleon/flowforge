import { useState } from "react";
import { api, type Instance, type JSONSchema } from "../api";
import { ErrorText, Icon, timeAgo, useToast } from "./ui";

interface Hook {
  path: string;
  token: string;
  created_at: string;
}

/** Artifact parameters of the workflow (sent as files) and the others (sent as fields). */
function curlExample(url: string, params?: JSONSchema): string {
  const props = Object.entries((params?.properties ?? {}) as Record<string, JSONSchema>);
  const files = props.filter(([, p]) => p.format === "artifact" || (p.type === "array" && (p.items as JSONSchema | undefined)?.format === "artifact"));
  const lines = [`curl -X POST '${url}?wait=120'`];
  for (const [name] of files) lines.push(`  -F '${name}=@/path/to/file.pdf'`);
  if (!files.length) lines.push(`  -H 'Content-Type: application/json' -d '{}'`);
  return lines.join(" \\\n");
}

/** Turn on, replace or turn off the instance's webhook. The URL is shown once, right after it is made. */
export function Webhook({ inst, editable, params, onChange }: {
  inst: Instance; editable: boolean; params?: JSONSchema; onChange: (i: Instance) => void;
}) {
  const toast = useToast();
  const [hook, setHook] = useState<Hook | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const url = hook ? `${window.location.origin}${hook.path}` : "";

  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError(undefined);
    try {
      await fn();
      onChange(await api.get<Instance>(`/instances/${inst.id}`));
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  const create = () => act(async () => setHook(await api.post<Hook>(`/instances/${inst.id}/webhook`, {})));
  const remove = () => act(async () => { await api.del(`/instances/${inst.id}/webhook`); setHook(null); });
  const copy = (text: string) => navigator.clipboard?.writeText(text).then(() => toast("Copied"), () => {});

  return (
    <section className="panel pad stack">
      <div className="row">
        <h2>Webhook</h2>
        <span className="spacer" />
        {editable && !inst.webhook && <button onClick={create} disabled={busy}><Icon name="link" /> Turn on</button>}
        {editable && inst.webhook && <>
          <button onClick={create} disabled={busy} title="The current URL stops working"><Icon name="refresh" /> New URL</button>
          <button className="danger ghost" onClick={remove} disabled={busy}>Turn off</button>
        </>}
      </div>
      <p className="muted small-text">
        A secret URL that starts a run of this instance when something POSTs to it: a script, a mail or scanner
        gateway, another system. Files in a multipart body become the file parameters; other fields and JSON bodies
        set parameters over the saved ones. No sign-in: whoever has the URL can start runs, as {inst.owner_email ?? "the owner"}.
      </p>
      {!inst.webhook && !hook && <span className="small-text muted">Off.</span>}
      {inst.webhook && !hook && (
        <span className="small-text">On since {inst.webhook_created_at ? timeAgo(inst.webhook_created_at) : "—"}. The URL was shown when it
          was made; make a new one if it is lost.</span>
      )}
      {hook && (
        <div className="stack tight">
          <p className="notice">Copy the URL now: it is not shown again.</p>
          <div className="row">
            <code className="small-text" style={{ wordBreak: "break-all" }}>{url}</code>
            <button className="ghost small" onClick={() => copy(url)}>Copy</button>
          </div>
          <pre className="code small-text">{curlExample(url, params)}</pre>
          <span className="field-help"><code>?wait=120</code> holds the answer until the run ends (at most 600 s) and returns its outputs;
            without it the answer is immediate, with the run id.</span>
        </div>
      )}
      <ErrorText error={error} />
    </section>
  );
}
