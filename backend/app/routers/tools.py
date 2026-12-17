"""Agent nodes call their tools here (see app.agent_tools)."""
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import access, agent_tools, events, invocation, model_registry
from .. import approvals as ap
from .. import db as database
from ..adapters import AdapterError
from ..contract import validate_instance
from ..db import get_db
from ..deps import bearer
from ..models import Approval, NodeRun, Run, Service
from .services import adapter_for

router = APIRouter(tags=["agent tools"])
CALL_TIMEOUT_S = 900


class ToolCall(BaseModel):
    tool: str = Field(description="The tool's name, as listed in context.tools")
    inputs: dict[str, Any] = Field(default_factory=dict)
    call_id: str | None = Field(None, max_length=100, description="The model's id for the call; required for tools "
                                                                  "that need approval (call again with it while waiting)")
    note: str | None = Field(None, max_length=8000, description="What the model said along with the call: shown to "
                                                                 "the approver")


@router.post("/tools/call")
async def call_tool(body: ToolCall, request: Request, db: AsyncSession = Depends(get_db),
                    creds: HTTPAuthorizationCredentials | None = Depends(bearer)):
    if creds is None:
        raise HTTPException(401, "a tool token is required")
    try:
        claims = agent_tools.verify(creds.credentials)
    except agent_tools.ToolsError as e:
        raise HTTPException(401, str(e))
    ids = [uuid.UUID(i) for i in claims.get("svc") or []]
    services = (await db.execute(select(Service).where(Service.id.in_(ids)))).scalars().all() if ids else []
    service = next((s for s in services if agent_tools.tool_name(s) == body.tool), None)
    if service is None:
        raise HTTPException(404, f"no tool {body.tool!r} for this node")
    bound = (claims.get("bind") or {}).get(str(service.id)) or {}
    body.inputs = {**body.inputs, **bound}  # (set by the platform: the agent cannot change them)
    # files the agent names: ones the run's owner may open (see access.py), not anybody's
    try:
        run = await db.get(Run, uuid.UUID(claims["run"]))
    except ValueError:  # a service test's run id
        run = None
    if run is not None and run.created_by is not None:
        try:
            await access.check_files(db, run.created_by, body.inputs)
        except HTTPException as e:
            return {"error": e.detail}
    await db.close()

    if str(service.id) in (claims.get("approve") or []):
        return await _gated(body, claims, service)
    return await _execute(service, body.inputs, claims, body)


async def _execute(service: Service, raw_inputs: dict, claims: dict, body: "ToolCall") -> dict:
    """Validate, invoke the service, wait for its job: {outputs, usage} or {error, usage}."""
    manifest = service.manifest or {}
    errors = validate_instance(manifest.get("input_schema"), raw_inputs)
    if errors:
        return {"error": {"code": "invalid_inputs", "message": "; ".join(errors)}}
    n = uuid.uuid4().hex[:8]
    where = f"{claims['node']}/tools/{body.tool}-{n}" if claims.get("item", -1) < 0 else \
        f"{claims['node']}/{claims['item']}/tools/{body.tool}-{n}"
    try:
        inputs, artifacts = await invocation.prepare(raw_inputs, claims["run"], where)
    except invocation.InvalidArtifact as e:
        return {"error": {"code": "invalid_artifact", "message": str(e)}}
    ctx = {"run_id": claims["run"], "node_id": claims["node"], "attempt": 1, "artifacts": artifacts,
           "tool_call": {"tool": body.tool, "call_id": body.call_id}}
    config = (claims.get("cfg") or {}).get(str(service.id)) or {}
    models = await model_registry.resolve(manifest.get("config_schema"), config)
    if models:
        ctx["models"] = models
    adapter = adapter_for(service)
    try:
        res = await adapter.invoke(inputs, config, ctx)
        if res.job_id:
            deadline = min(time.monotonic() + CALL_TIMEOUT_S, time.monotonic() + max(1, claims["exp"] - time.time()))
            final, usage = await agent_tools.wait_job(adapter, res.job_id, deadline)
            if final["status"] != "succeeded":
                return {"error": final["error"] or {"code": final["status"], "message": f"the tool {final['status']}"},
                        "usage": usage}
            return {"outputs": invocation.strip_urls(final["outputs"] or {}), "usage": usage}
        return {"outputs": invocation.strip_urls(res.outputs or {}), "usage": res.usage}
    except AdapterError as e:
        return {"error": {"code": e.code, "message": e.message, "retryable": e.retryable}, "usage": e.usage}


