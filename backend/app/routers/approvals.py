"""Approvals: the requests approval nodes wait for, and the decisions on them."""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.service import RPCError

from .. import approvals as ap
from .. import db as database
from .. import access, events
from ..db import get_db
from ..deps import current_user
from ..engine.client import EngineUnavailable, get_client, temporal_id
from ..models import Approval, NodeRun, Run, User

router = APIRouter(prefix="/approvals", tags=["approvals"])

_MISSING = object()


class ApprovalOut(BaseModel):
    id: uuid.UUID
    run_id: uuid.UUID
    workflow_id: uuid.UUID
    workflow_name: str
    workflow_title: str
    instance_name: str | None
    node_id: str
    kind: Literal["node", "tool"] = Field("node", description="node: an approval node; tool: an agent's tool call "
                                                             "(data: its arguments)")
    tool: str | None = Field(None, description="kind tool: the service called (name@version)")
    item: int | None = Field(None, description="Loop item index; null for the node itself")
    status: Literal["pending", "approved", "rejected", "expired", "cancelled"]
    title: str
    details: str | None
    data: Any = None
    editable: bool
    approvers: list[str] = Field(description="Who may decide; empty: any editor or admin")
    can_decide: bool = Field(description="Whether the signed-in user may decide it (while pending)")
    requested_by: str | None = Field(None, description="Who started the run")
    created_at: datetime
    expires_at: datetime | None
    decided_at: datetime | None
    decided_by: str | None
    comment: str | None
    result_data: Any = None


class DecisionIn(BaseModel):
    approve: bool
    comment: str | None = Field(None, max_length=4000)
    data: Any = Field(None, description="The data as approved, edited (only when the node is editable)")


def out(a: Approval, user: User) -> ApprovalOut:
    r: Run = a.run
    return ApprovalOut(
        id=a.id, run_id=a.run_id, workflow_id=r.workflow_id, workflow_name=r.workflow.name,
        workflow_title=r.workflow.title or r.workflow.name, instance_name=r.instance.name if r.instance else None,
        node_id=a.node_id, kind=a.kind or "node", tool=a.tool, item=None if a.item < 0 else a.item, status=a.status, title=a.title, details=a.details,
        data=a.data, editable=a.editable, approvers=a.approvers or [],
        can_decide=a.status == "pending" and ap.may_decide(user, a),
        requested_by=r.created_by.email if r.created_by else None,
        created_at=a.created_at, expires_at=a.expires_at, decided_at=a.decided_at,
        decided_by=a.decided_by, comment=a.comment, result_data=a.result_data)


