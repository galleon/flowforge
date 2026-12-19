import { useEffect, useRef, useState } from "react";
import { capture, type Transcript, type Transcribe } from "./voice";

export interface VoiceProps {
  transcribe: Transcribe;
  blocked: boolean;
  onBusy: (busy: boolean) => void;
  onTranscript: (result: Transcript, send: boolean) => void;
}

interface Props extends VoiceProps {
  interrupt: () => void;
  direct: boolean;
}

export function VoiceInput({ transcribe, blocked, interrupt, direct, onBusy, onTranscript }: Props) {
  const request = useRef<AbortController | null>(null);
  const finish = useRef<(() => void) | null>(null);
  const pressed = useRef<number | null>(null);
  const [phase, setPhase] = useState<"idle" | "opening" | "recording" | "processing">("idle");
  const [notice, setNotice] = useState("");
  const [seconds, setSeconds] = useState(0);
  useEffect(() => {
    if (phase !== "recording") return;
    const start = performance.now();
    const timer = window.setInterval(() => setSeconds(Math.floor((performance.now() - start) / 1000)), 1000);
    return () => window.clearInterval(timer);
  }, [phase]);

  function cancel() {
    request.current?.abort();
    request.current = null;
    finish.current = null;
    pressed.current = null;
    setPhase("idle");
    onBusy(false);
  }

  useEffect(() => {
    const hide = () => { if (document.hidden) cancel(); };
    const hiddenWidget = (e: MessageEvent) => {
      if (e.source === window.parent && e.data?.type === "flowforge-chat:hidden") cancel();
    };
    window.addEventListener("message", hiddenWidget);
    window.addEventListener("pagehide", cancel);
    document.addEventListener("visibilitychange", hide);
    return () => {
      window.removeEventListener("message", hiddenWidget);
      window.removeEventListener("pagehide", cancel);
      document.removeEventListener("visibilitychange", hide);
      cancel();
    };
  }, []);
  useEffect(() => { if (blocked) cancel(); }, [blocked]);

  async function begin() {
    if (blocked || request.current) return;
    const controller = new AbortController();
    request.current = controller;
    const signal = controller.signal;
    interrupt();
    setNotice("");
    onBusy(true);
    setPhase("opening");
    let explicitFinish = false;
    try {
      const pcm = await capture(signal, stop => {
        setSeconds(0);
        setPhase("recording");
        finish.current = () => {
          explicitFinish = true;
          finish.current = null;
          stop();
        };
      });
      signal.throwIfAborted();
      finish.current = null;
      setPhase("processing");
      const result = await transcribe(pcm, signal);
      signal.throwIfAborted();
      // The safety cut-off always produces a draft, even in Voice mode.
      const send = direct && explicitFinish;
      setNotice(send ? "" : [result.language?.toUpperCase(), "Review the message before sending."].filter(Boolean).join(" · "));
      onTranscript(result, send);
    } catch (error) {
      if (!signal.aborted) setNotice(error instanceof DOMException && error.name === "NotAllowedError"
        ? "Microphone permission denied. You can still type."
        : error instanceof Error && !(error instanceof DOMException) ? error.message : "Microphone unavailable. You can still type.");
    } finally {
      if (request.current === controller) cancel();
    }
  }

  function toggle() {
    if (finish.current) finish.current();
    else if (!request.current) void begin();
  }

  return <>
    <button type="button" className="small mic-button"
      disabled={blocked || phase === "processing"} aria-pressed={phase === "recording"}
      onPointerDown={e => {
        if (!e.isPrimary || e.button !== 0 || request.current) return;
        e.currentTarget.setPointerCapture(e.pointerId);
        pressed.current = performance.now();
        void begin();
      }}
      onPointerUp={e => {
        if (!e.isPrimary || e.button !== 0) return;
        const start = pressed.current;
        pressed.current = null;
        if (start === null || performance.now() - start >= 350) {
          if (finish.current) finish.current();
          else if (phase === "opening") cancel();
        }
      }}
      onPointerCancel={cancel}
      onClick={e => { if (e.detail === 0) toggle(); }}
      onKeyDown={e => { if (e.key === "Escape") cancel(); }}>
      {phase === "recording" ? direct ? "Finish & send" : "Finish recording"
        : phase === "opening" ? "Opening mic…" : phase === "processing" ? "Transcribing…" : "Push to talk"}
    </button>
    {phase !== "idle" && <button className="small" onClick={cancel}>Cancel</button>}
    {phase === "recording" && <span className="small-text" aria-hidden="true">{seconds}s / 30s</span>}
    <span role="status" className="muted small-text">
      {phase === "recording" ? "Recording" : phase === "idle" && (notice ||
        (direct ? "Release to send. For a draft, choose Text." : "Hold or tap to dictate an editable draft."))}
    </span>
  </>;
}
