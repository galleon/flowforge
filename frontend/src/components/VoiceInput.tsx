import { createPortal } from "react-dom";
import { Icon } from "./ui";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { capture, releaseMic, VoiceError, type Transcript, type Transcribe } from "./voice";

export interface VoiceProps {
  slot: HTMLDivElement | null;
  transcribe: Transcribe;
  blocked: boolean;
  hasDraft: boolean;
  onBusy: (busy: boolean) => void;
  onTranscript: (result: Transcript, send: boolean) => void;
}

interface Props extends VoiceProps {
  interrupt: () => void;
  direct: boolean;
}

export function VoiceInput({ slot, transcribe, blocked, hasDraft, interrupt, direct, onBusy, onTranscript }: Props) {
  const request = useRef<AbortController | null>(null);
  const finish = useRef<(() => void) | null>(null);
  const pressed = useRef<number | null>(null);
  const [phase, setPhase] = useState<"idle" | "opening" | "recording" | "processing">("idle");
  const [notice, setNotice] = useState("");
  const [review, setReview] = useState("");
  useEffect(() => { if (!hasDraft) setReview(""); }, [hasDraft]);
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

  useLayoutEffect(() => {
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
    try {
      const { pcm, reachedLimit } = await capture(signal, stop => {
        setSeconds(0);
        setPhase("recording");
        finish.current = () => {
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
      const send = direct && !reachedLimit;
      setReview(send ? "" : [result.language?.toUpperCase(), "Review the message before sending."].filter(Boolean).join(" · "));
      onTranscript(result, send);
    } catch (error) {
      if (!signal.aborted) setNotice(error instanceof DOMException && error.name === "NotAllowedError"
        ? "Microphone permission denied. You can still type."
        : error instanceof VoiceError ? error.message : "Microphone unavailable. You can still type.");
    } finally {
      if (request.current === controller) cancel();
    }
  }

  function toggle() {
    if (finish.current) finish.current();
    else if (!request.current) void begin();
  }

  const label = phase === "recording" ? direct ? "Finish & send" : "Finish recording"
    : phase === "opening" ? "Opening mic…" : phase === "processing" ? "Transcribing…" : "Push to talk";
  const feedback = phase === "idle" ? notice || (hasDraft && review) || (direct ? "Release to send. For a draft, choose Text." : "")
    : phase === "recording" ? "Recording" : label;
  const controls = <>
    <button type="button" className="mic-button" aria-label={label}
      title={phase === "idle" && !direct ? "Push to talk · Hold or tap to dictate" : label}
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
        releaseMic(start === null ? null : performance.now() - start, finish.current, () => {
          cancel();
          // Often the hand let go to answer the permission prompt: say what happened.
          setNotice("Released before the microphone was ready. Hold the button again to talk.");
        });
      }}
      onPointerCancel={cancel}
      onClick={e => { if (e.detail === 0) toggle(); }}
      onKeyDown={e => { if (e.key === "Escape") cancel(); }}>
      {phase === "recording" ? <span className="mic-stop" /> : <Icon name="mic" size={slot ? 19 : 30} />}
    </button>
    {feedback && <div className="mic-feedback small-text">
      <span role="status">{feedback}</span>
      {phase === "recording" && <span aria-hidden="true">{seconds}s / 30s</span>}
      {phase !== "idle" && <button type="button" className="small" onClick={cancel}>Cancel</button>}
    </div>}
  </>;
  // Keep the recorder tied to playback even when its controls live in the composer.
  return slot ? createPortal(controls, slot) : controls;
}
