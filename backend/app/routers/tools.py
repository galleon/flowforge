"""Agent nodes call their tools here (see app.agent_tools)."""
import time
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import agent_tools, invocation
from ..adapters import AdapterError
from ..contract import validate_instance
from ..db import get_db
from ..deps import bearer
from ..models import Service
from .services import adapter_for

router = APIRouter(tags=["agent tools"])
CALL_TIMEOUT_S = 900


class ToolCall(BaseModel):
    tool: str = Field(description="The tool's name, as listed in context.tools")
    inputs: dict[str, Any] = Field(default_factory=dict)
    call_id: str | None = Field(None, max_length=100, description="The model's id for the call (kept in logs)")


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
    await db.close()

    manifest = service.manifest or {}
    errors = validate_instance(manifest.get("input_schema"), body.inputs)
    if errors:
        return {"error": {"code": "invalid_inputs", "message": "; ".join(errors)}}
    n = uuid.uuid4().hex[:8]
    where = f"{claims['node']}/tools/{body.tool}-{n}" if claims.get("item", -1) < 0 else \
        f"{claims['node']}/{claims['item']}/tools/{body.tool}-{n}"
    try:
        inputs, artifacts = await invocation.prepare(body.inputs, claims["run"], where)
    except invocation.InvalidArtifact as e:
        return {"error": {"code": "invalid_artifact", "message": str(e)}}
    ctx = {"run_id": claims["run"], "node_id": claims["node"], "attempt": 1, "artifacts": artifacts,
           "tool_call": {"tool": body.tool, "call_id": body.call_id}}
    adapter = adapter_for(service)
    try:
        res = await adapter.invoke(inputs, {}, ctx)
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
