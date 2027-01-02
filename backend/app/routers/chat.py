"""Chat with assistants (chat-enabled instances): conversations, messages, live updates.

Signed-in users (any role: their runs are theirs) use /assistants and /conversations.
Anonymous visitors use /chat/{key}/…, the key being the assistant's public key (its page link,
its widget): starting a conversation returns a secret token, sent back as `X-Chat-Token`. Visitors
see the replies and whether the assistant is working or waiting for an approval, never the run,
its nodes or its errors.

When the assistant's workflow declares `attachments`, people can attach files (photos, PDFs…):
each is uploaded to the conversation first (`…/files`), then named in the message that sends it.
A visitor's files belong to the instance's owner; only that conversation can send or open them.
"""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import socket
import time
import uuid
from collections import Counter, defaultdict, deque

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.requests import ClientDisconnect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import chat, speech
from .. import db as database
from .. import events
from ..db import get_db
from ..deps import current_user
from ..config import get_settings
from ..contract import is_artifact_ref
from ..models import ChatMessage, Conversation, Instance, Role, Upload, User, WorkflowVersion
from ..schemas import EffectiveSpeech, SpeechSettings
from ..storage import Storage, StorageError, get_storage, safe_filename
from .artifacts import LinkIn, LinkOut, storage
from .runs import launch

router = APIRouter(tags=["chat"])

RECHECK_S = 15
PER_CONVERSATION = (20, 600)  # at most 20 messages per 10 minutes in one conversation
PER_CLIENT = (30, 3600)  # at most 30 new visitor conversations per hour from one address
PER_CONVERSATION_FILES = (20, 600)  # at most 20 files per 10 minutes in one conversation
UPLOADS_PER_CLIENT = 2  # voice recordings one user or visitor address may be uploading at once
_recent: dict[str, deque] = defaultdict(deque)
_inflight: Counter[str] = Counter()


def _limit(key: str, rule: tuple[int, int], what: str, record: bool = True) -> None:
    """Refuse when `key` reached its rule; count this request too (record=False: count it later, with _count)."""
    n, window = rule
    q, t = _recent[key], time.monotonic()
    while q and q[0] < t - window:
        q.popleft()
    if len(q) + _inflight[key] >= n:
        raise HTTPException(429, f"too many {what}: try again later")
    if record:
        q.append(t)


def _release_quota(key: str) -> None:
    _inflight[key] -= 1
    if not _inflight[key]:
        del _inflight[key]


def _count(key: str) -> None:
    _recent[key].append(time.monotonic())


class AssistantOut(BaseModel):
    multimodal: EffectiveSpeech | None = None
    instance_id: uuid.UUID
    title: str
    description: str = ""
    welcome: str = ""
    placeholder: str = ""
    accepts_files: bool = Field(False, description="Files can be attached (the workflow declares `attachments`)")
    file_types: list[str] = Field(default_factory=list, description="The types accepted (MIME types, image/*, .ext)")
    max_file_mb: int = 0


class ConversationIn(BaseModel):
    instance_id: uuid.UUID


class MessageIn(BaseModel):
    content: str = Field("", max_length=chat.MAX_MESSAGE)
    attachments: list[dict] = Field(default_factory=list, max_length=chat.MAX_ATTACHMENTS,
                                    description="Files uploaded to this conversation (…/files), sent with the message")


# ------------------------------------------------------------------------------ helpers
async def _graph(db: AsyncSession, inst: Instance) -> dict | None:
    version = inst.version or inst.workflow.latest_version
    if version is None:
        return None
    v = (await db.execute(select(WorkflowVersion).where(
        WorkflowVersion.workflow_id == inst.workflow_id, WorkflowVersion.version == version))).scalar_one_or_none()
    return v.graph if v else None


def _ready(inst: Instance, graph: dict | None) -> list[str]:
    """Why the assistant cannot answer now (empty: it can)."""
    issues = [] if inst.chat_enabled else ["chat is turned off for this instance"]
    owner = inst.owner
    if owner is None or not owner.is_active or owner.role == Role.viewer:
        issues.append("the instance owner can no longer run workflows")
    return issues + chat.contract_issues(graph)


