import { AvatarStage } from "./AvatarStage";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { VoiceInput, type VoiceProps } from "./VoiceInput";
import type { Assistant, Conversation, SpeechMode, SpeechSettings } from "../api";
import { claimReply, completed, fetchSegments, fetchSpeech, Player, type Visitor } from "./speech";

export type { SpeechMode };
export type Caption = { id: string; text: string };

export function useChatMode(assistant?: Assistant) {
  const policy = assistant?.multimodal?.experience;
  const scope = policy ? assistant?.instance_id : undefined;
  const [choice, setChoice] = useState<{ scope?: string; mode: SpeechMode }>();
  const select = useCallback((mode: SpeechMode) => setChoice({ scope, mode }), [scope]);
  const [muted, setMuted] = useState(false);
  const preferred = choice?.scope === scope ? choice?.mode : undefined;
  const selected = policy
    ? policy.allow_switch && preferred && policy.modes.includes(preferred) ? preferred : policy.default_mode
    : preferred ?? "Text";
  return { selected, select, muted, setMuted };
}

interface Props {
  mode: ReturnType<typeof useChatMode>;
  header?: React.ReactNode;
  conversation: Conversation | null;
  showText: boolean;
  setShowText: (show: boolean) => void;
  settings: SpeechSettings;
  setCaption: React.Dispatch<React.SetStateAction<Caption | null>>;
  voice: VoiceProps;
  visitor?: Visitor;
}

export function SpeechPanel({ header, mode: { selected, select, muted, setMuted }, showText, setShowText, settings, voice, conversation, visitor, setCaption }: Props) {
  const mode = !settings.enabled ? "Text" : selected === "Avatar" && !settings.avatar ? "Audio"
    : selected === "Voice" && !settings.microphone ? "Text" : selected;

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
  const play = (id: string) => {
    if (!conversation) return;
    const sync = policy?.captions === "synchronized";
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
    if (!muted && !hidden.current && mode !== "Text" && id && pendingId.current === id) play(id);
  }, [last?.id, last?.status, mode, muted]);

  const modes = policy ? (policy.allow_switch ? policy.modes : [])
    : ["Text", "Audio", ...(settings.avatar ? ["Avatar"] : []), ...(settings.microphone ? ["Voice"] : [])];
  const speaking = status === "Speaking";
  const failed = status.startsWith("Audio unavailable");
  const soundLabel = muted ? "Unmute replies" : "Mute replies";
  return <>
    <div className="chat-head">
      {header}
      <div className="speech-actions">
        {modes.length > 1 && settings.enabled && <details>
          <summary aria-label="Chat options" title="Chat options">•••</summary>
          <div className="speech-options">
            {modes.map(m =>
              <button type="button" className="ghost small" key={m} aria-pressed={mode === m}
                onClick={e => { select(m as SpeechMode); e.currentTarget.closest("details")?.removeAttribute("open"); }}>{m}</button>)}
          </div>
        </details>}
        {mode === "Voice" && !muted && <button className="ghost small" type="button" onClick={() => setShowText(!showText)}>
          {showText ? "Hide text" : "Show text"}
        </button>}
        {speaking && <button type="button" className="ghost icon speech-stop" aria-label="Stop speaking" title="Stop speaking"
          onClick={() => { stop(); if (mode === "Voice") setShowText(true); }}>
          <span aria-hidden="true"><i /><i /><i /></span>
        </button>}
        {mode !== "Text" && <button type="button" className="ghost icon" aria-label={soundLabel} title={soundLabel}
          onClick={() => {
            if (!muted) { stop(); if (mode === "Voice") setShowText(true); }
            setMuted(!muted);
          }}>
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8"
            strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M3 9h4l5-4v14l-5-4H3z" />
            <path d={muted ? "M16 10l5 5m0-5-5 5" : "M16 9a5 5 0 0 1 0 6m3-9a9 9 0 0 1 0 12"} />
          </svg>
        </button>}
      </div>
    </div>
    <section className={mode === "Voice" && !showText ? "voice-panel" : undefined} aria-label="Spoken replies">
      {settings.microphone && <div className="row"><VoiceInput key={mode} {...voice} direct={mode === "Voice"} interrupt={stop} /></div>}
      {(failed || status === "Loading avatar") && <span role="status" className="small-text">{status}</span>}
      {mode === "Avatar" && <AvatarStage player={player} preset={policy?.avatar_preset} />}
    </section>
  </>;
}