@router.get("", response_model=list[ApprovalOut])
async def list_approvals(status: str | None = "pending", run_id: uuid.UUID | None = None, mine: bool = False,
                         limit: int = 100, db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    """Requests, newest first. status: pending (default), decided (anything else), or all.
    mine: only the pending ones the signed-in user may decide."""
    stmt = select(Approval).order_by(Approval.created_at.desc()).limit(min(max(limit, 1), 500))
    if status == "decided":
        stmt = stmt.where(Approval.status != "pending")
    elif status and status != "all":
        stmt = stmt.where(Approval.status == status)
    if run_id:
        stmt = stmt.where(Approval.run_id == run_id)
    found = (await db.execute(stmt)).scalars().unique().all()
    if not access.sees_all(user):  # the ones this user may decide, or whose run they see
        ids = {a.run_id for a in found}
        seen = set((await db.scalars(select(Run.id).where(Run.id.in_(ids), await access.run_clause(db, user))))) if ids else set()
        found = [a for a in found if a.run_id in seen]  # (pending ones they may decide make their run seen)
    rows = [out(a, user) for a in found]
    return [r for r in rows if r.can_decide] if mine else rows


RECHECK_S = 20  # re-read anyway (a lost notification, a request that expired meanwhile)


@router.get("/events")
async def approval_events(request: Request, db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    """Live list of the requests the signed-in user may decide (Server-Sent Events, for notifications).

    `pending` with the whole list (as GET /approvals?mine=true) first, then again whenever it changes.
    """
    user_id = user.id
    await db.close()  # the stream reads with short sessions of its own

    async def stream():
        sent: list | None = None
        async with events.subscribe(events.APPROVALS) as wake:
            while True:
                wake.clear()
                async with database.SessionLocal() as s:
                    me = await s.get(User, user_id)
                    if me is None or not me.is_active:
                        return
                    rows = await list_approvals(status="pending", mine=True, db=s, user=me)
                state = [r.model_dump(mode="json") for r in rows]
                if state != sent:
                    yield f"event: pending\ndata: {json.dumps(state)}\n\n"
                    sent = state
                try:
                    await asyncio.wait_for(wake.wait(), RECHECK_S)
                    await asyncio.sleep(0.2)
                except TimeoutError:
                    yield ": keep-alive\n\n"
                if await request.is_disconnected():
                    return

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/{approval_id}", response_model=ApprovalOut)
async def read_approval(approval_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    a = await _get(db, approval_id)
    if not await access.can_see_run(db, user, a.run):
        raise HTTPException(404, "approval request not found")
    return out(a, user)


@router.post("/{approval_id}/decision", response_model=ApprovalOut)
async def decide(approval_id: uuid.UUID, body: DecisionIn, db: AsyncSession = Depends(get_db),
                 user: User = Depends(current_user)):
    """Approve or reject a pending request; the run goes on."""
    a = await _get(db, approval_id)
    return out(await record_decision(db, a, user, body.approve, body.comment,
                                     body.data if "data" in body.model_fields_set else _MISSING), user)


async def record_decision(db: AsyncSession, a: Approval, user: User, approve: bool, comment: str | None,
                          data: Any = _MISSING) -> Approval:
    """Decide (permission checked), then wake the run. Shared with the MCP server."""
    if a.status != "pending":
        raise HTTPException(409, f"this request is already {a.status}")
    if not ap.may_decide(user, a):
        raise HTTPException(403, "you are not one of the approvers of this request" if a.approvers
                            else "only editors and admins can decide")
    if data is not _MISSING and not a.editable:
        raise HTTPException(422, "this request's data cannot be edited")
    client = None
    if a.kind != "tool":  # (a tool call's agent polls: the engine is not needed)
        try:
            client = await get_client()
        except EngineUnavailable as e:
            raise HTTPException(503, detail={"code": "engine_unavailable", "message": str(e)})
    if not await ap.decide(db, a, user, approve, comment, None if data is _MISSING else data,
                           data_given=data is not _MISSING):
        await db.rollback()
        raise HTTPException(409, "this request was decided meanwhile")
    await events.notify(db, events.APPROVALS)
    if a.kind == "tool":  # the agent asks again and again: no need to wake the workflow
        what = "approved" if approve else "rejected"
        await db.execute(update(NodeRun).where(NodeRun.run_id == a.run_id, NodeRun.node_id == a.node_id,
                                               NodeRun.item == a.item, NodeRun.status == "waiting").values(
            status="running", message=f"{a.tool} {what} by {user.email}"))
        await events.notify(db, str(a.run_id))
        await db.commit()
        events.publish(events.APPROVALS)
        events.publish(str(a.run_id))
        return await _get(db, a.id)
    await db.commit()
    events.publish(events.APPROVALS)
    run: Run = a.run
    try:  # the workflow reads the decision from the database when the signal reaches it
        await client.get_workflow_handle(run.engine_id or temporal_id(str(run.id))).signal("flowforge.decided", str(a.id))
    except RPCError as e:
        # The run would never hear of it: undo, so the request can be decided again later.
        await db.execute(update(Approval).where(Approval.id == a.id).values(
            status="pending", decided_at=None, decided_by_id=None, decided_by=None, comment=None, result_data=None))
        await db.commit()
        raise HTTPException(503, detail={"code": "engine_unavailable", "message": f"could not reach the run: {e}"})
    return await _get(db, a.id)


async def _get(db: AsyncSession, approval_id: uuid.UUID) -> Approval:
    a = await db.get(Approval, approval_id, populate_existing=True)
    if a is None:
        raise HTTPException(404, "approval request not found")
    return a
