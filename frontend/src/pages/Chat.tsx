import { transcribe } from "../components/voice";
import type { SpeechMode } from "../components/SpeechPanel";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router";
import { api, uploadFile, type ArtifactRef, type Assistant, type Conversation, type ConversationSummary } from "../api";
import { ChatView, useLiveConversation, type ChatFiles } from "../components/ChatView";
import { Empty, ErrorText, Icon, timeAgo } from "../components/ui";
import { atLeast, useAuth } from "../auth";

/** Chat with the assistants (chat-enabled instances): /chat?assistant=<instance id>, /chat/<conversation id>. */
export function Chat() {
  const mode = useState<SpeechMode>("Text");
  const { id } = useParams();
  const [search] = useSearchParams();
  const navigate = useNavigate();
  const [assistants, setAssistants] = useState<Assistant[]>();
  const [history, setHistory] = useState<ConversationSummary[]>([]);
  const [conv, setConv] = useState<Conversation | null>(null);
  const [error, setError] = useState<unknown>();
  const { user } = useAuth();

  const loadHistory = useCallback(() => api.get<ConversationSummary[]>("/conversations").then(setHistory, () => {}), []);
  useEffect(() => {
    api.get<Assistant[]>("/assistants").then(setAssistants, setError);
    loadHistory();
  }, [loadHistory]);

  const chosen = search.get("assistant");
  const route = useRef(0);
  // Files and dictation can need a conversation before the first send. It belongs to this chat
  // only: a new chat, even with the same assistant, never reuses it.
  const started = useRef<{ assistant: string; conv: Promise<Conversation> } | null>(null);

  useEffect(() => {
    const version = route.current;
    setError(undefined);
    if (!id) return setConv(null);
    api.get<Conversation>(`/conversations/${id}`).then(
      result => { if (version === route.current) setConv(result); },
      e => { if (version === route.current) { setConv(null); setError(e); } },
    );
  }, [id]);

  // Both the fetched conversation and the stream snapshot can lag navigation.
  const active = conv?.id === id ? conv : null;
  const [snapshot] = useLiveConversation(active, active ? `/conversations/${active.id}/events` : null);
  const live = snapshot?.id === id ? snapshot : null;
  const lastStatus = live?.messages[live.messages.length - 1]?.status;
  useEffect(() => { if (lastStatus === "done") loadHistory(); }, [lastStatus, loadHistory]);

  const assistant: Assistant | undefined = id ? live?.assistant
    : chosen ? assistants?.find((a) => a.instance_id === chosen) : assistants?.[0];

  // The chat on screen: a conversation, or a new chat with one assistant (ChatView's key too).
  // Picking the default assistant in the sidebar keeps the same chat, its draft and its files.
  const chat = id ?? `new-${assistant?.instance_id ?? ""}`;
  useLayoutEffect(() => {
    // Invalidate pending loads, sends and the pending conversation as soon as the chat changes.
    return () => { route.current++; started.current = null; };
  }, [chat]);

  const current = useRef<string | null>(null);
  current.current = live?.id ?? null;
  /** The conversation to use, and the pending one it came from (null for an open conversation). */
  const pending = useCallback(async () => {
    if (live) return { conv: live, request: null };
    const aid = assistant!.instance_id;
    if (started.current?.assistant !== aid) {
      started.current = { assistant: aid, conv: api.post<Conversation>("/conversations", { instance_id: aid }) };
    }
    const request = started.current;
    try {
      return { conv: await request.conv, request };
    } catch (error) {
      // A failed first dictation must not poison future sends.
      if (started.current === request) started.current = null;
      throw error;
    }
  }, [live, assistant]);
  const ensure = useCallback(async (): Promise<Conversation> => (await pending()).conv, [pending]);

  const send = async (text: string, attachments: ArtifactRef[]) => {
    const version = route.current;
    const { conv: c, request: mine } = await pending();
    if (version !== route.current) return;
    const updated = await api.post<Conversation>(`/conversations/${c.id}/messages`, { content: text, attachments });
    // The message is in: this pending conversation is done. Clear only our own, never another chat's.
    if (mine && started.current === mine) started.current = null;
    if (version !== route.current) return;
    if (c.id !== id) navigate(`/chat/${c.id}`, { replace: !id });
    setConv(updated);
    loadHistory();
  };

  const files = useMemo<ChatFiles>(() => ({
    upload: async (file, onProgress) => uploadFile(file, onProgress, undefined, `/conversations/${(await ensure()).id}/files`),
    link: async (ref) => {
      const cid = current.current ?? (started.current && (await started.current.conv).id);
      return (await api.post<{ url: string }>(`/conversations/${cid}/link`, { ref })).url;
    },
  }), [ensure]);

  const remove = async (cid: string) => {
    await api.del(`/conversations/${cid}`);
    setHistory((h) => h.filter((x) => x.id !== cid));
    if (cid === id) navigate(`/chat?assistant=${live?.assistant.instance_id ?? ""}`);
  };

  if (assistants && !assistants.length && !history.length) {
    return (
      <div className="page">
        <div className="page-head"><div><h1>Chat</h1></div></div>
        <Empty title="No assistant yet">
          <span>Turn chat on for an instance whose workflow takes a <code>message</code> parameter and gives a{" "}
            <code>reply</code> output: it becomes an assistant here.</span>
          <Link to="/instances">Instances</Link>
        </Empty>
      </div>
    );
  }

  return (
    <div className="chat-page">
      <aside className="chat-side" aria-label="Conversations">
        <h1>Chat</h1>
        <div className="chat-side-group">
          <span className="chat-side-label">Assistants</span>
          {(assistants ?? []).map((a) => (
            <Link key={a.instance_id} to={`/chat?assistant=${a.instance_id}`}
                  className={`chat-side-item${!id && assistant?.instance_id === a.instance_id ? " active" : ""}`}
                  title={a.description || undefined}>
              <Icon name="plus" /> <span className="ellipsis">{a.title}</span>
            </Link>
          ))}
        </div>
        {history.length > 0 && (
          <div className="chat-side-group">
            <span className="chat-side-label">Recent</span>
            {history.map((c) => (
              <div key={c.id} className={`chat-side-item conv${c.id === id ? " active" : ""}`}>
                <Link to={`/chat/${c.id}`} className="chat-side-link">
                  <span className="ellipsis" dir="auto">{c.title || "New conversation"}</span>
                  <span className="chat-side-sub">{timeAgo(c.updated_at)} · {c.assistant}</span>
                </Link>
                <button className="ghost icon small" aria-label="Delete conversation" title="Delete"
                        onClick={() => remove(c.id)}><Icon name="trash" /></button>
              </div>
            ))}
          </div>
        )}
      </aside>
      <section className="chat-main">
        <ErrorText error={error} />
        {assistant ? (
          <ChatView mode={mode}
            key={live?.id ?? `new-${assistant.instance_id}`}
            assistant={assistant}
            conversation={live}
            transcribe={async (pcm, signal) => transcribe((await ensure()).id, pcm, signal)}
            onSend={send}
            files={files}
            detailed
            runLinks={!!user && atLeast(user, "editor")}
            header={<div className="chat-head"><strong>{assistant.title}</strong>
              {assistant.description && <span className="muted small-text ellipsis">{assistant.description}</span>}</div>}
          />
        ) : !id && !error && assistants && <Empty title="Choose an assistant" />}
      </section>
    </div>
  );
}
