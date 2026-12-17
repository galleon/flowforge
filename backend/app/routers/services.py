import json
import time
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

import httpx

from .. import access, invocation, model_registry, openapi
from ..adapters import mcp as mcp_adapter
from ..adapters.http import make_client
from ..adapters import AdapterError, ServiceTarget, adapter_config_schema, adapter_kinds, build_adapter
from ..contract import Manifest, node_output_schema, validate_instance
from ..db import get_db
from ..deps import can_edit, current_user, require
from ..models import NodeCache, Role, Service, User, Workflow, WorkflowVersion
from ..schemas import (
    McpImport,
    McpSource,
    OpenAPIImport,
    OpenAPISource,
    ServiceCreate,
    ServiceImport,
    ServiceOut,
    ServiceSummary,
    ServiceUpdate,
    TestInvokeIn,
    TestInvokeOut,
)
from ..security import decrypt_secret, encrypt_secret

router = APIRouter(prefix="/services", tags=["services"])


# ---------------------------------------------------------------------------- helpers
def to_out(s: Service) -> ServiceOut:
    return ServiceOut(
        id=s.id, name=s.name, version=s.version, title=s.title, description=s.description, mode=s.mode,
        tags=s.tags or [], adapter=s.adapter, adapter_config=s.adapter_config or {},
        has_auth_token=bool(s.auth_token_enc), manifest=s.manifest, owner_id=s.owner_id,
        owner_email=s.owner.email if s.owner else None, last_health=s.last_health,
        last_checked_at=s.last_checked_at, created_at=s.created_at, updated_at=s.updated_at,
    )


def adapter_error(e: AdapterError) -> HTTPException:
    return HTTPException(502 if e.status is None or e.status >= 500 else 422, detail=e.to_dict())


def make_adapter(kind: str, adapter_config: dict, manifest: dict | None, token: str | None):
    try:
        return build_adapter(kind, ServiceTarget(adapter_config=adapter_config, manifest=manifest, auth_token=token))
    except ValidationError as e:
        raise HTTPException(422, detail={"code": "invalid_adapter_config", "errors": e.errors(include_url=False)})
    except AdapterError as e:
        raise HTTPException(422, detail=e.to_dict())


def adapter_for(s: Service):
    token = decrypt_secret(s.auth_token_enc) if s.auth_token_enc else None
    return make_adapter(s.adapter, s.adapter_config, s.manifest, token)


def parse_manifest(raw: dict) -> Manifest:
    try:
        return Manifest.model_validate(raw)
    except ValidationError as e:
        raise HTTPException(422, detail={"code": "invalid_manifest", "errors": e.errors(include_url=False)})


async def get_service(db: AsyncSession, service_id: uuid.UUID) -> Service:
    s = await db.get(Service, service_id)
    if not s:
        raise HTTPException(404, "service not found")
    return s


def check_edit(user: User, s: Service) -> None:
    if s.adapter == "builtin":
        raise HTTPException(409, "built-in services come with the platform: they cannot be changed or removed")
    if not can_edit(user, s.owner_id):
        raise HTTPException(403, "only the owner or an admin can modify this service")


async def workflows_using(db: AsyncSession, service_id: uuid.UUID) -> list[str]:
    """Names of workflows whose draft or any published version uses the service."""
    sid = str(service_id)

    def uses(graph: dict | None) -> bool:
        return any(n.get("service_id") == sid for n in (graph or {}).get("nodes") or [])

    names = {w.name for w in (await db.execute(select(Workflow))).scalars() if uses(w.draft)}
    rows = await db.execute(select(Workflow.name, WorkflowVersion.graph).join(Workflow, Workflow.id == WorkflowVersion.workflow_id))
    names |= {name for name, graph in rows if uses(graph)}
    return sorted(names)


# ---------------------------------------------------------------------------- catalogue
@router.get("/adapters")
async def list_adapters(_: User = Depends(current_user)):
    """Available adapter kinds with the JSON Schema of their settings (drives the UI form)."""
    return [{"kind": k, "config_schema": adapter_config_schema(k)} for k in adapter_kinds() if k != "builtin"]


