import { AvatarStage } from "./AvatarStage";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { VoiceInput, type VoiceProps } from "./VoiceInput";
import type { Assistant, Conversation, SpeechMode, SpeechSettings } from "../api";
import { claimReply, completed, fetchSegments, fetchSpeech, Player, type Visitor } from "./speech";

export type { SpeechMode };
export type Caption = { id: string; text: string };

export function useChatMode(assistant?: Assistant): Props["mode"] {
  const policy = assistant?.multimodal?.experience;
  const scope = policy ? assistant?.instance_id : undefined;
  const [choice, setChoice] = useState<{ scope?: string; mode: SpeechMode }>();
  const selected = choice?.scope === scope ? choice?.mode : undefined;
  const mode = policy ? (policy.allow_switch && selected && policy.modes.includes(selected)
    ? selected : policy.default_mode) : selected ?? "Text";
  return [mode, value => setChoice({ scope, mode: value })];
}

interface Props {
  mode: [SpeechMode, (value: SpeechMode) => void];
  conversation: Conversation | null;
  showText: boolean;
  setShowText: (show: boolean) => void;
  settings: SpeechSettings;
  setCaption: React.Dispatch<React.SetStateAction<Caption | null>>;
  voice: VoiceProps;
  visitor?: Visitor;
}

export function SpeechPanel({ mode: [selected, select], showText, setShowText, settings, voice, conversation, visitor, setCaption }: Props) {
  const mode = !settings.enabled ? "Text" : selected === "Avatar" && !settings.avatar ? "Audio"
    : selected === "Voice" && !settings.microphone ? "Text" : selected;
  const [recording, setRecording] = useState(false);
  const [player] = useState(() => new Player());
  const [status, setStatus] = useState("");
  useEffect(() => {
    if (mode === "Voice" && status.startsWith("Audio unavailable")) setShowText(true);
  }, [status, mode, setShowText]);
  const messages = conversation?.messages ?? [];
  const last = messages.at(-1);
  const hidden = useRef(false);
  const pendingId = useRef<string | undefined>(undefined);
  const [seen] = useState(() => new Set(messages.flatMap(m => completed(m) ?? [])));
  const policy = settings.experience;
  const stop = () => {
    player.stop();
    setStatus("");
    setCaption(null);
  };
  const play = (id: string, automatic = false) => {
    if (!conversation) return;
    const sync = automatic && policy?.captions === "synchronized";
    setCaption(sync ? { id, text: "" } : null);
    void player.play(signal => policy
      ? fetchSegments(conversation.id, id, signal, visitor)
      : fetchSpeech(conversation.id, id, signal, visitor), state => {
      setStatus(state);
      if (!state || state.startsWith("Audio unavailable")) setCaption(null);
    }, sync ? text => setCaption(current => current?.id === id ? { id, text } : current) : undefined);
  };

  useEffect(() => () => player.dispose(), [player]);
  useLayoutEffect(() => { stop(); }, [mode, player]);
  useEffect(() => {
    const hide = (event: MessageEvent) => {
      if (event.source !== window.parent) return;
      if (event.data?.type === "flowforge-chat:hidden") {
        hidden.current = true;
        stop();
      }
      if (event.data?.type === "flowforge-chat:shown") hidden.current = false;
    };
    window.addEventListener("message", hide);
    return () => window.removeEventListener("message", hide);
  }, [player]);
  useLayoutEffect(() => {
    if (last?.status === "pending") {
      pendingId.current = last.id;
      stop();
    }
    const id = claimReply(seen, last);
    if (!hidden.current && mode !== "Text" && id && pendingId.current === id) play(id, true);
  }, [last?.id, last?.status, mode]);

  const pending = last?.status === "pending";
  const reply = completed(last);
  return <section className={mode === "Voice" && !showText ? "voice-panel" : undefined} aria-label="Spoken replies" style={{ padding: "6px 12px" }}>
    <div className="row" style={{ flexWrap: "wrap" }}>
      {settings.enabled && (!policy || (policy.allow_switch && policy.modes.length > 1)) && <label>Mode <select value={mode} onChange={e => select(e.target.value as SpeechMode)}>
        {policy ? policy.modes.map(m => <option key={m}>{m}</option>) : <>
          <option>Text</option><option>Audio</option>{settings.microphone && <option>Voice</option>}{settings.avatar && <option>Avatar</option>}
        </>}
      </select></label>}
      {mode === "Voice" && <button className="small" type="button" onClick={() => setShowText(!showText)}>
        {showText ? "Hide text" : "Show text"}
      </button>}
      {settings.microphone && <VoiceInput key={mode} {...voice} direct={mode === "Voice"}
        onBusy={busy => { setRecording(busy); voice.onBusy(busy); }}
        interrupt={stop} />}
      {mode !== "Text" && <>
        <button className="small" disabled={!reply || recording} onClick={() => reply && play(reply)}>Replay</button>
        <button className="small" disabled={!status || status.startsWith("Audio unavailable")}
          onClick={stop}>Stop</button>
        <span role="status" className="small-text muted">{pending
          ? last.progress?.state === "waiting" ? "Waiting for approval" : "Working"
          : recording ? "" : status || "Ready"}</span>
      </>}
    </div>
    {mode === "Avatar" && <AvatarStage player={player} preset={policy?.avatar_preset} />}
  </section>;
}
