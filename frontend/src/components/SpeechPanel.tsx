import { loadAvatar } from "./avatar";
import { useEffect, useRef, useState } from "react";
import { VoiceInput, type VoiceProps } from "./VoiceInput";
import type { Conversation, SpeechSettings } from "../api";
import { claimReply, completed, fetchSpeech, Player, type Visitor } from "./speech";

export type SpeechMode = "Text" | "Audio" | "Avatar" | "Voice";

interface Props {
  mode: [SpeechMode, (value: SpeechMode) => void];
  conversation: Conversation | null;
  showText: boolean;
  setShowText: (show: boolean) => void;
  settings: SpeechSettings;
  voice: VoiceProps;
  visitor?: Visitor;
}

export function SpeechPanel({ mode: [selected, select], showText, setShowText, settings, voice, conversation, visitor }: Props) {
  const mode = !settings.enabled ? "Text" : selected === "Avatar" && !settings.avatar ? "Audio"
    : selected === "Voice" && !settings.microphone ? "Text" : selected;
  const [recording, setRecording] = useState(false);
  const [player] = useState(() => new Player());
  const [status, setStatus] = useState("");
  useEffect(() => {
    if (mode === "Voice" && status.startsWith("Audio unavailable")) setShowText(true);
  }, [status, mode, setShowText]);
  const [renderState, setRenderState] = useState("");
  const container = useRef<HTMLDivElement>(null);
  const messages = conversation?.messages ?? [];
  const last = messages.at(-1);
  const pendingId = useRef<string | undefined>(undefined);
  const [seen] = useState(() => new Set(messages.flatMap(m => completed(m) ?? [])));
  const play = (id: string) => {
    if (conversation) void player.play(signal => fetchSpeech(conversation.id, id, signal, visitor), setStatus);
  };

  useEffect(() => () => player.dispose(), [player]);
  useEffect(() => {
    player.stop();
    setStatus("");
  }, [mode, player]);
  useEffect(() => {
    if (last?.status === "pending") {
      pendingId.current = last.id;
      player.stop();
      setStatus("");
    }
    const id = claimReply(seen, last);
    if (mode !== "Text" && id && pendingId.current === id) play(id);
  }, [last?.id, last?.status, mode]);

  useEffect(() => {
    if (mode !== "Avatar" || !container.current) return;
    const host = document.createElement("div");
    host.style.cssText = "width:100%;height:100%;position:relative";
    container.current.append(host);
    let cancelled = false;
    let dispose: (() => void) | undefined;
    setRenderState("Loading avatar…");
    void loadAvatar(host, () => cancelled).then(driver => {
      if (!driver) return;
      if (cancelled) return driver.dispose();
      player.avatar = driver;
      dispose = () => { player.avatar = undefined; driver.dispose(); };
      setRenderState("");
    }).catch(() => {
      if (!cancelled) {
        host.remove();
        setRenderState("Avatar unavailable. Audio and text are still available.");
      }
    });
    return () => { cancelled = true; dispose?.(); host.remove(); };
  }, [mode, player]);

  const pending = last?.status === "pending";
  const reply = completed(last);
  return <section className={mode === "Voice" && !showText ? "voice-panel" : undefined} aria-label="Spoken replies" style={{ padding: "6px 12px" }}>
    <div className="row" style={{ flexWrap: "wrap" }}>
      {settings.enabled && <label>Mode <select value={mode} onChange={e => select(e.target.value as SpeechMode)}>
        <option>Text</option><option>Audio</option>{settings.microphone && <option>Voice</option>}{settings.avatar && <option>Avatar</option>}
      </select></label>}
      {mode === "Voice" && <button className="small" type="button" onClick={() => setShowText(!showText)}>
        {showText ? "Hide text" : "Show text"}
      </button>}
      {settings.microphone && <VoiceInput key={mode} {...voice} direct={mode === "Voice"}
        onBusy={busy => { setRecording(busy); voice.onBusy(busy); }}
        interrupt={() => { player.stop(); setStatus(""); }} />}
      {mode !== "Text" && <>
        <button className="small" disabled={!reply || recording} onClick={() => reply && play(reply)}>Replay</button>
        <button className="small" disabled={!status || status.startsWith("Audio unavailable")}
          onClick={() => { player.stop(); setStatus(""); }}>Stop</button>
        <span role="status" className="small-text muted">{pending
          ? last.progress?.state === "waiting" ? "Waiting for approval" : "Working"
          : recording ? "" : status || "Ready"}</span>
      </>}
    </div>
    {mode === "Avatar" && <>
      {renderState && <span role="status" className="small-text">{renderState}</span>}
      <div ref={container} style={{ height: renderState.startsWith("Avatar unavailable") ? 0 : "min(36dvh, 340px)", overflow: "hidden" }} />
    </>}
  </section>;
}