@router.get("", response_model=list[ServiceSummary])
async def list_services(
    q: str | None = None, tag: str | None = None, mode: str | None = None,
    db: AsyncSession = Depends(get_db), _: User = Depends(current_user),
):
    stmt = select(Service).order_by(Service.name, Service.version)
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.where(or_(Service.name.ilike(like), Service.title.ilike(like), Service.description.ilike(like)))
    if mode:
        stmt = stmt.where(Service.mode == mode)
    rows = (await db.execute(stmt)).scalars().all()
    if tag:
        rows = [r for r in rows if tag in (r.tags or [])]
    return [ServiceSummary.model_validate(r, from_attributes=True) for r in rows]


@router.get("/{service_id}", response_model=ServiceOut)
async def read_service(service_id: uuid.UUID, db: AsyncSession = Depends(get_db), _: User = Depends(current_user)):
    return to_out(await get_service(db, service_id))


# ------------------------------------------------------------------------- registration
@router.post("", response_model=ServiceOut, status_code=201)
async def create_service(body: ServiceCreate, db: AsyncSession = Depends(get_db), user: User = Depends(require(Role.editor))):
    if body.adapter == "builtin":
        raise HTTPException(422, "built-in services come with the platform")
    adapter = make_adapter(body.adapter, body.adapter_config, body.manifest.model_dump() if body.manifest else None, body.auth_token)
    if body.manifest is not None:
        manifest = body.manifest
    else:
        try:
            manifest = parse_manifest(await adapter.describe())
        except AdapterError as e:
            raise adapter_error(e)

    return await _register(db, user, body.adapter, adapter, manifest, body.auth_token)


async def _register(db: AsyncSession, user: User, kind: str, adapter, manifest: Manifest, token: str | None,
                    commit: bool = True) -> ServiceOut:
    exists = await db.execute(select(Service).where(Service.name == manifest.name, Service.version == manifest.version))
    if exists.scalar_one_or_none():
        raise HTTPException(409, f"service {manifest.name}@{manifest.version} already registered")

    s = Service(
        name=manifest.name, version=manifest.version, title=manifest.title or manifest.name,
        description=manifest.description, mode=manifest.mode, tags=manifest.tags,
        manifest=manifest.model_dump(exclude_none=True), adapter=kind,
        adapter_config=adapter.config.model_dump(mode="json", exclude_none=True),
        auth_token_enc=encrypt_secret(token) if token else None, owner_id=user.id,
    )
    healthy = await adapter.health()
    s.last_health, s.last_checked_at = ("ok" if healthy else "down"), datetime.now(timezone.utc)
    db.add(s)
    await db.commit()
    await db.refresh(s, ["owner"])
    return to_out(s)


@router.post("/import", response_model=ServiceOut, status_code=201)
async def import_native(body: ServiceImport, db: AsyncSession = Depends(get_db), user: User = Depends(require(Role.editor))):
    """Register a native (SDK) service from its URL: the manifest is read from GET /describe."""
    return await create_service(
        ServiceCreate(adapter="native", adapter_config={"base_url": body.base_url}, auth_token=body.auth_token),
        db=db, user=user,
    )


# ------------------------------------------------------------------------------ OpenAPI
async def _openapi_doc(body: OpenAPISource) -> tuple[dict, str | None]:
    if body.document is not None:
        raw, url = body.document, None
    elif body.url:
        url = body.url
        try:
            async with make_client("", timeout=20) as c:
                r = await c.get(url, follow_redirects=True)
        except httpx.HTTPError as e:
            raise HTTPException(422, detail={"code": "openapi_unreachable", "message": f"cannot fetch {url}: {e}"})
        if r.status_code >= 400:
            raise HTTPException(422, detail={"code": "openapi_unreachable", "message": f"{url}: HTTP {r.status_code}"})
        if len(r.content) > 5_000_000:
            raise HTTPException(422, detail={"code": "invalid_openapi", "message": "document larger than 5 MB"})
        raw = r.text
    else:
        raise HTTPException(422, detail={"code": "invalid_openapi", "message": "give a url or a document"})
    try:
        return openapi.load(raw), url
    except openapi.OpenAPIError as e:
        raise HTTPException(422, detail={"code": "invalid_openapi", "message": str(e)})