# ---------------------------------------------------------------------------- approval
async def _gated(body: "ToolCall", claims: dict, service: Service) -> dict:
    """A tool that needs a person's approval: open the request, say "waiting" until it is decided, then run the
    call once (with the arguments as approved) and keep its answer for the agent's next ask."""
    if not body.call_id:
        return {"error": {"code": "call_id_required", "message": "this tool needs approval: give a call_id and call "
                                                                 "again with it until the decision"}}
    run_id, node_id, item = uuid.UUID(claims["run"]), claims["node"], int(claims.get("item", -1))
    ref = f"{service.name}@{service.version}"
    async with database.SessionLocal() as s:
        a = (await s.execute(select(Approval).where(Approval.run_id == run_id, Approval.node_id == node_id,
                                                    Approval.item == item, Approval.call_id == body.call_id))
             ).scalar_one_or_none()
        if a is None:
            errors = validate_instance((service.manifest or {}).get("input_schema"), body.inputs)
            if errors:  # not worth a person's time
                return {"error": {"code": "invalid_inputs", "message": "; ".join(errors)}}
            now = datetime.now(timezone.utc)
            a = Approval(run_id=run_id, node_id=node_id, item=item, kind="tool", call_id=body.call_id, tool=ref,
                         status="pending", title=f"Allow {node_id} to call {service.title or service.name}?",
                         details=(body.note or "").strip()[:4000] or None, data=body.inputs, editable=True,
                         approvers=claims.get("approvers") or [], created_at=now,
                         expires_at=now + timedelta(hours=float(claims.get("approve_h") or 24)))
            s.add(a)
            await s.execute(update(NodeRun).where(NodeRun.run_id == run_id, NodeRun.node_id == node_id,
                                                  NodeRun.item == item).values(
                status="waiting", message=f"waiting for approval to call {ref}"))
            await events.notify(s, str(run_id))
            await events.notify(s, events.APPROVALS)
            try:
                await s.commit()
            except IntegrityError:  # the same call asked twice at once: the other one opened it
                await s.rollback()
                return _waiting(None)
            events.publish(str(run_id))
            events.publish(events.APPROVALS)
            return _waiting(a.id)

        if a.status == "pending":
            exp = a.expires_at if a.expires_at is None or a.expires_at.tzinfo else a.expires_at.replace(tzinfo=timezone.utc)
            if exp is None or exp > datetime.now(timezone.utc):
                return _waiting(a.id)
            await ap.expire(s, a.id, "reject")
            await _node_running(s, a, f"approval expired: {ref} not called")
            await s.commit()
            events.publish(str(run_id))
            events.publish(events.APPROVALS)
            await s.refresh(a)
        if a.status != "approved":
            who = {"rejected": f"rejected by {a.decided_by}", "expired": "nobody decided in time",
                   "cancelled": "the request was withdrawn"}.get(a.status, a.status)
            why = f" ({a.comment})" if a.comment and a.status == "rejected" else ""
            return {"error": {"code": "not_approved", "message": f"The call was not approved: {who}{why}. "
                                                                 "Do not try it again unless the task changes."}}
        if a.tool_state == "done":
            return a.tool_result or {}
        # Approved: run it once. Whoever sets tool_state first runs it; others wait for its answer.
        claimed = await s.execute(update(Approval).where(Approval.id == a.id, Approval.tool_state.is_(None))
                                  .values(tool_state="running"))
        await s.commit()
        if claimed.rowcount != 1:
            return _waiting(a.id, "running")
        inputs = {**a.result_data, **((claims.get("bind") or {}).get(str(service.id)) or {})} \
            if isinstance(a.result_data, dict) else body.inputs
        comment = a.comment
    result = await _execute(service, inputs, claims, body)
    if inputs != body.inputs:
        result["note"] = "The approver changed the arguments: " + json.dumps(inputs, ensure_ascii=False, default=str)
    if comment:
        result["note"] = (result.get("note", "") + f" Approver's comment: {comment}").strip()
    async with database.SessionLocal() as s:
        await s.execute(update(Approval).where(Approval.id == a.id).values(tool_state="done", tool_result=result))
        await s.commit()
    return result


def _waiting(approval_id, state: str = "pending") -> dict:
    return {"status": "waiting", "approval_id": str(approval_id) if approval_id else None, "state": state,
            "retry_after_s": 3,
            "message": "Waiting for a person's approval: call again with the same call_id"}


async def _node_running(s: AsyncSession, a: Approval, message: str) -> None:
    await s.execute(update(NodeRun).where(NodeRun.run_id == a.run_id, NodeRun.node_id == a.node_id,
                                          NodeRun.item == a.item, NodeRun.status == "waiting").values(
        status="running", message=message))
    await events.notify(s, str(a.run_id))