def assistant_out(inst: Instance, graph: dict | None = None) -> AssistantOut:
    st = inst.chat_settings or {}
    files = chat.accepts_files(graph)
    cfg = get_settings()
    return AssistantOut(multimodal=speech.effective(st, graph), instance_id=inst.id,
                        title=st.get("title") or inst.workflow.title or inst.workflow.name,
                        description=inst.description or inst.workflow.description or "",
                        welcome=st.get("welcome") or "", placeholder=st.get("placeholder") or "",
                        accepts_files=files, file_types=cfg.chat_file_types if files else [],
                        max_file_mb=cfg.chat_max_file_mb if files else 0)


async def _conversation_out(db: AsyncSession, conv: Conversation, detailed: bool) -> dict:
    msgs = (await db.execute(select(ChatMessage).where(ChatMessage.conversation_id == conv.id)
                             .order_by(ChatMessage.created_at))).scalars().all()
    graph = await _graph(db, conv.instance)
    return {"id": str(conv.id), "assistant": assistant_out(conv.instance, graph).model_dump(mode="json"),
            "channel": conv.channel, "title": conv.title, "created_at": conv.created_at.isoformat(),
            "updated_at": conv.updated_at.isoformat(),
            "messages": [chat.message_out(m, detailed, await chat.progress(db, m, detailed)) for m in msgs]}


async def _attachments(db: AsyncSession, conv: Conversation, refs: list[dict]) -> list[dict]:
    """The files of a message: each uploaded to this conversation (refs rebuilt from our records)."""
    if not refs:
        return []
    st = get_storage()
    out = []
    for ref in refs:
        try:
            key = st.key_of(ref) if st and is_artifact_ref(ref) else None
        except StorageError:
            key = None
        up = await db.get(Upload, key) if key else None
        if up is None or up.conversation_id != conv.id:
            raise HTTPException(422, detail={"code": "invalid_artifact", "message": "attach files to this conversation first"})
        out.append(st.ref(key, filename=up.filename, content_type=up.content_type, size=up.size))
    return out


async def _send(db: AsyncSession, conv: Conversation, body: MessageIn, detailed: bool) -> dict:
    """Record the user's message and start the run that answers it."""
    content = body.content.strip()
    if not content and not body.attachments:
        raise HTTPException(422, "the message is empty")
    _limit(f"conv:{conv.id}", PER_CONVERSATION, "messages")
    await chat.reconcile(db, conv.id)
    busy = (await db.execute(select(ChatMessage.id).where(ChatMessage.conversation_id == conv.id,
                                                          ChatMessage.status == "pending").limit(1))).scalar_one_or_none()
    if busy:
        raise HTTPException(409, "the assistant is still answering the previous message")
    inst = conv.instance
    graph = await _graph(db, inst)
    issues = _ready(inst, graph)
    if issues:
        raise HTTPException(409, detail={"code": "assistant_unavailable",
                                         "message": "; ".join(issues) if detailed else "this assistant is not available"})
    if body.attachments and not chat.accepts_files(graph):
        raise HTTPException(409, detail={"code": "no_files", "message": "this assistant does not take files"})
    files = await _attachments(db, conv, body.attachments)
    hist = await chat.history(db, conv)
    at = chat.now()
    user_msg = ChatMessage(conversation_id=conv.id, role="user", content=content, status="done", created_at=at,
                           finished_at=at, attachments=files or None)
    answer = ChatMessage(conversation_id=conv.id, role="assistant", content="", status="pending",
                         created_at=at.replace(microsecond=min(at.microsecond + 1, 999999)))
    db.add_all([user_msg, answer])
    if not conv.title:
        title = content or ", ".join(f.get("filename") or "file" for f in files)
        conv.title = title[:80] + ("…" if len(title) > 80 else "")
    conv.updated_at = at
    await db.flush()
    conv_id, answer_id = conv.id, answer.id
    try:
        # a signed-in user's runs are theirs; a visitor's belong to the instance's owner
        run = await launch(db, conv.user or inst.owner, inst.workflow, inst.version, chat.run_params(inst, graph, content, hist, conv, files),
                           inst, trigger="chat")
    except HTTPException as e:
        answer = await db.get(ChatMessage, answer_id)
        answer.status, answer.finished_at = "failed", chat.now()
        answer.error = e.detail if isinstance(e.detail, str) else json.dumps(e.detail)
    else:
        answer = await db.get(ChatMessage, answer_id)
        answer.run_id = run.id
    await events.notify(db, chat.topic(conv_id))
    await db.commit()
    events.publish(chat.topic(conv_id))
    conv = await db.get(Conversation, conv_id, populate_existing=True)
    return await _conversation_out(db, conv, detailed)