def _ops(doc: dict, url: str | None, body: OpenAPISource) -> list[openapi.Operation]:
    if body.base_url:
        doc = {**doc, "servers": [{"url": body.base_url}]}
    prefix = openapi.slug((doc.get("info") or {}).get("title") or "api") if body.prefix is None else body.prefix
    return openapi.operations(doc, url, prefix=prefix.strip())


@router.post("/openapi/preview")
async def openapi_preview(body: OpenAPISource, db: AsyncSession = Depends(get_db), _: User = Depends(require(Role.editor))):
    """What importing this OpenAPI document would register: one service per operation."""
    doc, url = await _openapi_doc(body)
    ops = _ops(doc, url, body)
    have = {(n, v): i for i, n, v in (await db.execute(select(Service.id, Service.name, Service.version))).all()}
    info = doc.get("info") or {}
    return {
        "title": info.get("title"), "version": info.get("version"), "description": info.get("description") or "",
        "base_url": openapi.base_url_of(doc, url) if not body.base_url else body.base_url.rstrip("/"),
        "prefix": openapi.slug(info.get("title") or "api") if body.prefix is None else body.prefix,
        "operations": [{**o.to_dict(), "registered": have.get((o.name, (o.manifest or {}).get("version")))} for o in ops],
    }


@router.post("/openapi/import")
async def openapi_import(body: OpenAPIImport, db: AsyncSession = Depends(get_db), user: User = Depends(require(Role.editor))):
    """Register the chosen operations (by key, e.g. "GET /books/{id}") as `rest` services."""
    doc, url = await _openapi_doc(body)
    ops = {o.key: o for o in _ops(doc, url, body)}
    created, skipped = [], []
    for key in dict.fromkeys(body.operations):
        o = ops.get(key)
        if o is None:
            skipped.append({"key": key, "reason": "no such operation"})
            continue
        if not o.supported:
            skipped.append({"key": key, "reason": o.reason})
            continue
        adapter = make_adapter("rest", o.adapter_config, o.manifest, body.auth_token)
        try:
            created.append(await _register(db, user, "rest", adapter, Manifest.model_validate(o.manifest), body.auth_token))
        except HTTPException as e:
            skipped.append({"key": key, "reason": e.detail if isinstance(e.detail, str) else str(e.detail)})
    return {"created": created, "skipped": skipped}


# ------------------------------------------------------------------------------ MCP
async def _mcp_tools(body: McpSource) -> tuple[dict, list[dict], str]:
    try:
        info, tools = await mcp_adapter.server_tools(body.url, body.auth_token, body.headers)
    except mcp_adapter.McpError as e:
        raise HTTPException(422, detail={"code": "mcp_unreachable", "message": e.message})
    prefix = mcp_adapter.slug(info.get("name") or "mcp") if body.prefix is None else body.prefix.strip()
    return info, tools, prefix


@router.post("/mcp/preview")
async def mcp_preview(body: McpSource, db: AsyncSession = Depends(get_db), _: User = Depends(require(Role.editor))):
    """What importing this MCP server would register: one service per tool."""
    info, tools, prefix = await _mcp_tools(body)
    have = {(n, v): i for i, n, v in (await db.execute(select(Service.id, Service.name, Service.version))).all()}
    out = []
    for t in tools:
        m = mcp_adapter.tool_manifest(t, info, prefix)
        out.append({"tool": t["name"], "name": m["name"], "version": m["version"], "title": m["title"],
                    "description": m["description"], "structured": bool(t.get("outputSchema")),
                    "read_only": bool((t.get("annotations") or {}).get("readOnlyHint")),
                    "registered": have.get((m["name"], m["version"]))})
    return {"name": info.get("name"), "version": info.get("version"), "instructions": info.get("instructions"),
            "prefix": prefix, "tools": out}


