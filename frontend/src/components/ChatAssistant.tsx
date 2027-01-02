import { useEffect, useState } from "react";
import { Link } from "react-router";
import { api, type ChatSettings, type SpeechSettings, type Instance } from "../api";
import { ErrorText, Icon, useToast } from "./ui";

const SPEECH_DEFAULTS: SpeechSettings = { microphone: false, vad: true, enabled: false, avatar: false, voice: "af_heart", speed: 1 };
const withDefaults = (s?: SpeechSettings | null): SpeechSettings => ({ ...SPEECH_DEFAULTS, ...(s ?? {}) });

/** The same speech settings (none set counts as the defaults). */
export function sameSpeech(a?: SpeechSettings | null, b?: SpeechSettings | null): boolean {
  const x = withDefaults(a), y = withDefaults(b);
  return (Object.keys(SPEECH_DEFAULTS) as (keyof SpeechSettings)[]).every((k) => x[k] === y[k]);
}

/** Make the instance a chat assistant: settings, the in-app chat, the public page and the widget. */
export function ChatAssistant({ inst, editable, onChange }: { inst: Instance; editable: boolean; onChange: (i: Instance) => void }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>();
  const [form, setForm] = useState<ChatSettings>(inst.chat_settings ?? {});
  useEffect(() => setForm(inst.chat_settings ?? {}), [inst.chat_settings]);
  const speech: SpeechSettings = withDefaults(form.multimodal);
  const changeSpeech = (patch: Partial<SpeechSettings>) => setForm({ ...form, multimodal: { ...speech, ...patch } });
  const profile = inst.chat_experience;
  const needsSpeech = profile ? profile.modes.some(m => m !== "Text") : speech.enabled;
  const needsMic = profile?.microphone ?? speech.microphone;
  const needsBindings = !!(needsSpeech || needsMic);
  const [bindings, setBindings] = useState<{ tts: string[]; stt: string[]; healthy?: boolean[] }>();
  useEffect(() => {
    if (!editable || !needsBindings) return;
    let active = true;
    api.post<{ tts: string[]; stt: string[] }>(`/instances/${inst.id}/chat-services`, {}).then(
      result => { if (active) setBindings(result); }, e => { if (active) setError(e); });
    return () => { active = false; };
  }, [inst.id, needsBindings, editable]);
  const dirty = (["default_mode", "tts_binding", "stt_binding"] as const).some(k => form[k] !== inst.chat_settings?.[k])
    || !sameSpeech(form.multimodal, inst.chat_settings?.multimodal) || ["title", "welcome", "placeholder"].some(
    (k) => (form[k as keyof ChatSettings] ?? "") !== (inst.chat_settings?.[k as keyof ChatSettings] ?? ""));

  const act = async (f: () => Promise<Instance>, done?: string) => {
    setBusy(true);
    setError(undefined);
    try {
      onChange(await f());
      if (done) toast(done);
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };
  const put = (body: object, done?: string) => act(() => api.put<Instance>(`/instances/${inst.id}`, body), done);
  const copy = (text: string) => navigator.clipboard?.writeText(text).then(() => toast("Copied"), () => {});

  const page = inst.chat_key ? `${window.location.origin}/c/${inst.chat_key}` : "";
  const widget = inst.chat_key
    ? `<script src="${window.location.origin}/widget.js" data-key="${inst.chat_key}" async></script>` : "";

  return (
    <section className="panel pad stack">
      <div className="row">
        <h2>Chat assistant</h2>
        <span className="spacer" />
        {inst.chat_enabled && inst.chat_issues.length === 0 && (
          <Link to={`/chat?assistant=${inst.id}`} className="btn small"><Icon name="chat" /> Open in Chat</Link>
        )}
        {editable && !inst.chat_enabled && (
          <button onClick={() => put({ chat_enabled: true, ...(dirty && { chat_settings: form }) })} disabled={busy}><Icon name="chat" /> Turn on chat</button>
        )}
        {editable && inst.chat_enabled && (
          <button className="danger ghost" onClick={() => put({ chat_enabled: false })} disabled={busy}>Turn off</button>
        )}
      </div>
      <p className="muted small-text">
        People talk to this instance in a conversation: each message starts a run, with the message as the{" "}
        <code>message</code> parameter and the conversation so far as <code>history</code> (if the workflow declares it); the{" "}
        <code>reply</code> output is the answer. Runs go as the instance owner, so viewers can chat too.
      </p>
      {!inst.chat_enabled && <span className="small-text muted">Chat is off.</span>}
      {(inst.chat_enabled || profile) && (
        <div className="stack">
          {inst.chat_issues.length > 0 && (
            <div className="stack tight">
              {inst.chat_issues.map((m) => <div key={m} className="issue error"><Icon name="alert" /> {m}</div>)}
            </div>
          )}
          <div className="two-col">
            <label className="field">
              <span className="field-label">Title</span>
              <input value={form.title ?? ""} maxLength={100} disabled={!editable} placeholder={inst.workflow_title}
                     onChange={(e) => setForm({ ...form, title: e.target.value })} />
            </label>
            <label className="field">
              <span className="field-label">Message box hint</span>
              <input value={form.placeholder ?? ""} maxLength={200} disabled={!editable} placeholder="Write a message…"
                     onChange={(e) => setForm({ ...form, placeholder: e.target.value })} />
            </label>
          </div>
          <label className="field">
            <span className="field-label">Welcome message</span>
            <textarea rows={2} value={form.welcome ?? ""} maxLength={2000} disabled={!editable}
                      placeholder="Shown first, from the assistant (not sent to the workflow)"
                      onChange={(e) => setForm({ ...form, welcome: e.target.value })} />
          </label>
          <fieldset className="stack tight" disabled={!editable || busy}>
            <legend>Voice and spoken replies</legend>
            {profile ? <>
              <span className="small-text">Workflow v{inst.resolved_version} · {profile.modes.join(" / ")} · {profile.captions} captions</span>
              <label>Start in <select value={form.default_mode ?? ""} onChange={e =>
                setForm({ ...form, default_mode: (e.target.value || undefined) as ChatSettings["default_mode"] })}>
                <option value="">Workflow default ({profile.default_mode})</option>
                {profile.modes.map(m => <option key={m}>{m}</option>)}
              </select></label>
              {needsSpeech && <span className="small-text">Kokoro · {profile.voice} · {profile.speed}×
                {profile.modes.includes("Avatar") && " · " + profile.avatar_preset + " avatar"}</span>}
              <span className="field-help">Edit allowed modes, voice, microphone and avatar in the workflow builder.</span>
            </> : <>
            <label><input type="checkbox" checked={speech.microphone}
              onChange={e => changeSpeech({ microphone: e.target.checked })} /> Offer microphone input (requires Faster-Whisper)</label>
            {speech.microphone && <label><input type="checkbox" checked={speech.vad}
              onChange={e => changeSpeech({ vad: e.target.checked })} /> Filter silence with Silero VAD</label>}
            <label><input type="checkbox" checked={speech.enabled}
              onChange={e => changeSpeech({ enabled: e.target.checked })} /> Offer audio for completed replies (requires Kokoro)</label>
            {speech.enabled && <div className="row" style={{ flexWrap: "wrap" }}>
              <label>Voice <select value={speech.voice} onChange={e => changeSpeech({ voice: e.target.value as SpeechSettings["voice"] })}>
                <option value="af_heart">Heart</option><option value="af_bella">Bella</option><option value="am_adam">Adam</option>
              </select></label>
              <label>Speed {speech.speed}× <input type="range" min="0.5" max="2" step="0.1" value={speech.speed}
                onChange={e => changeSpeech({ speed: Number(e.target.value) })} /></label>
              <label><input type="checkbox" checked={speech.avatar}
                onChange={e => changeSpeech({ avatar: e.target.checked })} /> Offer 3D avatar</label>
            </div>}
            </>}
            {needsBindings && bindings && <>
              {(["tts", "stt"] as const).map((kind, i) => {
                const key = kind === "tts" ? "tts_binding" : "stt_binding";
                const required = kind === "tts" ? needsSpeech : needsMic;
                if (!required) return null;
                return <label key={kind}>{i ? "Recognition" : "Speech synthesis"} <select value={form[key] ?? ""}
                  onChange={e => { setBindings({ ...bindings, healthy: undefined }); setForm({ ...form, [key]: e.target.value || undefined }); }}>
                  <option value="">{i ? "Faster-Whisper" : "Kokoro"} (deployment default)</option>
                  {bindings[kind].map(k => <option key={k}>{k}</option>)}
                  {form[key] && !bindings[kind].includes(form[key]!) && <option value={form[key]}>Missing binding</option>}
                </select> {bindings.healthy && <span role="status">{bindings.healthy[i] ? "Available" : "Unavailable · check deployment"}</span>}</label>;
              })}
              <button type="button" className="small" disabled={busy} onClick={async () => {
                setBusy(true);
                try { setBindings(await api.post<typeof bindings>(`/instances/${inst.id}/chat-services?probe=true`, form)); }
                catch (e) { setError(e); } finally { setBusy(false); }
              }}>Test services</button>
            </>}
          </fieldset>
          {editable && (
            <div className="row">
              <button className="primary" disabled={!dirty || busy} onClick={() => put({ chat_settings: form }, "Saved")}>Save</button>
            </div>
          )}

          {inst.chat_enabled && <div className="stack tight chat-public">
            <div className="row">
              <strong className="small-text">Visitors</strong>
              <span className="spacer" />
              {editable && !inst.chat_key && (
                <button className="small" disabled={busy}
                        onClick={() => act(() => api.post<Instance>(`/instances/${inst.id}/chat-key`))}>
                  <Icon name="link" /> Open to visitors
                </button>
              )}
              {editable && inst.chat_key && (
                <>
                  <button className="ghost small" disabled={busy} onClick={() => {
                    if (confirm("Change the link? The current page link and widget stop working.")) {
                      act(() => api.post<Instance>(`/instances/${inst.id}/chat-key`), "New link made");
                    }
                  }}>Change link</button>
                  <button className="danger ghost small" disabled={busy} onClick={() => {
                    if (confirm("Close the assistant to visitors? Its page and widget stop working.")) {
                      act(() => api.del(`/instances/${inst.id}/chat-key`).then(() => api.get<Instance>(`/instances/${inst.id}`)));
                    }
                  }}>Close to visitors</button>
                </>
              )}
            </div>
            {!inst.chat_key ? (
              <span className="small-text muted">
                Only signed-in users can chat. Open it to visitors for a public page and a widget for your website
                (anyone with the link can chat, without signing in, and runs go as the owner).
              </span>
            ) : (
              <>
                <div className="row small-text">
                  <span className="muted">Page</span>
                  <a href={page} target="_blank" rel="noreferrer" style={{ wordBreak: "break-all" }}>{page}</a>
                  <button className="ghost small" onClick={() => copy(page)}>Copy</button>
                </div>
                <div className="row small-text">
                  <span className="muted">Widget: paste before <code>&lt;/body&gt;</code> on your site</span>
                  <span className="spacer" />
                  <button className="ghost small" onClick={() => copy(widget)}>Copy</button>
                </div>
                <pre className="code small-text">{widget}</pre>
              </>
            )}
          </div>}
        </div>
      )}
      <ErrorText error={error} />
    </section>
  );
}