async def _upload(db: AsyncSession, st: Storage, conv: Conversation, file: UploadFile, owner_id: uuid.UUID | None) -> dict:
    """Store a file attached in this conversation (sent by a later message)."""
    graph = await _graph(db, conv.instance)
    if not chat.accepts_files(graph):
        raise HTTPException(409, detail={"code": "no_files", "message": "this assistant does not take files"})
    cfg = get_settings()
    name, ctype = safe_filename(file.filename), file.content_type or "application/octet-stream"
    if not chat.file_type_ok(name, ctype, cfg.chat_file_types):
        raise HTTPException(415, detail={"code": "file_type", "message": f"{name}: this type of file is not accepted"})
    limit = min(cfg.chat_max_file_mb * 1024 * 1024, st.max_bytes)
    if file.size is not None and file.size > limit:
        raise HTTPException(413, detail={"code": "file_too_large", "message": f"{name}: larger than {limit // (1024 * 1024)} MB"})
    _limit(f"files:{conv.id}", PER_CONVERSATION_FILES, "files")
    key = st.upload_key(name)
    try:
        await st.put(file.file, key, ctype)
        info = await st.head(key)
    except StorageError as e:
        raise HTTPException(502, detail={"code": "storage_error", "message": str(e)})
    size = info.size if info else file.size
    if size is not None and size > limit:  # (no size announced)
        await st.delete([key])
        raise HTTPException(413, detail={"code": "file_too_large", "message": f"{name}: larger than {limit // (1024 * 1024)} MB"})
    db.add(Upload(key=key, owner_id=owner_id, filename=name, size=size, content_type=ctype, conversation_id=conv.id))
    await db.commit()
    return st.ref(key, content_type=ctype, size=size, filename=name)


async def _link(db: AsyncSession, st: Storage, conv: Conversation, ref: dict) -> LinkOut:
    """A link to a file attached in this conversation."""
    try:
        key = st.key_of(ref) if is_artifact_ref(ref) else None
    except StorageError:
        key = None
    up = await db.get(Upload, key) if key else None
    if up is None or up.conversation_id != conv.id:
        raise HTTPException(404, "no such file in this conversation")
    url, exp = st.browser_link(key)
    return LinkOut(url=url, expires_at=exp)


