import type { Transcribe } from "./voice";
import { SpeechPanel, type Caption, type useChatMode } from "./SpeechPanel";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Link } from "react-router";
import { readEvents, type ArtifactRef, type Assistant, type ChatMessage, type Conversation } from "../api";
import { RichText } from "../lib/richText";
import { ErrorText, Icon } from "./ui";

/**
 * Follow a conversation live: its snapshot, then each message as it is created or settled.
 * Reconnects after a broken stream (the snapshot brings it up to date).
 */
export function useLiveConversation(conv: Conversation | null, eventsPath: string | null, hdrs?: HeadersInit) {
  const [live, setLive] = useState<Conversation | null>(conv);
  useEffect(() => setLive(conv), [conv]);
  const hdrsKey = JSON.stringify(hdrs ?? null);
  useEffect(() => {
    if (!eventsPath) return;
    const ctrl = new AbortController();
    let retry: ReturnType<typeof setTimeout> | undefined;
    const connect = async () => {
      try {
        await readEvents(eventsPath, (e) => {
          if (ctrl.signal.aborted) return;
          if (e.event === "snapshot") setLive(e.data as Conversation);
          else if (e.event === "message") {
            const m = e.data as ChatMessage;
            setLive((c) => {
              if (!c) return c;
              const i = c.messages.findIndex((x) => x.id === m.id);
              const messages = i < 0 ? [...c.messages, m] : c.messages.map((x, j) => (j === i ? m : x));
              return { ...c, messages };
            });
          }
        }, ctrl.signal, hdrs);
      } catch {
        /* reconnect below */
      }
      if (!ctrl.signal.aborted) retry = setTimeout(connect, 2000);
    };
    connect();
    return () => {
      ctrl.abort();
      clearTimeout(retry);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [eventsPath, hdrsKey]);
  return [live, setLive] as const;
}

/** Files in a conversation: upload one (creating the conversation if needed), and a link to open one. */
export interface ChatFiles {
  upload: (file: File, onProgress: (fraction: number) => void) => Promise<ArtifactRef>;
  link: (ref: ArtifactRef) => Promise<string>;
}

interface Attaching {
  id: number;
  name: string;
  image: string | null; // a local preview (object URL)
  progress: number;
  ref?: ArtifactRef;
  error?: string;
}

const MAX_FILES = 5;

/** As the API checks it: MIME types, image/*, or extensions. */
export function fileTypeOk(file: { name: string; type: string }, allowed: string[]): boolean {
  const name = file.name.toLowerCase(), type = (file.type || "").toLowerCase();
  return allowed.some((a) => {
    a = a.trim().toLowerCase();
    return a.startsWith(".") ? name.endsWith(a) : a.endsWith("/*") ? type.startsWith(a.slice(0, -1)) : a === type;
  });
}

interface Props {
  mode: ReturnType<typeof useChatMode>;
  visitor?: { key: string; token?: string };
  assistant: Assistant;
  conversation: Conversation | null;
  transcribe: Transcribe;
  onSend: (text: string, attachments: ArtifactRef[]) => Promise<void>;
  /** Attaching and opening files (when the assistant takes them). */
  files?: ChatFiles;
  /** Signed-in users: errors and step details. */
  detailed?: boolean;
  /** Links to the runs (editors and admins). */
  runLinks?: boolean;
  header?: React.ReactNode;
  autoFocus?: boolean;
}

/** A conversation: the assistant's welcome, the messages, live progress, and the message box. */
export function ChatView({ mode, visitor, assistant, conversation, onSend, transcribe, files, detailed, runLinks, header, autoFocus }: Props) {
  const [caption, setCaption] = useState<Caption | null>(null);
  const [draft, setDraft] = useState("");
  const [attached, setAttached] = useState<Attaching[]>([]);
  const [dragging, setDragging] = useState(false);
  const picker = useRef<HTMLInputElement>(null);
  const canAttach = !!(files && assistant.accepts_files);
  const uploading = attached.some((a) => !a.ref && !a.error);
  const ready = attached.filter((a) => a.ref);
  const [showText, setShowText] = useState(false);
  const [micSlot, setMicSlot] = useState<HTMLDivElement | null>(null);
  const [recording, setRecording] = useState(false);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<unknown>();
  const scroller = useRef<HTMLDivElement>(null);
  const box = useRef<HTMLTextAreaElement>(null);
  const messages = conversation?.messages ?? [];
  const pending = messages.some((m) => m.status === "pending");
  const last = messages[messages.length - 1];
  const voiceMode = mode.selected === "Voice" && assistant.multimodal?.microphone && assistant.multimodal.enabled;
  const waiting = last?.status === "pending" && last.progress?.state === "waiting";
  const voiceOnly = !waiting && voiceMode && !mode.muted && !showText && !draft && !attached.length && !error && last?.status !== "failed";

  useLayoutEffect(() => {
    const el = scroller.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [messages.length, last?.status, last?.progress?.detail, voiceOnly, caption?.text]);

  useEffect(() => {
    if (!voiceMode && !pending && autoFocus !== false) box.current?.focus();
  }, [pending, autoFocus, voiceMode]);

  const update = (id: number, change: Partial<Attaching>) =>
    setAttached((list) => list.map((a) => (a.id === id ? { ...a, ...change } : a)));
  const drop = (id: number) => setAttached((list) => {
    const a = list.find((x) => x.id === id);
    if (a?.image) URL.revokeObjectURL(a.image);
    return list.filter((x) => x.id !== id);
  });

  const attach = (chosen: FileList | File[]) => {
    if (!canAttach || !files) return;
    const types = assistant.file_types ?? [];
    const maxMb = assistant.max_file_mb || 20;
    if (recording) return;
    let room = MAX_FILES - attached.length;
    for (const file of Array.from(chosen)) {
      const id = Math.random();
      const image = file.type.startsWith("image/") ? URL.createObjectURL(file) : null;
      const item: Attaching = { id, name: file.name, image, progress: 0 };
      if (room-- <= 0) item.error = `at most ${MAX_FILES} files per message`;
      else if (types.length && !fileTypeOk(file, types)) item.error = "this type of file is not accepted";
      else if (file.size > maxMb * 1024 * 1024) item.error = `larger than ${maxMb} MB`;
      setAttached((list) => [...list, item]);
      if (item.error) continue;
      files.upload(file, (f) => update(id, { progress: f })).then(
        (ref) => update(id, { ref, progress: 1 }),
        (e) => update(id, { error: (e as Error).message }),
      );
    }
  };

  /** True once the message is sent. */
  const send = async (message = draft): Promise<boolean> => {
    const text = message.trim();
    if ((!text && !ready.length) || sending || pending || uploading) return false;
    setSending(true);
    setError(undefined);
    try {
      await onSend(text, ready.map((a) => a.ref!));
      setDraft("");
      attached.forEach((a) => a.image && URL.revokeObjectURL(a.image));
      setAttached([]);
      return true;
    } catch (e) {
      setError(e);
      return false;
    } finally {
      setSending(false);
    }
  };

  return (
    <div className={`chat${dragging ? " dragging" : ""}`}
      onDragOver={canAttach ? (e) => { if (e.dataTransfer.types.includes("Files")) { e.preventDefault(); setDragging(true); } } : undefined}
      onDragLeave={canAttach ? (e) => { if (e.currentTarget === e.target) setDragging(false); } : undefined}
      onDrop={canAttach ? (e) => { e.preventDefault(); setDragging(false); attach(e.dataTransfer.files); } : undefined}>
      <div>
        {assistant.multimodal && (assistant.multimodal.enabled || assistant.multimodal.microphone) ?
          <SpeechPanel header={header} mode={mode} setCaption={setCaption} showText={showText} setShowText={setShowText} visitor={visitor} conversation={conversation} settings={assistant.multimodal}
            voice={{
              slot: voiceOnly ? null : micSlot, hasDraft: !!draft,
              transcribe, onBusy: setRecording, blocked: pending || sending || !!draft || !!attached.length,
              onTranscript: ({ text }, direct) => {
                // Sent straight away in Voice mode; kept as a draft only if that fails.
                if (direct) void send(text).then((ok) => { if (!ok) setDraft(text); });
                else { setDraft(text); if (voiceMode) setShowText(true); box.current?.focus(); }
              },
            }} /> : <div className="chat-head">{header}</div>}
      </div>
      <div className="chat-scroll" hidden={!!voiceOnly} ref={scroller} aria-live="polite">
        <div className="chat-messages">
          {assistant.welcome && (
            <div className="chat-msg assistant"><div className="chat-bubble" dir="auto"><RichText text={assistant.welcome} /></div></div>
          )}
          {messages.map(m => caption?.id === m.id && m === last && m.status === "done" ? (
            <div className="chat-msg assistant" key={m.id}>
              <div className="chat-bubble" dir="auto">{caption.text || "…"}</div>
            </div>
          ) : <Message key={m.id} m={m} detailed={detailed} runLinks={runLinks} link={files?.link} />)}
          {!messages.length && !assistant.welcome && (
            <div className="chat-empty muted">{assistant.description || `Ask ${assistant.title} anything.`}</div>
          )}
        </div>
      </div>
      <form style={voiceOnly ? { display: "none" } : undefined} className="chat-composer" onSubmit={(e) => { e.preventDefault(); send(); }}>
        <ErrorText error={error} />
        {attached.length > 0 && (
          <div className="chat-attaching" aria-label="Files to send">
            {attached.map((a) => (
              <div key={a.id} className={`chat-chip${a.error ? " failed" : ""}`} title={a.error ?? a.name}>
                {a.image ? <img src={a.image} alt="" /> : <Icon name="file" size={14} />}
                <span className="ellipsis">{a.name}</span>
                {a.error ? <span className="small-text">{a.error}</span>
                  : !a.ref && <span className="faint small-text">{Math.round(a.progress * 100)}%</span>}
                <button type="button" className="ghost icon small" aria-label={`Remove ${a.name}`} onClick={() => drop(a.id)}><Icon name="x" size={12} /></button>
              </div>
            ))}
          </div>
        )}
        <div className="chat-input">
          {canAttach && (
            <>
              <button type="button" className="ghost icon chat-attach" aria-label="Attach files or photos" title="Attach files or photos"
                      disabled={recording || attached.length >= MAX_FILES} onClick={() => picker.current?.click()}>
                <Icon name="paperclip" />
              </button>
              <input ref={picker} type="file" multiple hidden accept={(assistant.file_types ?? []).join(",")}
                     onChange={(e) => { if (e.target.files) attach(e.target.files); e.target.value = ""; }} />
            </>
          )}
          <textarea
            ref={box}
            rows={1}
            dir="auto"
            readOnly={recording}
            value={draft}
            maxLength={4000}
            aria-label="Message"
            placeholder={assistant.placeholder || "Write a message…"}
            onChange={(e) => setDraft(e.target.value)}
            onPaste={canAttach ? (e) => { if (e.clipboardData.files.length) { e.preventDefault(); attach(e.clipboardData.files); } } : undefined}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                send();
              }
            }}
          />
          {assistant.multimodal?.microphone && <div className="chat-mic" ref={setMicSlot} />}
          <button type="submit" className="primary icon chat-send" disabled={recording || (!draft.trim() && !ready.length) || sending || pending || uploading}
                  aria-label="Send" title={pending ? "The assistant is answering" : uploading ? "Uploading…" : "Send (Enter)"}>
            <Icon name="send" />
          </button>
        </div>
      </form>
    </div>
  );
}

