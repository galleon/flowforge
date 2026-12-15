"""Tools for agent nodes: registered services an agent may call while it runs.

A service config field marked {"x-services": true} (an array of service names, `name` or
`name@version`) lists them. Before the call, the worker resolves the names and hands the service
`context.tools`: the tools (name, description, input schema), the address to call them at, and a
token signed for this run and node only, valid for these services and FLOWFORGE_AGENT_TOOLS_TTL_S.

The agent calls `POST {url}` with that token; the platform checks the inputs, signs file URLs,
invokes the service through its adapter (so MCP and REST services work too, with their tokens),
waits for jobs, and answers `{outputs, usage}`, or `{error}` for the agent to recover from.
"""
from __future__ import annotations

import asyncio
import re
import time
import uuid
from typing import Any

import jwt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings
from .models import Service

SERVICES_FIELD = "x-services"
AUDIENCE = "flowforge-tools"
JOB_POLL_S = 1.0


class ToolsError(Exception):
    pass


def service_fields(config_schema: dict | None) -> list[str]:
    props = (config_schema or {}).get("properties") or {}
    return [name for name, p in props.items() if isinstance(p, dict) and p.get(SERVICES_FIELD)]


def tool_name(s: Service) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", s.name).strip("_")[:64] or "tool"


async def resolve(db: AsyncSession, refs: list[str]) -> list[Service]:
    """The services named (`name`: its latest version, `name@version`: that one), in order, once each."""
    out: list[Service] = []
    for ref in refs:
        name, _, version = str(ref).strip().partition("@")
        q = select(Service).where(Service.name == name)
        if version:
            q = q.where(Service.version == version)
        rows = (await db.execute(q.order_by(Service.created_at.desc()))).scalars().all()
        if not rows:
            raise ToolsError(f"no service named {ref!r}")
        if rows[0].id not in {s.id for s in out}:
            out.append(rows[0])
    return out


def describe(s: Service) -> dict:
    m = s.manifest or {}
    text = (m.get("description") or s.description or m.get("title") or s.title or s.name).strip()
    return {"name": tool_name(s), "service": f"{s.name}@{s.version}", "description": text[:1024],
            "input_schema": m.get("input_schema") or {"type": "object", "properties": {}}}


def mint(run_id: str, node_id: str, item: int, service_ids: list[uuid.UUID]) -> str:
    st = get_settings()
    now = int(time.time())
    return jwt.encode({"aud": AUDIENCE, "run": run_id, "node": node_id, "item": item,
                       "svc": [str(i) for i in service_ids], "iat": now, "exp": now + st.agent_tools_ttl_s},
                      st.secret_key, algorithm="HS256")


def verify(token: str) -> dict:
    try:
        return jwt.decode(token, get_settings().secret_key, algorithms=["HS256"], audience=AUDIENCE)
    except jwt.PyJWTError as e:
        raise ToolsError(f"invalid tool token: {e}") from None


async def for_call(db: AsyncSession, config_schema: dict | None, config: dict, run_id: str, node_id: str,
                   item: int) -> dict | None:
    """`context.tools` for one call, or None when the service takes no tools."""
    fields = service_fields(config_schema)
    refs = [r for f in fields for r in (config.get(f) or []) if isinstance(r, str) and r.strip()]
    if not fields:
        return None
    services = await resolve(db, refs)
    names = [tool_name(s) for s in services]
    dup = {n for n in names if names.count(n) > 1}
    if dup:
        raise ToolsError(f"two tools would be named {', '.join(sorted(dup))}: pick one version")
    return {"url": get_settings().internal_api_url.rstrip("/") + "/api/tools/call",
            "token": mint(run_id, node_id, item, [s.id for s in services]),
            "list": [describe(s) for s in services]}


async def wait_job(adapter, job_id: str, deadline: float) -> tuple[dict, Any]:
    """(final state, usage) of a service job."""
    while True:
        st = await adapter.get_job(job_id)
        if st.status in ("succeeded", "failed", "cancelled"):
            return {"status": st.status, "outputs": st.outputs, "error": st.error}, st.usage
        if time.monotonic() > deadline:
            try:
                await adapter.cancel(job_id)
            finally:
                return {"status": "failed", "error": {"code": "timeout", "message": "the tool took too long"}}, st.usage
        await asyncio.sleep(JOB_POLL_S)