def _stream(conv_id: uuid.UUID, detailed: bool, request: Request, alive) -> StreamingResponse:
    """`snapshot` (the conversation, as GET) first, then `message` for each message created or changed
    (its progress included), and `gone` if the conversation is deleted."""

    async def gen():
        sent: dict[str, dict] = {}
        first = True
        topics: tuple[str, ...] = (chat.topic(conv_id),)
        while True:
            async with events.subscribe(*topics) as wake:
                while True:
                    wake.clear()
                    async with database.SessionLocal() as s:
                        if await chat.reconcile(s, conv_id):
                            await s.commit()
                        conv = await s.get(Conversation, conv_id)
                        if conv is None or not await alive(s, conv):
                            yield _sse("gone", {"id": str(conv_id)})
                            return
                        out = await _conversation_out(s, conv, detailed)
                        pending = (await s.execute(select(ChatMessage.run_id).where(
                            ChatMessage.conversation_id == conv_id, ChatMessage.status == "pending",
                            ChatMessage.run_id.is_not(None)))).scalars().all()
                    if first:
                        yield _sse("snapshot", out)
                        first = False
                    else:
                        for m in out["messages"]:
                            if sent.get(m["id"]) != m:
                                yield _sse("message", m)
                    sent = {m["id"]: m for m in out["messages"]}
                    wanted = (chat.topic(conv_id), *(str(r) for r in pending))
                    if wanted != topics:  # (a run to follow, or none any more)
                        topics = wanted
                        break
                    try:
                        await asyncio.wait_for(wake.wait(), RECHECK_S)
                        await asyncio.sleep(0.15)
                    except TimeoutError:
                        yield ": keep-alive\n\n"
                    if await request.is_disconnected():
                        return

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


# --------------------------------------------------------------------- signed-in users
@router.get("/assistants", response_model=list[AssistantOut])
async def list_assistants(db: AsyncSession = Depends(get_db), _: User = Depends(current_user)):
    """The assistants one can chat with now."""
    rows = (await db.execute(select(Instance).where(Instance.chat_enabled.is_(True)))).scalars().unique().all()
    out = []
    for inst in rows:
        graph = await _graph(db, inst)
        if not _ready(inst, graph):
            out.append(assistant_out(inst, graph))
    return sorted(out, key=lambda a: a.title.lower())


async def _mine(db: AsyncSession, conversation_id: uuid.UUID, user: User) -> Conversation:
    conv = await db.get(Conversation, conversation_id)
    if conv is None or conv.user_id != user.id:
        raise HTTPException(404, "conversation not found")
    return conv


@router.get("/conversations")
async def list_conversations(instance_id: uuid.UUID | None = None, limit: int = 50, db: AsyncSession = Depends(get_db),
                             user: User = Depends(current_user)):
    """The signed-in user's conversations, most recent first."""
    sent = select(ChatMessage.id).where(ChatMessage.conversation_id == Conversation.id).exists()
    # A conversation nothing was sent in (a cancelled dictation, an unsent file) stays out of the list.
    stmt = select(Conversation).where(Conversation.user_id == user.id, sent).order_by(Conversation.updated_at.desc()) \
        .limit(min(max(limit, 1), 200))
    if instance_id:
        stmt = stmt.where(Conversation.instance_id == instance_id)
    return [{"id": str(c.id), "instance_id": str(c.instance_id), "assistant": assistant_out(c.instance).title,
             "title": c.title, "updated_at": c.updated_at.isoformat()} for c in (await db.execute(stmt)).scalars().unique()]