@router.post("/mcp/import")
async def mcp_import(body: McpImport, db: AsyncSession = Depends(get_db), user: User = Depends(require(Role.editor))):
    """Register the chosen tools of an MCP server as `mcp` services."""
    info, tools, prefix = await _mcp_tools(body)
    by_name = {t["name"]: t for t in tools}
    created, skipped = [], []
    for name in dict.fromkeys(body.tools):
        t = by_name.get(name)
        if t is None:
            skipped.append({"tool": name, "reason": "no such tool"})
            continue
        manifest = mcp_adapter.tool_manifest(t, info, prefix)
        cfg = {"url": body.url, "tool": name, "prefix": prefix, "headers": body.headers,
               "structured": bool(t.get("outputSchema"))}
        adapter = make_adapter("mcp", cfg, manifest, body.auth_token)
        try:
            created.append(await _register(db, user, "mcp", adapter, Manifest.model_validate(manifest), body.auth_token))
        except HTTPException as e:
            skipped.append({"tool": name, "reason": e.detail if isinstance(e.detail, str) else str(e.detail)})
    return {"created": created, "skipped": skipped}


@router.patch("/{service_id}", response_model=ServiceOut)
async def update_service(service_id: uuid.UUID, body: ServiceUpdate, db: AsyncSession = Depends(get_db),
                         user: User = Depends(require(Role.editor))):
    s = await get_service(db, service_id)
    check_edit(user, s)
    if body.adapter_config is not None:
        s.adapter_config = make_adapter(s.adapter, body.adapter_config, s.manifest, None).config.model_dump(mode="json", exclude_none=True)
    if body.auth_token is not None:
        s.auth_token_enc = encrypt_secret(body.auth_token) if body.auth_token else None
    for f in ("title", "description", "tags"):
        if getattr(body, f) is not None:
            setattr(s, f, getattr(body, f))
    await db.commit()
    await db.refresh(s, ["owner"])
    return to_out(s)


@router.post("/{service_id}/refresh", response_model=ServiceOut)
async def refresh_manifest(service_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require(Role.editor))):
    """Re-read the manifest from the service. A different version must be registered as a new service."""
    s = await get_service(db, service_id)
    check_edit(user, s)
    try:
        manifest = parse_manifest(await adapter_for(s).describe())
    except AdapterError as e:
        raise adapter_error(e)
    if (manifest.name, manifest.version) != (s.name, s.version):
        raise HTTPException(409, f"service now reports {manifest.name}@{manifest.version}; register it as a new service")
    s.manifest = manifest.model_dump(exclude_none=True)
    s.mode, s.description = manifest.mode, manifest.description
    await db.commit()
    await db.refresh(s, ["owner"])
    return to_out(s)


@router.delete("/{service_id}", status_code=204)
async def delete_service(service_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require(Role.editor))):
    s = await get_service(db, service_id)
    check_edit(user, s)
    if users := await workflows_using(db, s.id):
        raise HTTPException(409, f"used by workflow(s): {', '.join(users)}. Remove it from them first")
    await db.execute(delete(NodeCache).where(NodeCache.service_id == s.id))  # (SQLite ignores ON DELETE)
    await db.delete(s)
    await db.commit()


# ------------------------------------------------------------------------------ cache
@router.get("/{service_id}/cache")
async def cache_stats(service_id: uuid.UUID, db: AsyncSession = Depends(get_db), _: User = Depends(current_user)):
    """Cached outputs of this service (nodes with `cache` reuse them)."""
    await get_service(db, service_id)
    entries, hits, last = (await db.execute(
        select(func.count(NodeCache.key), func.coalesce(func.sum(NodeCache.hits), 0), func.max(NodeCache.last_hit_at))
        .where(NodeCache.service_id == service_id))).one()
    return {"entries": entries, "hits": int(hits), "last_hit_at": last}


@router.delete("/{service_id}/cache")
async def clear_cache(service_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require(Role.editor))):
    """Forget the cached outputs of this service: the next calls run again."""
    await get_service(db, service_id)
    n = (await db.execute(delete(NodeCache).where(NodeCache.service_id == service_id))).rowcount
    await db.commit()
    return {"deleted": n}


