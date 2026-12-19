import { transcribe } from "../components/voice";
import type { SpeechMode } from "../components/SpeechPanel";
import { useEffect, useMemo, useRef, useState } from "react";
import { useParams, useSearchParams } from "react-router";
import { ApiError, uploadFile, type ArtifactRef, type Assistant, type Conversation } from "../api";
import { ChatView, useLiveConversation, type ChatFiles } from "../components/ChatView";
import { Icon } from "../components/ui";

/**
 * An assistant's public page, for visitors (no sign-in): /c/<key>. With ?embed=1 it is the widget's
 * panel (no page frame; its close button asks the host page to close it). The conversation and its
 * token are kept in this browser, so a visitor finds it again on the next visit.
 */
export function PublicChat() {
  const [mode, setMode] = useState<SpeechMode>("Text");
  const { key = "" } = useParams();
  const [search] = useSearchParams();
  const embed = search.get("embed") === "1";
  useEffect(() => {
    if (!embed) return;
    const onMessage = (event: MessageEvent) => {
      if (event.source === window.parent && event.data?.type === "flowforge-chat:hidden") setMode("Text");
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [embed]);
  const store = `ffchat:${key}`;
  const [assistant, setAssistant] = useState<Assistant>();
  const [unavailable, setUnavailable] = useState(false);
  const [saved, setSaved] = useState<{ id: string; token: string } | null>(() => read(store));
  const [conv, setConv] = useState<Conversation | null>(null);

  useEffect(() => {
    document.documentElement.classList.toggle("embedded", embed);
    call<Assistant>("GET", `/chat/${key}`).then((a) => {
      setAssistant(a);
      document.title = a.title;
    }, () => setUnavailable(true));
  }, [key, embed]);

  useEffect(() => {
    if (!saved) return setConv(null);
    call<Conversation>("GET", `/chat/${key}/conversations/${saved.id}`, saved.token).then(setConv, (e) => {
      if (e instanceof ApiError && e.status === 404) forget();
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, saved?.id]);

  const hdrs = useMemo(() => (saved ? { "X-Chat-Token": saved.token } : undefined), [saved]);
  const [live] = useLiveConversation(conv, saved && conv ? `/chat/${key}/conversations/${saved.id}/events` : null, hdrs);

  const forget = () => {
    starting.current = null;
    write(store, null);
    setSaved(null);
    setConv(null);
  };

  // Reuse the visitor token for files, dictation and the first send.
  const starting = useRef<Promise<{ id: string; token: string }> | null>(null);
  const ensure = async () => {
    if (saved) return saved;
    starting.current ??= call<Conversation>("POST", `/chat/${key}/conversations`).then((c) => {
      const s = { id: c.id, token: c.token! };
      write(store, s);
      return s;
    });
    const request = starting.current;
    try {
      return await request;
    } catch (error) {
      if (starting.current === request) starting.current = null;
      throw error;
    }
  };
  const ensureRef = useRef(ensure);
  ensureRef.current = ensure;

  const send = async (text: string, attachments: ArtifactRef[]) => {
    const s = await ensure();
    const updated = await call<Conversation>("POST", `/chat/${key}/conversations/${s.id}/messages`, s.token, { content: text, attachments });
    starting.current = null;
    setConv(updated);
    if (s !== saved) setSaved(s);
  };

  const files = useMemo<ChatFiles>(() => ({
    upload: async (file, onProgress) => {
      const s = await ensureRef.current();
      return uploadFile(file, onProgress, undefined, `/chat/${key}/conversations/${s.id}/files`, { "X-Chat-Token": s.token });
    },
    link: async (ref) => {
      const s = await ensureRef.current();
      return (await call<{ url: string }>("POST", `/chat/${key}/conversations/${s.id}/link`, s.token, { ref })).url;
    },
  }), [key]);

  const close = () => window.parent.postMessage({ type: "flowforge-chat:close" }, "*");

  if (unavailable) {
    return <div className="public-chat"><div className="public-chat-off muted">This assistant is not available.</div></div>;
  }
  if (!assistant) return <div className="public-chat" />;
  return (
    <div className={`public-chat${embed ? " embed" : ""}`}>
      <ChatView mode={[mode, setMode]} visitor={{ key, token: saved?.token }}
        key={saved?.id ?? "new"}
        assistant={assistant}
        conversation={live}
        transcribe={async (pcm, signal) => {
          const s = await ensure();
          return transcribe(s.id, pcm, signal, { key, token: s.token });
        }}
        onSend={send}
        files={files}
        autoFocus={!embed}
        header={
          <div className="chat-head">
            <strong className="ellipsis">{assistant.title}</strong>
            <span className="spacer" />
            {live && live.messages.length > 0 && (
              <button className="ghost small" onClick={forget} title="Start a new conversation">New conversation</button>
            )}
            {embed && <button className="ghost icon" aria-label="Close" onClick={close}><Icon name="x" /></button>}
          </div>
        }
      />
    </div>
  );
}

async function call<T>(method: string, path: string, token?: string, body?: unknown): Promise<T> {
  const h: Record<string, string> = {};
  if (token) h["X-Chat-Token"] = token;
  if (body !== undefined) h["Content-Type"] = "application/json";
  const res = await fetch(`/api${path}`, { method, headers: h, body: body === undefined ? undefined : JSON.stringify(body) });
  const text = await res.text();
  let data: any;
  try { data = text ? JSON.parse(text) : undefined; } catch { data = text; }
  if (!res.ok) throw new ApiError(res.status, data?.detail ?? text);
  return data as T;
}

function read(k: string): { id: string; token: string } | null {
  try {
    const v = JSON.parse(localStorage.getItem(k) || "null");
    return v && typeof v.id === "string" && typeof v.token === "string" ? v : null;
  } catch {
    return null;
  }
}

function write(k: string, v: { id: string; token: string } | null) {
  try {
    if (v) localStorage.setItem(k, JSON.stringify(v));
    else localStorage.removeItem(k);
  } catch {
    /* storage blocked: the conversation lasts as long as the page */
  }
}