@router.post("/conversations", status_code=201)
async def start_conversation(body: ConversationIn, db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    inst = await db.get(Instance, body.instance_id)
    if inst is None or not inst.chat_enabled:
        raise HTTPException(404, "assistant not found")
    conv = Conversation(instance_id=inst.id, user_id=user.id, channel="app", title="")
    db.add(conv)
    await db.commit()
    conv = await db.get(Conversation, conv.id, populate_existing=True)
    return await _conversation_out(db, conv, True)


@router.get("/conversations/{conversation_id}")
async def read_conversation(conversation_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                            user: User = Depends(current_user)):
    conv = await _mine(db, conversation_id, user)
    if await chat.reconcile(db, conv.id):
        await db.commit()
    return await _conversation_out(db, conv, True)


@router.delete("/conversations/{conversation_id}", status_code=204)
async def delete_conversation(conversation_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                              user: User = Depends(current_user)):
    conv = await _mine(db, conversation_id, user)
    for m in (await db.execute(select(ChatMessage).where(ChatMessage.conversation_id == conv.id))).scalars():
        await db.delete(m)  # (SQLite does not cascade)
    for up in (await db.execute(select(Upload).where(Upload.conversation_id == conv.id))).scalars():
        up.conversation_id = None  # (nor set null): the files stay while runs use them (retention.py)
    await db.delete(conv)
    await events.notify(db, chat.topic(conversation_id))
    await db.commit()
    events.publish(chat.topic(conversation_id))


@router.post("/conversations/{conversation_id}/messages")
async def post_message(conversation_id: uuid.UUID, body: MessageIn, db: AsyncSession = Depends(get_db),
                       user: User = Depends(current_user)):
    """Send a message: the assistant's answer comes as a pending message, settled when its run ends."""
    return await _send(db, await _mine(db, conversation_id, user), body, True)


@router.post("/conversations/{conversation_id}/files", status_code=201)
async def attach_file(conversation_id: uuid.UUID, file: UploadFile, st: Storage = Depends(storage),
                      db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    """Upload a file to send with a message of this conversation (the assistant must take files)."""
    return await _upload(db, st, await _mine(db, conversation_id, user), file, user.id)


@router.post("/conversations/{conversation_id}/link", response_model=LinkOut)
async def file_link(conversation_id: uuid.UUID, body: LinkIn, st: Storage = Depends(storage),
                    db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    return await _link(db, st, await _mine(db, conversation_id, user), body.ref)


@router.get("/conversations/{conversation_id}/events")
async def conversation_events(conversation_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db),
                              user: User = Depends(current_user)):
    await _mine(db, conversation_id, user)
    user_id = user.id
    await db.close()

    async def alive(s, conv):
        return conv.user_id == user_id

    return _stream(conversation_id, True, request, alive)


# ----------------------------------------------------------------------- public visitors
_trusted: tuple[float, list] = (float("-inf"), [])
_trusted_lock = asyncio.Lock()
_DNS_TIMEOUT = 2.0


async def _proxy_networks(item: str) -> list:
    try:
        return [ipaddress.ip_network(item, strict=False)]
    except ValueError:
        pass
    try:
        async with asyncio.timeout(_DNS_TIMEOUT):
            addresses = await asyncio.get_running_loop().getaddrinfo(item, None, type=socket.SOCK_STREAM)
    except OSError:  # Includes TimeoutError. An unresolved proxy is not trusted.
        return []
    return [ipaddress.ip_network(a[4][0]) for a in addresses]


async def _trusted_peers() -> list:
    """Share one bounded DNS refresh across concurrent visitor requests."""
    global _trusted
    async with _trusted_lock:
        if time.monotonic() - _trusted[0] >= 30:
            items = get_settings().forwarded_from.split(",")
            groups = await asyncio.gather(*(_proxy_networks(x.strip()) for x in items if x.strip()))
            _trusted = (time.monotonic(), [net for group in groups for net in group])
        return _trusted[1]


async def _client(request: Request) -> str:
    """The visitor's address: the one our UI's nginx passes on, else the caller's own.

    A caller that reaches the API directly cannot choose its address with X-Forwarded-For."""
    peer = request.client.host if request.client else "?"
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        try:
            address = ipaddress.ip_address(peer)
            if any(address in n for n in await _trusted_peers()):
                return fwd.split(",")[-1].strip()
        except ValueError:
            pass
    return peer


async def _public(db: AsyncSession, key: str) -> Instance:
    inst = (await db.execute(select(Instance).where(Instance.chat_key == key))).scalar_one_or_none()
    if inst is None or not inst.chat_enabled:
        raise HTTPException(404, "assistant not found")
    return inst


async def _visitor(db: AsyncSession, key: str, conversation_id: uuid.UUID, token: str | None) -> Conversation:
    inst = await _public(db, key)
    conv = await db.get(Conversation, conversation_id)
    if conv is None or conv.instance_id != inst.id or not token or conv.token_hash != chat.token_hash(token):
        raise HTTPException(404, "conversation not found")
    return conv


@router.get("/chat/{key}", response_model=AssistantOut)
async def public_assistant(key: str, db: AsyncSession = Depends(get_db)):
    """What a chat page shows before the first message (no sign-in)."""
    inst = await _public(db, key)
    graph = await _graph(db, inst)
    if _ready(inst, graph):
        raise HTTPException(503, "this assistant is not available")
    return assistant_out(inst, graph)


@router.post("/chat/{key}/conversations", status_code=201)
async def public_start(key: str, request: Request, db: AsyncSession = Depends(get_db)):
    """Start a visitor's conversation: the answer carries its token (keep it: it is the only access)."""
    client = await _client(request)
    inst = await _public(db, key)
    _limit(f"ip:{client}", PER_CLIENT, "conversations")
    token, digest = chat.new_token()
    conv = Conversation(instance_id=inst.id, user_id=None, channel="web", token_hash=digest, title="")
    db.add(conv)
    await db.commit()
    conv = await db.get(Conversation, conv.id, populate_existing=True)
    return {**await _conversation_out(db, conv, False), "token": token}


@router.get("/chat/{key}/conversations/{conversation_id}")
async def public_read(key: str, conversation_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                      x_chat_token: str | None = Header(None)):
    conv = await _visitor(db, key, conversation_id, x_chat_token)
    if await chat.reconcile(db, conv.id):
        await db.commit()
    return await _conversation_out(db, conv, False)


@router.post("/chat/{key}/conversations/{conversation_id}/messages")
async def public_message(key: str, conversation_id: uuid.UUID, body: MessageIn, db: AsyncSession = Depends(get_db),
                         x_chat_token: str | None = Header(None)):
    return await _send(db, await _visitor(db, key, conversation_id, x_chat_token), body, False)


@router.post("/chat/{key}/conversations/{conversation_id}/files", status_code=201)
async def public_attach(key: str, conversation_id: uuid.UUID, file: UploadFile, st: Storage = Depends(storage),
                        db: AsyncSession = Depends(get_db), x_chat_token: str | None = Header(None)):
    """A visitor's file: it belongs to the instance's owner, and only this conversation sends or opens it."""
    conv = await _visitor(db, key, conversation_id, x_chat_token)
    return await _upload(db, st, conv, file, conv.instance.owner_id)


@router.post("/chat/{key}/conversations/{conversation_id}/link", response_model=LinkOut)
async def public_link(key: str, conversation_id: uuid.UUID, body: LinkIn, st: Storage = Depends(storage),
                      db: AsyncSession = Depends(get_db), x_chat_token: str | None = Header(None)):
    return await _link(db, st, await _visitor(db, key, conversation_id, x_chat_token), body.ref)


@router.get("/chat/{key}/conversations/{conversation_id}/events")
async def public_events(key: str, conversation_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db),
                        x_chat_token: str | None = Header(None)):
    await _visitor(db, key, conversation_id, x_chat_token)
    await db.close()

    async def alive(s, conv):
        inst = await s.get(Instance, conv.instance_id)
        return inst is not None and inst.chat_enabled and inst.chat_key == key

    return _stream(conversation_id, False, request, alive)


SPEECH_SYNTHESIS_TIMEOUT = 60
SPEECH_SEND_TIMEOUT = 30
SPEECH_ACQUIRE_TIMEOUT = 2


class _SpeechStream(StreamingResponse):
    """Release the reservation even on disconnect before the first byte."""
    def __init__(self, quota: str, text: str, options: SpeechSettings, binding: str | None):
        self.quota = quota
        self.charged = False
        super().__init__(self.segments(text, options, binding), media_type="application/x-ndjson",
                         headers={"Cache-Control": "private, no-store", "X-Accel-Buffering": "no"})

    async def __call__(self, scope, receive, send):
        async def bounded_send(event):
            async with asyncio.timeout(SPEECH_SEND_TIMEOUT):
                await send(event)

        try:
            await super().__call__(scope, receive, bounded_send)
        finally:
            speech.slots.release()
            if not self.charged:
                _release_quota(self.quota)

    async def segments(self, text: str, options: SpeechSettings, binding: str | None):
        parts = speech.phrases(text)
        remaining = speech.MAX_BYTES
        # The player reads ahead one phrase. Time suspended at yield belongs to playback.
        budget = SPEECH_SYNTHESIS_TIMEOUT
        loop = asyncio.get_running_loop()
        try:
            provider = speech.synthesis(binding)
            for index, phrase in enumerate(parts):
                started = loop.time()
                async with asyncio.timeout(budget):
                    audio = await provider.synthesize(phrase, options)
                budget -= loop.time() - started
                if budget <= 0:
                    raise TimeoutError
                remaining -= len(audio)
                if not audio or remaining < 0:
                    raise ValueError("invalid speech size")
                if index == 0:
                    _count(self.quota)
                    _release_quota(self.quota)
                    self.charged = True
                yield json.dumps({"index": index, "text": phrase, "last": index == len(parts) - 1,
                                  "audio": base64.b64encode(audio).decode("ascii")}) + "\n"
        except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError, TimeoutError, ValueError):
            yield '{"error":"speech unavailable"}\n'