function Message({ m, detailed, runLinks, link }: { m: ChatMessage; detailed?: boolean; runLinks?: boolean; link?: ChatFiles["link"] }) {
  if (m.role === "user") {
    return (
      <div className="chat-msg user">
        {!!m.attachments?.length && (
          <div className="chat-files">{m.attachments.map((f) => <Attachment key={f.$artifact} f={f} link={link} />)}</div>
        )}
        {m.content && <div className="chat-bubble" dir="auto">{m.content}</div>}
      </div>
    );
  }
  if (m.status === "pending") {
    const waiting = m.progress?.state === "waiting";
    return (
      <div className="chat-msg assistant">
        <div className={`chat-bubble chat-progress${waiting ? " waiting" : ""}`}>
          {waiting ? <Icon name="clock" /> : <span className="chat-dots" aria-hidden><i /><i /><i /></span>}
          <span>{m.progress?.detail || (waiting ? "Waiting for approval" : "Working…")}</span>
          {runLinks && m.run_id && <Link to={`/runs/${m.run_id}`} className="chat-run">run</Link>}
        </div>
      </div>
    );
  }
  return (
    <div className="chat-msg assistant">
      <div className={`chat-bubble${m.status === "failed" ? " failed" : ""}`} dir="auto">
        {m.status === "failed" && !detailed ? m.content : m.status === "failed" ? (
          <span><Icon name="alert" /> No answer: {m.error || "the run failed"}</span>
        ) : <RichText text={m.content} />}
      </div>
      {runLinks && m.run_id && (
        <div className="chat-meta"><Link to={`/runs/${m.run_id}`}>View run</Link></div>
      )}
    </div>
  );
}

