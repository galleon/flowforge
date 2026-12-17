"""Chat assistants: conversations with a workflow instance.

An instance becomes an assistant when chat is turned on and its workflow follows the contract:
a `message` parameter (the new message, text) and a `reply` output (the answer, text). Optional
parameters it may declare: `history` (the conversation so far, oldest first: [{role, content}],
trimmed to a budget), `chat` ({conversation_id, channel, user: {email, name} or null}) and
`attachments` (a list of files: the files sent with this message; declaring it lets people attach
files and photos).

Each message starts a run of the instance (as its owner, trigger "chat"). The assistant's message
stays `pending` while the run goes on, with its progress (working, waiting for an approval); the
worker writes the reply when the run ends (`finish`, called by run_finished), and anyone reading a
conversation settles a message whose run ended without it (`reconcile`). Changes are announced
on the topic `chat:<conversation id>`.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import events
from .models import Approval, ChatMessage, Conversation, Instance, NodeRun, Run, TERMINAL_RUN

REPLY = "reply"
MESSAGE = "message"
ATTACHMENTS = "attachments"
MAX_ATTACHMENTS = 5  # per message
HISTORY_TURNS = int(os.getenv("FLOWFORGE_CHAT_HISTORY_TURNS", "20"))  # most recent turns handed to the run
HISTORY_CHARS = int(os.getenv("FLOWFORGE_CHAT_HISTORY_CHARS", "24000"))  # and at most this much text
MAX_MESSAGE = 4000
TOKEN_PREFIX = "ffchat_"
FAILED_PUBLIC = "Sorry, I could not answer just now. Please try again in a moment."


def topic(conversation_id: uuid.UUID | str) -> str:
    return f"chat:{conversation_id}"


def now() -> datetime:
    return datetime.now(timezone.utc)


def new_token() -> tuple[str, str]:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    return token, token_hash(token)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_key() -> str:
    """The public key of an assistant (in its page link and widget): not a secret, but unguessable."""
    return secrets.token_urlsafe(18)


def contract_issues(graph: dict | None) -> list[str]:
    """What keeps a workflow version from being a chat assistant."""
    if not graph:
        return ["publish a version of the workflow first"]
    props = ((graph.get("params_schema") or {}).get("properties") or {})
    issues = []
    m = props.get(MESSAGE)
    if not isinstance(m, dict) or m.get("type") not in ("string", ["string"]):
        issues.append("the workflow needs a text parameter `message` (the user's message)")
    if REPLY not in (graph.get("outputs") or {}):
        issues.append("the workflow needs an output `reply` (the assistant's answer, as text)")
    a = props.get(ATTACHMENTS)
    if a is not None and not (isinstance(a, dict) and a.get("type") == "array"):
        issues.append("the parameter `attachments` must be a list of files")
    required = set((graph.get("params_schema") or {}).get("required") or []) - {MESSAGE, "history", "chat", ATTACHMENTS}
    if required:
        issues.append(f"other required parameters must have values in the instance: {', '.join(sorted(required))}")
    return issues


def accepts_files(graph: dict | None) -> bool:
    """The workflow takes the files sent with a message (an `attachments` list parameter)."""
    a = (((graph or {}).get("params_schema") or {}).get("properties") or {}).get(ATTACHMENTS)
    return isinstance(a, dict) and a.get("type") == "array"


def file_type_ok(filename: str, content_type: str, allowed: list[str]) -> bool:
    name, ctype = (filename or "").lower(), (content_type or "").split(";")[0].strip().lower()
    for a in (x.strip().lower() for x in allowed):
        if a.startswith(".") and name.endswith(a):
            return True
        if a.endswith("/*") and ctype.startswith(a[:-1]):
            return True
        if a == ctype:
            return True
    return False


async def history(db: AsyncSession, conv: Conversation, before: datetime | None = None) -> list[dict]:
    """The conversation so far (answered turns only), the most recent ones within the budget."""
    stmt = select(ChatMessage).where(ChatMessage.conversation_id == conv.id, ChatMessage.status == "done")
    if before is not None:
        stmt = stmt.where(ChatMessage.created_at < before)
    rows = (await db.execute(stmt.order_by(ChatMessage.created_at.desc()).limit(HISTORY_TURNS))).scalars().all()
    out, size = [], 0
    for m in rows:
        size += len(m.content)
        if out and size > HISTORY_CHARS:
            break
        out.append({"role": m.role, "content": m.content})
    return out[::-1]


def run_params(inst: Instance, graph: dict, message: str, hist: list[dict], conv: Conversation,
               attachments: list[dict] | None = None) -> dict:
    props = ((graph.get("params_schema") or {}).get("properties") or {})
    params = {**(inst.params or {}), MESSAGE: message}
    if ATTACHMENTS in props:
        params[ATTACHMENTS] = attachments or []
    if "history" in props:
        params["history"] = hist
    if "chat" in props:
        u = conv.user
        params["chat"] = {"conversation_id": str(conv.id), "channel": conv.channel,
                          "user": {"email": u.email, "name": u.full_name} if u else None}
    return params


def settle(msg: ChatMessage, run: Run) -> None:
    """Write the reply of a run that ended into its pending message."""
    outputs = run.outputs or {}
    reply = outputs.get(REPLY)
    msg.finished_at = run.finished_at or now()
    msg.data = {k: v for k, v in outputs.items() if k != REPLY} or None
    if run.status == "succeeded" and isinstance(reply, str) and reply.strip():
        msg.status, msg.content = "done", reply.strip()
    else:
        msg.status = "failed"
        why = (run.error or {}).get("message") if isinstance(run.error, dict) else None
        msg.error = (f"the run {run.status}" + (f": {why}" if why else "")) if run.status != "succeeded" else \
            "the run gave no `reply`"
        msg.content = ""


async def finish(s: AsyncSession, run: Run) -> str | None:
    """The run ended: settle the chat message it answers, if any (called by run_finished, before commit).
    Returns the conversation's topic, to publish after the commit."""
    msg = (await s.execute(select(ChatMessage).where(ChatMessage.run_id == run.id, ChatMessage.status == "pending"))
           ).scalar_one_or_none()
    if msg is None:
        return None
    settle(msg, run)
    conv = await s.get(Conversation, msg.conversation_id)
    if conv is not None:
        conv.updated_at = now()
    await events.notify(s, topic(msg.conversation_id))
    return topic(msg.conversation_id)