async def _speech(db: AsyncSession, conv: Conversation, message_id: uuid.UUID, progressive: bool = False) -> Response:
    inst = conv.instance
    settings = inst.chat_settings or {}
    effective = speech.effective(settings, await _graph(db, inst))
    options = SpeechSettings(**effective.model_dump(exclude={"experience"})) if effective else SpeechSettings()
    binding = settings.get("tts_binding")
    msg = await db.get(ChatMessage, message_id)
    if (not options.enabled or not inst.chat_enabled or msg is None or msg.conversation_id != conv.id
            or msg.role != "assistant" or msg.status != "done" or not msg.content.strip()):
        raise HTTPException(404, "spoken reply unavailable")
    if len(msg.content) > 3000:
        raise HTTPException(413, "reply too long for speech")
    quota = f"speech:{conv.id}"
    text = msg.content
    await db.rollback()  # release the connection before waiting for inference
    if speech.slots.locked():
        raise HTTPException(429, "speech busy")
    # Check and reserve without yielding. Only successful replies enter the
    # rolling window, and cancellation must release the reservation too.
    _limit(quota, PER_CONVERSATION, "spoken replies", record=False)
    _inflight[quota] += 1
    if progressive:
        try:
            stream = _SpeechStream(quota, text, options, binding)
            async with asyncio.timeout(SPEECH_ACQUIRE_TIMEOUT):
                await speech.slots.acquire()
        except BaseException as exc:
            _release_quota(quota)
            if isinstance(exc, TimeoutError):
                raise HTTPException(429, "speech busy") from None
            raise
        return stream
    try:
        async with speech.slots, asyncio.timeout(SPEECH_SYNTHESIS_TIMEOUT):
            audio = await speech.synthesis(binding).synthesize(text, options)
    except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError, TimeoutError, ValueError):
        raise HTTPException(503, "speech unavailable") from None
    else:
        _count(quota)
    finally:
        _release_quota(quota)
    return Response(audio, media_type="audio/mpeg", headers={"Cache-Control": "private, no-store"})


