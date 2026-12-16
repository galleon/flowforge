import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Link } from "react-router";
import { readEvents, type Assistant, type ChatMessage, type Conversation } from "../api";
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

interface Props {
  assistant: Assistant;
  conversation: Conversation | null;
  onSend: (text: string) => Promise<void>;
  /** Signed-in users: errors and step details. */
  detailed?: boolean;
  /** Links to the runs (editors and admins). */
  runLinks?: boolean;
  header?: React.ReactNode;
  autoFocus?: boolean;
}

/** A conversation: the assistant's welcome, the messages, live progress, and the message box. */
export function ChatView({ assistant, conversation, onSend, detailed, runLinks, header, autoFocus }: Props) {
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<unknown>();
  const scroller = useRef<HTMLDivElement>(null);
  const box = useRef<HTMLTextAreaElement>(null);
  const messages = conversation?.messages ?? [];
  const pending = messages.some((m) => m.status === "pending");
  const last = messages[messages.length - 1];

  useLayoutEffect(() => {
    const el = scroller.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [messages.length, last?.status, last?.progress?.detail]);

  useEffect(() => {
    if (!pending && autoFocus !== false) box.current?.focus();
  }, [pending, autoFocus]);

  const send = async () => {
    const text = draft.trim();
    if (!text || sending || pending) return;
    setSending(true);
    setError(undefined);
    try {
      await onSend(text);
      setDraft("");
    } catch (e) {
      setError(e);
    } finally {
      setSending(false);
    }
  };

  return (
    <div className="chat">
      {header}
      <div className="chat-scroll" ref={scroller} aria-live="polite">
        <div className="chat-messages">
          {assistant.welcome && (
            <div className="chat-msg assistant"><div className="chat-bubble" dir="auto"><RichText text={assistant.welcome} /></div></div>
          )}
          {messages.map((m) => <Message key={m.id} m={m} detailed={detailed} runLinks={runLinks} />)}
          {!messages.length && !assistant.welcome && (
            <div className="chat-empty muted">{assistant.description || `Ask ${assistant.title} anything.`}</div>
          )}
        </div>
      </div>
      <form className="chat-composer" onSubmit={(e) => { e.preventDefault(); send(); }}>
        <ErrorText error={error} />
        <div className="chat-input">
          <textarea
            ref={box}
            rows={1}
            dir="auto"
            value={draft}
            maxLength={4000}
            aria-label="Message"
            placeholder={assistant.placeholder || "Write a message…"}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                e.preventDefault();
                send();
              }
            }}
          />
          <button type="submit" className="primary icon chat-send" disabled={!draft.trim() || sending || pending}
                  aria-label="Send" title={pending ? "The assistant is answering" : "Send (Enter)"}>
            <Icon name="send" />
          </button>
        </div>
      </form>
    </div>
  );
}

function Message({ m, detailed, runLinks }: { m: ChatMessage; detailed?: boolean; runLinks?: boolean }) {
  if (m.role === "user") {
    return <div className="chat-msg user"><div className="chat-bubble" dir="auto">{m.content}</div></div>;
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