/** A file sent in the conversation: a photo shows as a thumbnail, other files as a chip; both open it. */
function Attachment({ f, link }: { f: ArtifactRef; link?: ChatFiles["link"] }) {
  const name = f.filename || f.$artifact.split("/").pop() || "file";
  const image = (f.content_type ?? "").startsWith("image/");
  const [src, setSrc] = useState<string | null>(null);
  const [gone, setGone] = useState(false);
  useEffect(() => {
    if (!image || !link) return;
    let off = false;
    link(f).then((u) => !off && setSrc(u), () => !off && setGone(true));
    return () => { off = true; };
  }, [f.$artifact, image, link]); // eslint-disable-line react-hooks/exhaustive-deps
  const open = async () => {
    try {
      window.open(await link!(f), "_blank", "noopener");
    } catch {
      setGone(true);
    }
  };
  if (gone) return <span className="chat-chip gone" title="This file was removed"><Icon name="file" size={14} /> <span className="ellipsis">{name}</span></span>;
  if (image && src) {
    return <button type="button" className="chat-photo" onClick={open} title={name}><img src={src} alt={name} /></button>;
  }
  return (
    <button type="button" className="chat-chip" onClick={link ? open : undefined} disabled={!link} title={name}>
      <Icon name={image ? "eye" : "file"} size={14} /> <span className="ellipsis">{name}</span>
    </button>
  );
}