@router.post("/conversations/{conversation_id}/messages/{message_id}/speech", response_class=Response)
async def spoken_reply(conversation_id: uuid.UUID, message_id: uuid.UUID, progressive: bool = False,
                       db: AsyncSession = Depends(get_db),
                       user: User = Depends(current_user)):
    return await _speech(db, await _mine(db, conversation_id, user), message_id, progressive)


@router.post("/chat/{key}/conversations/{conversation_id}/messages/{message_id}/speech", response_class=Response)
async def visitor_speech(key: str, conversation_id: uuid.UUID, message_id: uuid.UUID, progressive: bool = False,
                         db: AsyncSession = Depends(get_db), x_chat_token: str | None = Header(None)):
    return await _speech(db, await _visitor(db, key, conversation_id, x_chat_token), message_id, progressive)


async def _transcribe(request: Request, db: AsyncSession, conv: Conversation, client: str) -> Response:
    inst = conv.instance
    settings = inst.chat_settings or {}
    options = speech.effective(settings, await _graph(db, inst))
    if not inst.chat_enabled or not options or not options.microphone:
        raise HTTPException(404, "voice input unavailable")
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "audio/pcm":
        raise HTTPException(415, "expected 16 kHz mono PCM16")
    quota = f"transcribe:{conv.id}"
    await db.rollback()
    uploads = f"uploads:{client}"
    # One client cannot hold every upload buffer; the global cap only bounds memory.
    if _inflight[uploads] >= UPLOADS_PER_CLIENT or speech.upload_slots.locked():
        raise HTTPException(429, "transcription busy")
    # Reserve before reading any bytes. Parallel uploads share the same quota.
    _limit(quota, PER_CONVERSATION, "recordings", record=False)
    _inflight[quota] += 1
    _inflight[uploads] += 1
    try:
        async with speech.upload_slots:
            language = options.experience.input_language if options.experience else "auto"
            result = await _recognize(request, vad=options.vad, binding=settings.get("stt_binding"), language=language)
    except HTTPException as exc:
        # Only a busy refusal is free. Timed-out and abandoned uploads count, so they cannot be repeated forever.
        if exc.status_code != 429:
            _count(quota)
        raise
    else:
        _count(quota)
    finally:
        _release_quota(quota)
        _release_quota(uploads)
    if not result.text.strip():
        raise HTTPException(422, "no speech detected")
    return JSONResponse(result.model_dump(), headers={"Cache-Control": "private, no-store"})