async def reconcile(s: AsyncSession, conv_id: uuid.UUID) -> bool:
    """Settle pending messages whose run ended (a missed finish); True if any changed (not committed)."""
    rows = (await s.execute(select(ChatMessage, Run).join(Run, Run.id == ChatMessage.run_id).where(
        ChatMessage.conversation_id == conv_id, ChatMessage.status == "pending",
        Run.status.in_([x.value for x in TERMINAL_RUN])))).all()
    for msg, run in rows:
        settle(msg, run)
    return bool(rows)


async def progress(s: AsyncSession, msg: ChatMessage, detailed: bool) -> dict | None:
    """Where the answer stands: {state: working | waiting, detail}. Details (node names, tools) only for
    signed-in users; visitors see the state alone."""
    if msg.status != "pending" or msg.run_id is None:
        return None
    nodes = (await s.execute(select(NodeRun).where(NodeRun.run_id == msg.run_id, NodeRun.item < 0))).scalars().all()
    waiting = [n for n in nodes if n.status == "waiting"]
    active = waiting or [n for n in nodes if n.status in ("running", "retrying")]
    state = "waiting" if waiting else "working"
    detail = None
    if detailed and waiting:
        titles = (await s.execute(select(Approval.title).where(Approval.run_id == msg.run_id,
                                                               Approval.status == "pending"))).scalars().all()
        detail = "Waiting for approval: " + "; ".join(titles) if titles else \
            "; ".join(f"{n.node_id}: {n.message}" if n.message else n.node_id for n in waiting)
    elif detailed and active:
        detail = "; ".join(f"{n.node_id}: {n.message}" if n.message else n.node_id for n in active)
    elif state == "waiting":
        detail = "Waiting for a colleague to approve"
    return {"state": state, "detail": detail}


def message_out(m: ChatMessage, detailed: bool, prog: dict | None = None) -> dict[str, Any]:
    out = {"id": str(m.id), "role": m.role, "content": m.content, "status": m.status,
           "created_at": m.created_at.isoformat(), "finished_at": m.finished_at.isoformat() if m.finished_at else None,
           "progress": prog, "attachments": m.attachments or []}
    if detailed:
        out |= {"run_id": str(m.run_id) if m.run_id else None, "data": m.data, "error": m.error}
    elif m.status == "failed":
        out["content"] = FAILED_PUBLIC
    return out
