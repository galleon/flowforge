"""Flowforge as an MCP server (streamable HTTP, JSON answers, stateless): POST /api/mcp.

Each instance whose owner turned on "Offer as an MCP tool" is a tool: calling it starts a run of
that instance (parameters merged over the saved ones, as a webhook does) and waits for it to end
(FLOWFORGE_MCP_WAIT_S, 240 s by default). A run still going after that is returned with its id:
`get_run` gives its state later. Files are passed inline (`content_base64`) or as references to
files already in Flowforge.

Sign-in: `Authorization: Bearer <token>`: a personal API token (Account page), a sign-in token, or
an access token from the standard MCP sign-in flow (OAuth, app/oauth.py). Without one, the 401 says
where to sign in. The tools run as that user, who must be an editor or an admin (viewers see no tools).
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import copy
import io
import json
import os
import re
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import access, oauth
from .. import db as dbm
from ..db import get_db
from ..deps import ROLE_RANK, bearer, current_user
from ..models import Approval, Instance, Role, Run, RunStatus, TERMINAL_RUN, User, WorkflowVersion
from ..storage import StorageError, get_storage, safe_filename
from .runs import launch, run_out

router = APIRouter(tags=["mcp"])

SERVER_VERSION = "1.0.0"
HANDSHAKE_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
WAIT_S = float(os.environ.get("FLOWFORGE_MCP_WAIT_S", "240"))
MAX_FILE_MB = 25  # inline files (base64 in the JSON-RPC message)

FILE_SCHEMA = {
    "type": "object",
    "description": "A file: its content inline (filename, content_type, content_base64), or a Flowforge file "
                   "reference returned by an earlier run ({\"$artifact\": …}).",
    "properties": {
        "filename": {"type": "string"},
        "content_type": {"type": "string", "description": "e.g. application/pdf"},
        "content_base64": {"type": "string", "description": "The file's bytes, base64-encoded"},
    },
}
GET_RUN = {
    "name": "get_run",
    "title": "Flowforge run status",
    "description": "The status of a Flowforge run, and its outputs or error once it has ended. Use it for a run "
                   "that was still going when its tool call returned.",
    "inputSchema": {"type": "object", "properties": {"run_id": {"type": "string", "description": "The run id"}},
                    "required": ["run_id"]},
    "annotations": {"readOnlyHint": True, "openWorldHint": False},
}


LIST_APPROVALS = {
    "name": "list_approvals",
    "title": "Flowforge approvals waiting for you",
    "description": "Approval requests from Flowforge runs that are waiting for a decision you may take: what to "
                   "approve, details, the data, and until when. Decide with decide_approval.",
    "inputSchema": {"type": "object", "properties": {}},
    "annotations": {"readOnlyHint": True, "openWorldHint": False},
}
DECIDE_APPROVAL = {
    "name": "decide_approval",
    "title": "Approve or reject a Flowforge request",
    "description": "Approve or reject an approval request (from list_approvals); the run waiting for it goes on. "
                   "Only decide what the person you work for asked you to decide.",
    "inputSchema": {"type": "object", "required": ["approval_id", "approve"], "properties": {
        "approval_id": {"type": "string"},
        "approve": {"type": "boolean", "description": "true: approve; false: reject"},
        "comment": {"type": "string", "description": "Why, for the run's record"},
        "data": {"description": "Only for requests marked editable: the data as approved, edited"}}},
    "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
}


class RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code, self.message = code, message


# --------------------------------------------------------------------------- tools
def tool_name(workflow: str, instance: str) -> str:
    raw = f"{workflow}__{instance}"
    return re.sub(r"[^A-Za-z0-9_-]+", "_", raw).strip("_")[:64] or "workflow"


def _is_file(s: Any) -> bool:
    return isinstance(s, dict) and s.get("format") == "artifact"


def _inline_files(schema: dict) -> dict:
    """The parameters schema as MCP clients see it: files become FILE_SCHEMA."""
    def walk(s: Any) -> Any:
        if _is_file(s):
            return copy.deepcopy(FILE_SCHEMA) | ({"description": s["description"] + ". " + FILE_SCHEMA["description"]}
                                                if s.get("description") else {})
        if isinstance(s, dict):
            return {k: walk(v) for k, v in s.items()}
        if isinstance(s, list):
            return [walk(v) for v in s]
        return s
    return walk(schema)


async def _offered(db: AsyncSession) -> list[tuple[str, Instance, dict]]:
    """(tool name, instance, its version's graph) of every instance offered over MCP."""
    insts = (await db.execute(select(Instance).where(Instance.mcp_enabled.is_(True)))).scalars().unique().all()
    out, seen = [], set()
    for inst in sorted(insts, key=lambda i: (i.workflow.name, i.name)):
        version = inst.version or inst.workflow.latest_version
        if version is None:
            continue
        v = (await db.execute(select(WorkflowVersion).where(
            WorkflowVersion.workflow_id == inst.workflow_id, WorkflowVersion.version == version))).scalar_one_or_none()
        if v is None:
            continue
        name = tool_name(inst.workflow.name, inst.name)
        if name in seen:  # names cut at 64 characters can collide
            name = f"{name[:55]}_{inst.id.hex[:8]}"
        seen.add(name)
        out.append((name, inst, v.graph or {}))
    return out


def describe(name: str, inst: Instance, graph: dict) -> dict:
    params = copy.deepcopy(graph.get("params_schema") or {"type": "object", "properties": {}})
    params.setdefault("type", "object")
    saved = set((inst.params or {}).keys())
    if params.get("required"):
        params["required"] = [r for r in params["required"] if r not in saved]  # saved values are defaults
    for k in saved & set((params.get("properties") or {}).keys()):
        if not _is_file(params["properties"][k]):
            params["properties"][k]["default"] = inst.params[k]
    w = inst.workflow
    text = " ".join(x for x in [w.description.strip() if w.description else "", inst.description.strip()] if x)
    outputs = ", ".join(sorted((graph.get("outputs") or {}).keys()))
    return {
        "name": name,
        "title": f"{w.title or w.name} ({inst.name})",
        "description": (f"{text} " if text else "") + f"Runs the Flowforge workflow \"{w.title or w.name}\" with its "
                       f"\"{inst.name}\" settings and returns the run's outputs" + (f" ({outputs})" if outputs else "")
                       + ". Parameters left out take the instance's saved values.",
        "inputSchema": _inline_files(params),
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    }


async def _store_file(value: Any, where: str) -> Any:
    if isinstance(value, dict) and "$artifact" in value:
        return value
    if not isinstance(value, dict) or "content_base64" not in value:
        raise RpcError(-32602, f"{where}: a file is {{filename, content_type, content_base64}} or a file reference")
    st = get_storage()
    if st is None:
        raise RpcError(-32603, "file storage is not configured on this Flowforge")
    try:
        data = base64.b64decode(value["content_base64"], validate=True)
    except (binascii.Error, ValueError, TypeError):
        raise RpcError(-32602, f"{where}: content_base64 is not valid base64") from None
    if len(data) > min(st.max_bytes, MAX_FILE_MB * 1024 * 1024):
        raise RpcError(-32602, f"{where}: larger than {MAX_FILE_MB} MB (inline files are capped)")
    name = safe_filename(value.get("filename") or "file")
    ctype = value.get("content_type") or "application/octet-stream"
    key = st.upload_key(name)
    try:
        await st.put(io.BytesIO(data), key, ctype)
    except StorageError as e:
        raise RpcError(-32603, f"could not store {name}: {e}") from None
    return st.ref(key, content_type=ctype, filename=name, size=len(data))


async def _files_in(args: dict, schema: dict) -> dict:
    props = schema.get("properties") or {}
    out = dict(args)
    for k, v in args.items():
        p = props.get(k)
        if _is_file(p):
            out[k] = await _store_file(v, k)
        elif isinstance(p, dict) and p.get("type") == "array" and _is_file(p.get("items")) and isinstance(v, list):
            out[k] = [await _store_file(x, f"{k}[{i}]") for i, x in enumerate(v)]
    return out


def _result(payload: dict, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": json.dumps(payload, default=str, ensure_ascii=False)}],
            "structuredContent": payload, "isError": error}


def _payload(run_id: uuid.UUID, status: str, base_url: str, outputs=None, error=None) -> dict:
    p = {"run_id": str(run_id), "status": status, "run_url": f"{base_url}/runs/{run_id}"}
    if outputs is not None:
        p["outputs"] = outputs
    if error is not None:
        p["error"] = error
    if status not in ("succeeded", "failed", "cancelled"):
        p["note"] = "Still running: call get_run with this run_id later."
    return p


async def _wait(run_id: uuid.UUID, base_url: str, wait: float) -> dict:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    while True:
        async with dbm.SessionLocal() as s:
            r = await s.get(Run, run_id)
            if r is None:
                raise RpcError(-32602, "run not found")
            if RunStatus(r.status) in TERMINAL_RUN:
                out = await run_out(s, r)
                return _result(_payload(run_id, out.status, base_url, out.outputs, out.error), out.status != "succeeded")
            status = r.status
        if loop.time() >= deadline:
            return _result(_payload(run_id, status, base_url))
        await asyncio.sleep(0.5)


async def _approvals_tool(db: AsyncSession, user: User, name: str, args: dict, base_url: str) -> dict:
    from .approvals import _MISSING, list_approvals, out, record_decision

    if name == "list_approvals":
        rows = await list_approvals(status="pending", mine=True, db=db, user=user)
        items = [{"approval_id": str(a.id), "kind": a.kind, "tool": a.tool, "title": a.title, "details": a.details,
                  "data": a.data,
                  "editable": a.editable, "workflow": a.workflow_title, "node": a.node_id,
                  "requested_by": a.requested_by, "expires_at": a.expires_at.isoformat() if a.expires_at else None,
                  "run_url": f"{base_url}/runs/{a.run_id}"} for a in rows]
        return _result({"approvals": items, "count": len(items)})
    try:
        aid = uuid.UUID(str(args.get("approval_id")))
    except ValueError:
        raise RpcError(-32602, "approval_id is not an approval id") from None
    if not isinstance(args.get("approve"), bool):
        raise RpcError(-32602, "approve must be true or false")
    a = await db.get(Approval, aid)
    if a is None:
        raise RpcError(-32602, "approval request not found")
    try:
        a = await record_decision(db, a, user, args["approve"], args.get("comment"),
                                  args["data"] if "data" in args else _MISSING)
    except HTTPException as e:
        return _result({"status": "refused", "error": str(e.detail)}, True)
    o = out(a, user)
    return _result({"approval_id": str(o.id), "status": o.status, "run_url": f"{base_url}/runs/{o.run_id}"})


async def call_tool(db: AsyncSession, user: User, name: str, args: dict, base_url: str) -> dict:
    if name in ("list_approvals", "decide_approval"):
        return await _approvals_tool(db, user, name, args, base_url)
    if name == "get_run":
        try:
            run_id = uuid.UUID(str(args.get("run_id")))
        except ValueError:
            raise RpcError(-32602, "run_id is not a run id") from None
        run = await db.get(Run, run_id)
        if run is None or not await access.can_see_run(db, user, run):
            raise RpcError(-32602, "no such run")
        return await _wait(run_id, base_url, 0)
    match = next(((n, i, g) for n, i, g in await _offered(db) if n == name), None)
    if match is None:
        raise RpcError(-32602, f"unknown tool: {name}")
    _, inst, graph = match
    params = await _files_in(args, graph.get("params_schema") or {})
    try:
        await access.check_files(db, user, params)
        run = await launch(db, user, inst.workflow, inst.version, {**(inst.params or {}), **params}, inst, trigger="mcp")
    except HTTPException as e:
        detail = e.detail if isinstance(e.detail, str) else json.dumps(e.detail, default=str)
        return _result({"status": "refused", "error": detail}, True)  # the model can fix its arguments
    await db.close()
    return await _wait(run.id, base_url, WAIT_S)


# ------------------------------------------------------------------------ protocol
async def handle(db: AsyncSession, user: User, msg: dict, base_url: str) -> dict | None:
    """One JSON-RPC message: its answer, or None for a notification."""
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if mid is None:  # notifications (initialized, cancelled…): nothing to answer
        return None
    try:
        if method == "initialize":
            asked = params.get("protocolVersion")
            result = {"protocolVersion": asked if asked in HANDSHAKE_VERSIONS else HANDSHAKE_VERSIONS[-1],
                      "capabilities": {"tools": {"listChanged": False}},
                      "serverInfo": {"name": "flowforge", "title": "Flowforge", "version": SERVER_VERSION},
                      "instructions": "Each tool runs a Flowforge workflow instance and returns its outputs. "
                                      "Long runs return a run_id: check it with get_run."}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            tools = [describe(n, i, g) for n, i, g in await _offered(db)] if _can_run(user) else []
            result = {"tools": tools + [GET_RUN] + ([LIST_APPROVALS, DECIDE_APPROVAL] if _can_run(user) else [])}
        elif method == "tools/call":
            if not _can_run(user):
                raise RpcError(-32600, "only editors and admins can run workflows")
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                raise RpcError(-32602, "arguments must be an object")
            result = await call_tool(db, user, str(params.get("name")), args, base_url)
        else:
            raise RpcError(-32601, f"method not found: {method}")
    except RpcError as e:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": e.code, "message": e.message}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _can_run(user: User) -> bool:
    return ROLE_RANK[user.role] >= ROLE_RANK[Role.editor]


def _base_url(request: Request) -> str:
    """The web app's address as the client reached it (the run links point there)."""
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}"