async def _recognize(request: Request, *, vad: bool, binding: str | None, language: str) -> speech.Transcript:
    # Slow uploads consume buffer capacity only. Reserve inference after validation.
    pcm = bytearray()
    try:
        async with asyncio.timeout(speech.UPLOAD_TIMEOUT):
            async for chunk in request.stream():
                if len(pcm) + len(chunk) > 30 * speech.PCM_SECOND:
                    raise HTTPException(413, "recording exceeds 30 seconds")
                pcm.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "audio upload timed out") from None
    except ClientDisconnect:
        raise HTTPException(400, "audio upload interrupted") from None
    if len(pcm) < speech.PCM_SECOND // 4 or len(pcm) % 2:
        raise HTTPException(422, "invalid or short recording")
    try:
        await asyncio.wait_for(speech.capture_slots.acquire(), speech.CAPTURE_WAIT)
    except TimeoutError:
        raise HTTPException(429, "transcription busy") from None
    try:
        async with asyncio.timeout(50):
            provider = speech.recognition(binding)
            if language == "auto":
                return await provider.transcribe(bytes(pcm), vad=vad)
            return await provider.transcribe(bytes(pcm), vad=vad, language=language)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 429:
            raise HTTPException(429, "transcription busy") from None
        raise HTTPException(503, "transcription unavailable") from None
    except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError, TimeoutError, ValueError):
        raise HTTPException(503, "transcription unavailable") from None
    finally:
        speech.capture_slots.release()


@router.post("/conversations/{conversation_id}/transcriptions", response_model=speech.Transcript)
async def transcribe(conversation_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db),
                     user: User = Depends(current_user)):
    """Preview a voice message. Only the normal messages endpoint can start a run."""
    return await _transcribe(request, db, await _mine(db, conversation_id, user), f"user:{user.id}")


@router.post("/chat/{key}/conversations/{conversation_id}/transcriptions", response_model=speech.Transcript)
async def visitor_transcribe(key: str, conversation_id: uuid.UUID, request: Request,
                             db: AsyncSession = Depends(get_db), x_chat_token: str | None = Header(None)):
    client = await _client(request)
    return await _transcribe(request, db, await _visitor(db, key, conversation_id, x_chat_token), f"ip:{client}")
