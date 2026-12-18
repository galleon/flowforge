import { loadAvatar } from "./avatar";
import { useEffect, useRef, useState } from "react";
import type { Conversation } from "../api";
import { claimReply, completed, fetchSpeech, Player, type Visitor } from "./speech";

export type SpeechMode = "Text" | "Audio" | "Avatar";

interface Props {
  mode: [SpeechMode, (value: SpeechMode) => void];
  conversation: Conversation | null;
  avatar: boolean;
  visitor?: Visitor;
}

export function SpeechPanel({ mode: [selected, select], avatar, conversation, visitor }: Props) {
  const mode = selected === "Avatar" && !avatar ? "Audio" : selected;
  const [player] = useState(() => new Player());
  const [status, setStatus] = useState("");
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
  return <section aria-label="Spoken replies" style={{ padding: "6px 12px" }}>
    <div className="row" style={{ flexWrap: "wrap" }}>
      <label>Replies <select value={mode} onChange={e => select(e.target.value as SpeechMode)}>
        <option>Text</option><option>Audio</option>{avatar && <option>Avatar</option>}
      </select></label>
      {mode !== "Text" && <>
        <button className="small" disabled={!reply} onClick={() => reply && play(reply)}>Replay</button>
        <button className="small" disabled={!status || status.startsWith("Audio unavailable")}
          onClick={() => { player.stop(); setStatus(""); }}>Stop</button>
        <span role="status" className="small-text muted">{pending
          ? last.progress?.state === "waiting" ? "Waiting for approval" : "Working"
          : status || "Ready"}</span>
      </>}
    </div>
    {mode === "Avatar" && <>
      {renderState && <span role="status" className="small-text">{renderState}</span>}
      <div ref={container} style={{ height: renderState.startsWith("Avatar unavailable") ? 0 : "min(28dvh, 260px)", overflow: "hidden" }} />
    </>}
  </section>;
}