# ---------------------------------------------------------------------- run / test console
@router.post("/{service_id}/health")
async def check_health(service_id: uuid.UUID, db: AsyncSession = Depends(get_db), _: User = Depends(current_user)):
    s = await get_service(db, service_id)
    ok = await adapter_for(s).health()
    s.last_health, s.last_checked_at = ("ok" if ok else "down"), datetime.now(timezone.utc)
    await db.commit()
    return {"status": s.last_health, "checked_at": s.last_checked_at}


@router.post("/{service_id}/test", response_model=TestInvokeOut)
async def test_invoke(service_id: uuid.UUID, body: TestInvokeIn, db: AsyncSession = Depends(get_db),
                      user: User = Depends(require(Role.editor))):
    """Call a service once with the given inputs/config (validated against its schemas)."""
    s = await get_service(db, service_id)
    if s.adapter == "builtin":
        raise HTTPException(409, f"{s.title} is a built-in node: it runs inside a workflow only")
    errors = validate_instance(s.manifest.get("input_schema"), body.inputs)
    errors += [f"config.{e}" for e in validate_instance(s.manifest.get("config_schema"), body.config)]
    if errors:
        raise HTTPException(422, detail={"code": "invalid_inputs", "errors": errors})
    await access.check_files(db, user, body.inputs)
    run_id = access.test_run_id(user)
    try:
        inputs, artifacts = await invocation.prepare(body.inputs, run_id, "test")
    except invocation.InvalidArtifact as e:
        raise HTTPException(422, detail={"code": "invalid_artifact", "message": str(e)})
    context = {"run_id": run_id, "node_id": "test", "attempt": 1, "user": user.email, "artifacts": artifacts}
    if models := await model_registry.resolve(s.manifest.get("config_schema"), body.config):
        context["models"] = models
    t0 = time.perf_counter()
    try:
        res = await adapter_for(s).invoke(inputs, body.config, context)
    except AdapterError as e:
        raise adapter_error(e)
    ms = int((time.perf_counter() - t0) * 1000)
    outputs = invocation.strip_urls(res.outputs)
    out_schema = node_output_schema(s.manifest.get("output_schema"), body.config)
    warnings = validate_instance(out_schema, outputs) if outputs is not None else []
    warnings += await invocation.check_outputs(outputs, body.inputs, artifacts.get("prefix"))
    return TestInvokeOut(status=res.status, outputs=outputs, job_id=res.job_id, output_warnings=warnings, duration_ms=ms)


@router.get("/{service_id}/jobs/{job_id}")
async def job_status(service_id: uuid.UUID, job_id: str, db: AsyncSession = Depends(get_db), _: User = Depends(current_user)):
    try:
        st = (await adapter_for(await get_service(db, service_id)).get_job(job_id)).__dict__
    except AdapterError as e:
        raise adapter_error(e)
    return {**st, "outputs": invocation.strip_urls(st.get("outputs"))}


@router.post("/{service_id}/jobs/{job_id}/cancel")
async def job_cancel(service_id: uuid.UUID, job_id: str, db: AsyncSession = Depends(get_db), _: User = Depends(require(Role.editor))):
    try:
        return (await adapter_for(await get_service(db, service_id)).cancel(job_id)).__dict__
    except AdapterError as e:
        raise adapter_error(e)


@router.get("/{service_id}/jobs/{job_id}/stream")
async def job_stream(service_id: uuid.UUID, job_id: str, request: Request, db: AsyncSession = Depends(get_db),
                     _: User = Depends(current_user)):
    """Relay the service's event stream (SSE) to the browser."""
    adapter = adapter_for(await get_service(db, service_id))
    last = request.headers.get("last-event-id")

    async def relay():
        try:
            async for ev in adapter.stream(job_id, int(last) if last and last.isdigit() else None):
                head = f"id: {ev.id}\n" if ev.id is not None else ""
                yield f"{head}event: {ev.event}\ndata: {json.dumps(ev.data)}\n\n"
        except AdapterError as e:
            yield f"event: error\ndata: {json.dumps({'error': e.to_dict()})}\n\n"

    return StreamingResponse(relay(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
