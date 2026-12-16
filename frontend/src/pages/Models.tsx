import { useState } from "react";
import { api, type AIModel } from "../api";
import { atLeast, useAuth } from "../auth";
import { Dialog, ErrorText, HealthDot, Icon, timeAgo, useLoad, useToast } from "../components/ui";
import { loadModels } from "../lib/models";

/** Models declared by admins: chat and embedding endpoints the services use (checked every minute). */
export function Models() {
  const { user } = useAuth();
  const toast = useToast();
  const admin = atLeast(user, "admin");
  const { data, error, reload, setData } = useLoad(() => loadModels(true), []);
  const [editing, setEditing] = useState<AIModel | "new" | null>(null);

  const check = async (m: AIModel) => {
    try {
      const updated = await api.post<AIModel>(`/models/${m.id}/check`);
      setData(data?.map((x) => (x.id === m.id ? updated : x)));
      toast(updated.last_health === "ok" ? `${m.name} is up` : `${m.name} is down`, updated.last_health === "ok" ? "info" : "error");
    } catch (e) {
      toast((e as Error).message, "error");
    }
  };

  return (
    <div className="page">
      <div className="page-head">
        <div>
          <h1>Models</h1>
          <p>Chat and embedding models that services use, picked by name in a node's config. They run apart (compose profiles <code>gemma4</code>, <code>embedgemma2</code>, or any OpenAI-compatible server) and are checked every minute.</p>
        </div>
        {admin && <button className="primary" onClick={() => setEditing("new")}><Icon name="plus" /> Declare model</button>}
      </div>
      <ErrorText error={error} />
      {data?.length === 0 && <p className="muted">No model declared yet.{admin ? " Declare the models your services should use." : " Ask an admin to declare some."}</p>}
      {!!data?.length && (
        <div className="panel" style={{ overflowX: "auto" }}>
          <table>
            <thead><tr><th>Name</th><th>Kind</th><th>Endpoint</th><th>Health</th><th /></tr></thead>
            <tbody>
              {data.map((m) => (
                <tr key={m.id}>
                  <td><strong>{m.name}</strong>{m.description && <div className="muted small-text">{m.description}</div>}</td>
                  <td>
                    {m.kind}{m.dims ? <span className="muted small-text"> · {m.dims} dims</span> : null}
                    <div className="muted small-text" title="USD per million tokens: input / output">
                      {m.prices ? `$${m.prices.input ?? 0} / $${m.prices.output ?? 0} per MTok` : "not priced"}
                    </div>
                  </td>
                  <td><code className="small-text">{m.model}</code><div className="muted small-text">{m.protocol === "voyage" ? "Voyage AI" : m.base_url}{m.has_api_key ? " · key set" : ""}</div></td>
                  <td>
                    <span className="row small-text" title={m.last_error ?? ""}><HealthDot health={m.last_health} /> {m.last_health ?? "not checked"} · {timeAgo(m.last_checked_at)}</span>
                    {m.last_error && <div className="error-text small-text" style={{ maxWidth: 360 }}>{m.last_error}</div>}
                  </td>
                  <td style={{ textAlign: "right", whiteSpace: "nowrap" }}>
                    <button className="ghost small" onClick={() => check(m)}><Icon name="heart" size={13} /> Check</button>
                    {admin && <button className="ghost small" onClick={() => setEditing(m)}>Edit</button>}
                    {admin && (
                      <button className="ghost small danger" aria-label={`Delete ${m.name}`} onClick={async () => {
                        if (!confirm(`Delete ${m.name}? Nodes using it will fail until another model is chosen.`)) return;
                        try { await api.del(`/models/${m.id}`); reload(); } catch (e) { toast((e as Error).message, "error"); }
                      }}><Icon name="trash" size={13} /></button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {editing && <ModelDialog model={editing === "new" ? null : editing} onClose={() => setEditing(null)} onDone={reload} />}
    </div>
  );
}

const PRESETS: Record<string, Partial<Form>> = {
  gemma4: { name: "gemma4", kind: "chat", protocol: "openai", base_url: "http://gemma4:8000/v1", model: "gemma4",
            description: "Gemma 4 26B A4B (NVFP4) on NVIDIA vLLM (compose profile gemma4)" },
  embedgemma2: { name: "embedgemma2", kind: "embedding", protocol: "openai", base_url: "http://embedgemma2:8000/v1", model: "embedgemma2",
                 query_prefix: "task: search result | query: ", document_prefix: "title: none | text: ",
                 description: "EmbeddingGemma 2 on NVIDIA vLLM (compose profile embedgemma2)" },
  "inkling-2-mini": { name: "inkling-2-mini", kind: "chat", protocol: "openai", base_url: "https://openrouter.ai/api/v1",
                      model: "thinkingmachines/inkling-2-mini",
                      description: "Thinking Machines Inkling 2 Mini on OpenRouter (tool calling, 1M context)" },
};

/** List prices of the hosted presets, USD per million tokens (as published by the provider). */
const PRESET_PRICES: Record<string, Partial<PriceForm>> = {
  "inkling-2-mini": { input: "0.075", output: "0.3", cache_read: "0.015" },
};

interface Form {
  name: string; kind: "chat" | "embedding"; protocol: "openai" | "voyage"; base_url: string; model: string;
  description: string; api_key: string; query_prefix: string; document_prefix: string;
}

const PRICE_FIELDS = [["input", "Input"], ["output", "Output"], ["cache_read", "Cache read"], ["cache_write", "Cache write"]] as const;
type PriceForm = Record<(typeof PRICE_FIELDS)[number][0], string>;

function ModelDialog({ model, onClose, onDone }: { model: AIModel | null; onClose: () => void; onDone: () => void }) {
  const toast = useToast();
  const [form, setForm] = useState<Form>({
    name: model?.name ?? "", kind: model?.kind ?? "embedding", protocol: model?.protocol ?? "openai", base_url: model?.base_url ?? "",
    model: model?.model ?? "", description: model?.description ?? "", api_key: "", query_prefix: model?.query_prefix ?? "",
    document_prefix: model?.document_prefix ?? "",
  });
  const [prices, setPrices] = useState<PriceForm>(() => {
    const p = model?.prices;
    const v = (x: number | null | undefined) => (x == null ? "" : String(x));
    return { input: v(p?.input), output: v(p?.output), cache_read: v(p?.cache_read), cache_write: v(p?.cache_write) };
  });
  const [clearKey, setClearKey] = useState(false);
  const [error, setError] = useState<unknown>();
  const set = (k: keyof Form) => (e: { target: { value: string } }) => setForm({ ...form, [k]: e.target.value });
  const submit = async () => {
    setError(undefined);
    const num = (s: string) => (s.trim() === "" ? null : Number(s));
    const p = Object.fromEntries(PRICE_FIELDS.map(([k]) => [k, num(prices[k])]));
    if (Object.values(p).some((x) => x !== null && (Number.isNaN(x) || x < 0))) {
      setError(new Error("Prices are positive numbers (USD per million tokens)"));
      return;
    }
    const body = { ...form, api_key: clearKey ? "" : form.api_key || null, prices: p };
    try {
      const saved = model ? await api.put<AIModel>(`/models/${model.id}`, body) : await api.post<AIModel>("/models", body);
      toast(saved.last_health === "ok" ? `${saved.name} is up` : `${saved.name} saved, but it is down: ${saved.last_error}`,
            saved.last_health === "ok" ? "info" : "error");
      onDone();
      onClose();
    } catch (e) {
      setError(e);
    }
  };
  return (
    <Dialog title={model ? `Edit ${model.name}` : "Declare a model"} onClose={onClose}
      footer={<><button onClick={onClose}>Cancel</button><button className="primary" onClick={submit} disabled={!form.name || !form.model}>Save and check</button></>}>
      {!model && (
        <div className="row small-text muted">
          Presets:
          {Object.keys(PRESETS).map((p) => <button key={p} className="small" onClick={() => {
            setForm({ ...form, ...PRESETS[p] });
            setPrices({ input: "", output: "", cache_read: "", cache_write: "", ...PRESET_PRICES[p] });
          }}>{p}</button>)}
        </div>
      )}
      <div className="two-col">
        <label className="field"><span className="field-label">Name</span><input value={form.name} onChange={set("name")} placeholder="gemma4" autoFocus /><span className="field-help">How node configs refer to it.</span></label>
        <label className="field"><span className="field-label">Kind</span>
          <select value={form.kind} onChange={set("kind")}><option value="chat">chat</option><option value="embedding">embedding</option></select></label>
      </div>
      <label className="field"><span className="field-label">Protocol</span>
        <select value={form.protocol} onChange={set("protocol")}>
          <option value="openai">OpenAI-compatible (NIM, vLLM, TEI, Ollama…)</option>
          <option value="voyage">Voyage AI</option>
        </select></label>
      {form.protocol === "openai" && (
        <label className="field"><span className="field-label">Base URL</span><input className="code-input" value={form.base_url} onChange={set("base_url")} placeholder="http://gemma4:8000/v1" /><span className="field-help">As the services reach it (compose service name inside the stack).</span></label>
      )}
      <label className="field"><span className="field-label">Model id</span><input className="code-input" value={form.model} onChange={set("model")} placeholder="gemma4" /><span className="field-help">As the server lists it under /models.</span></label>
      <label className="field"><span className="field-label">API key</span>
        <input type="password" value={form.api_key} onChange={set("api_key")} placeholder={model?.has_api_key ? "set: leave empty to keep" : "none"} autoComplete="off" />
        {model?.has_api_key && <label className="row small-text"><input type="checkbox" checked={clearKey} onChange={(e) => setClearKey(e.target.checked)} /> Remove the key</label>}
      </label>
      {form.kind === "embedding" && (
        <div className="two-col">
          <label className="field"><span className="field-label">Query prefix</span><input className="code-input" value={form.query_prefix} onChange={set("query_prefix")} /></label>
          <label className="field"><span className="field-label">Document prefix</span><input className="code-input" value={form.document_prefix} onChange={set("document_prefix")} /></label>
        </div>
      )}
      <fieldset className="field prices">
        <span className="field-label">Prices, USD per million tokens</span>
        <div className="price-grid">
          {PRICE_FIELDS.filter(([k]) => form.kind === "chat" || k === "input").map(([k, label]) => (
            <label key={k} className="field">
              <span className="small-text muted">{label}</span>
              <input type="number" min={0} step="any" inputMode="decimal" value={prices[k]} placeholder={k.startsWith("cache") ? "as input" : "—"}
                onChange={(e) => setPrices({ ...prices, [k]: e.target.value })} />
            </label>
          ))}
        </div>
        <span className="field-help">To show the cost of runs. Leave empty for a model you run yourself: its tokens are still counted.</span>
      </fieldset>
      <label className="field"><span className="field-label">Description</span><input value={form.description} onChange={set("description")} /></label>
      <ErrorText error={error} />
    </Dialog>
  );
}