async def mcp_user(request: Request, creds: HTTPAuthorizationCredentials | None = Depends(bearer),
                   db: AsyncSession = Depends(get_db)) -> User:
    """API and sign-in tokens as everywhere; OAuth access tokens here only, for this resource."""
    base = await oauth.issuer(request)

    def unauthorized(error: str | None):
        challenge = "Bearer"
        params = [f'error="{error}"'] if error else []
        if base:
            params += [f'resource_metadata="{oauth.resource_metadata_url(base)}"', f'scope="{oauth.SCOPE}"']
        if params:
            challenge += " " + ", ".join(params)
        return HTTPException(401, "not authenticated", headers={"WWW-Authenticate": challenge})

    if creds is None:
        raise unauthorized(None)
    if oauth.is_mcp_token(creds.credentials):
        user = await oauth.user_for(db, creds.credentials, oauth.resource(base)) if base else None
        if user is None:
            raise unauthorized("invalid_token")
        return user
    try:
        return await current_user(creds, db)
    except HTTPException as e:
        if e.status_code == 401:
            raise unauthorized("invalid_token") from e
        raise


@router.post("/mcp")
async def mcp_post(request: Request, db: AsyncSession = Depends(get_db), user: User = Depends(mcp_user)):
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, 400)
    base = _base_url(request)
    if isinstance(body, list):  # a batch (older revisions)
        answers = [a for m in body if isinstance(m, dict) and (a := await handle(db, user, m, base)) is not None]
        return JSONResponse(answers) if answers else Response(status_code=202)
    if not isinstance(body, dict):
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}, 400)
    if "method" not in body:  # a response from the client: we never ask anything
        return Response(status_code=202)
    answer = await handle(db, user, body, base)
    return JSONResponse(answer) if answer is not None else Response(status_code=202)


@router.get("/mcp")
async def mcp_get():
    """No server-initiated stream: this server only answers requests."""
    return Response(status_code=405, headers={"Allow": "POST"})


@router.delete("/mcp")
async def mcp_delete():
    """Stateless: there is no session to end."""
    return Response(status_code=405, headers={"Allow": "POST"})
