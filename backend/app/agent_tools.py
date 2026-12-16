"""Tools for agent nodes: registered services an agent may call while it runs.

A service config field marked {"x-services": true} (an array of service names, `name` or
`name@version`) lists them. Before the call, the worker resolves the names and hands the service
`context.tools`: the tools (name, description, input schema), the address to call them at, and a
token signed for this run and node only, valid for these services and FLOWFORGE_AGENT_TOOLS_TTL_S.

The agent calls `POST {url}` with that token; the platform checks the inputs, signs file URLs,
invokes the service through its adapter (so MCP and REST services work too, with their tokens),
waits for jobs, and answers `{outputs, usage}`, or `{error}` for the agent to recover from.

A config field marked {"x-tool-approval": true} (an object: `tools`, `approvers`, `expires_after_h`)
makes calls to some tools wait for a person: the platform opens an approval request and answers
`{"status": "waiting"}` until it is decided (the agent calls again with the same call_id). This is in
the signed token, so the agent cannot skip it.

An input field marked {"x-tool-arguments": true} (an object: service name → {argument: value}) binds
arguments: the platform sets them on every call to that service, whatever the agent sends, and the
agent does not see them in the tool's schema. Mapped from the run (e.g. the signed-in user's e-mail,
`params.chat.user.email`), they scope a tool to the person asking. Also in the signed token.

A config field marked {"x-tool-config": true} (service name → config) gives tools their config (a
search tool's collection and embedding model...). Not for secrets: the token carries it, readable
by the agent; declared models are resolved by the platform at each call, keys included.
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
APPROVAL_FIELD = "x-tool-approval"
BIND_FIELD = "x-tool-arguments"
CONFIG_FIELD = "x-tool-config"
APPROVAL_NOTE = " (Each call waits for a person's approval: they may change the arguments, or refuse.)"
MAX_APPROVAL_WAIT_H = 7 * 24
AUDIENCE = "flowforge-tools"
JOB_POLL_S = 1.0


class ToolsError(Exception):
    pass


def service_fields(config_schema: dict | None) -> list[str]:
    props = (config_schema or {}).get("properties") or {}
    return [name for name, p in props.items() if isinstance(p, dict) and p.get(SERVICES_FIELD)]


def approval_settings(config_schema: dict | None, config: dict) -> dict | None:
    """{tools: [refs], approvers: [e-mails], expires_h} from the field marked x-tool-approval, if any tool is listed."""
    props = (config_schema or {}).get("properties") or {}
    field = next((n for n, p in props.items() if isinstance(p, dict) and p.get(APPROVAL_FIELD)), None)
    value = config.get(field) if field else None
    if not isinstance(value, dict):
        return None
    tools = [t for t in value.get("tools") or [] if isinstance(t, str) and t.strip()]
    if not tools:
        return None
    hours = value.get("expires_after_h")
    hours = 24.0 if hours is None else float(hours)
    return {"tools": tools, "expires_h": min(hours, MAX_APPROVAL_WAIT_H) if hours > 0 else MAX_APPROVAL_WAIT_H,
            "approvers": [a.strip().lower() for a in value.get("approvers") or [] if isinstance(a, str) and a.strip()]}


def bindings(input_schema: dict | None, inputs: dict) -> dict[str, dict]:
    """{service name: {argument: value}} from the input field marked x-tool-arguments, if any."""
    props = (input_schema or {}).get("properties") or {}
    field = next((n for n, p in props.items() if isinstance(p, dict) and p.get(BIND_FIELD)), None)
    value = inputs.get(field) if field else None
    if not isinstance(value, dict):
        return {}
    return {str(k).partition("@")[0]: v for k, v in value.items() if isinstance(v, dict) and v}


def tool_configs(config_schema: dict | None, config: dict) -> dict[str, dict]:
    """{service name: config} from the field marked x-tool-config, if any."""
    props = (config_schema or {}).get("properties") or {}
    field = next((n for n, p in props.items() if isinstance(p, dict) and p.get(CONFIG_FIELD)), None)
    value = config.get(field) if field else None
    if not isinstance(value, dict):
        return {}
    return {str(k).partition("@")[0]: v for k, v in value.items() if isinstance(v, dict) and v}


def without(schema: dict, names) -> dict:
    """The input schema without the bound arguments."""
    schema = dict(schema)
    schema["properties"] = {k: v for k, v in (schema.get("properties") or {}).items() if k not in names}
    if schema.get("required"):
        schema["required"] = [k for k in schema["required"] if k not in names]
    return schema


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
        if rows[0].adapter == "builtin":
            raise ToolsError(f"{ref!r} is a built-in node, not a tool")
        if rows[0].id not in {s.id for s in out}:
            out.append(rows[0])
    return out


def describe(s: Service) -> dict:
    m = s.manifest or {}
    text = (m.get("description") or s.description or m.get("title") or s.title or s.name).strip()
    return {"name": tool_name(s), "service": f"{s.name}@{s.version}", "description": text[:1024],
            "input_schema": m.get("input_schema") or {"type": "object", "properties": {}}}


def mint(run_id: str, node_id: str, item: int, service_ids: list[uuid.UUID], approval: dict | None = None,
         approve_ids: list[uuid.UUID] | None = None, bind: dict[str, dict] | None = None,
         cfg: dict[str, dict] | None = None) -> str:
    st = get_settings()
    now = int(time.time())
    claims = {"aud": AUDIENCE, "run": run_id, "node": node_id, "item": item, "svc": [str(i) for i in service_ids],
              "iat": now, "exp": now + st.agent_tools_ttl_s}
    if approval and approve_ids:
        claims["approve"] = [str(i) for i in approve_ids]
        claims["approvers"], claims["approve_h"] = approval["approvers"], approval["expires_h"]
        claims["exp"] += int(approval["expires_h"] * 3600)  # the agent may wait that long for a decision
    if bind:
        claims["bind"] = bind
    if cfg:
        claims["cfg"] = cfg
    return jwt.encode(claims, st.secret_key, algorithm="HS256")


def verify(token: str) -> dict:
    try:
        return jwt.decode(token, get_settings().secret_key, algorithms=["HS256"], audience=AUDIENCE)
    except jwt.PyJWTError as e:
        raise ToolsError(f"invalid tool token: {e}") from None


async def for_call(db: AsyncSession, config_schema: dict | None, config: dict, run_id: str, node_id: str,
                   item: int, bound: dict[str, dict] | None = None) -> dict | None:
    """`context.tools` for one call, or None when the service takes no tools. `bound`: see bindings()."""
    fields = service_fields(config_schema)
    refs = [r for f in fields for r in (config.get(f) or []) if isinstance(r, str) and r.strip()]
    if not fields:
        return None
    approval = approval_settings(config_schema, config)
    gated = await resolve(db, approval["tools"]) if approval else []
    services = await resolve(db, refs + [f"{g.name}@{g.version}" for g in gated])  # gated tools are tools too
    names = [tool_name(s) for s in services]
    dup = {n for n in names if names.count(n) > 1}
    if dup:
        raise ToolsError(f"two tools would be named {', '.join(sorted(dup))}: pick one version")
    gated_ids = {g.id for g in gated}
    bound = bound or {}
    configs = tool_configs(config_schema, config)
    for what, given in (("tool arguments", bound), ("tool config", configs)):
        unknown = set(given) - {s.name for s in services}
        if unknown:
            raise ToolsError(f"{what} for {', '.join(sorted(unknown))}, which is not one of the tools")
    for s in services:
        if configs.get(s.name):
            from .contract import validate_instance
            errors = validate_instance((s.manifest or {}).get("config_schema") or {"type": "object"}, configs[s.name])
            if errors:
                raise ToolsError(f"tool config for {s.name}: " + "; ".join(errors))
    cfg = {str(s.id): configs[s.name] for s in services if configs.get(s.name)}
    bind: dict[str, dict] = {}
    listed = []
    for s in services:
        d = describe(s)
        if bound.get(s.name):
            bind[str(s.id)] = bound[s.name]
            d["input_schema"] = without(d["input_schema"], bound[s.name])
        if s.id in gated_ids:
            d["approval"] = True
            d["description"] = (d["description"][:1024 - len(APPROVAL_NOTE)] + APPROVAL_NOTE)
        listed.append(d)
    return {"url": get_settings().internal_api_url.rstrip("/") + "/api/tools/call",
            "token": mint(run_id, node_id, item, [s.id for s in services], approval, list(gated_ids), bind, cfg),
            "list": listed}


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
