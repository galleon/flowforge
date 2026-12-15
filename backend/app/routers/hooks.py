"""Webhook trigger: a secret URL per instance; a POST to it starts a run.

The token in the URL is the only credential (whoever has the URL can start runs of that
instance, as its owner): it is shown once, stored as a SHA-256 hash, and can be rotated or
turned off from the instance. The body becomes the run parameters, merged over the instance's:

- `application/json`: an object of parameters;
- `multipart/form-data`: each file becomes an artifact (a list when the parameter is an array or
  the field is repeated), other fields are values (decoded as JSON when the parameter is not a
  string), and a `params` field may carry a JSON object of further parameters.

`?wait=<seconds>` (at most 600) holds the answer until the run ends: handy for scripts.
"""
import asyncio
import hashlib
import json
import secrets
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select
from starlette.datastructures import UploadFile

from .. import db as dbm
from ..models import Instance, Role, Run, TERMINAL_RUN, RunStatus, WorkflowVersion
from ..storage import StorageError, get_storage, safe_filename
from .runs import launch, run_out

router = APIRouter(prefix="/hooks", tags=["webhooks"])

TOKEN_PREFIX = "ffwh_"


def new_token() -> tuple[str, str]:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    return token, token_hash(token)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _param_types(params_schema: dict | None) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for name, prop in ((params_schema or {}).get("properties") or {}).items():
        t = prop.get("type") if isinstance(prop, dict) else None
        out[name] = set(t) if isinstance(t, list) else {t} if t else set()
    return out


async def _form_params(request: Request, types: dict[str, set[str]]) -> dict[str, Any]:
    st = get_storage()
    form = await request.form()
    params: dict[str, Any] = {}
    files: dict[str, list[dict]] = {}
    try:
        for key, value in form.multi_items():
            if isinstance(value, UploadFile):
                if st is None:
                    raise HTTPException(503, detail={"code": "storage_disabled", "message": "file storage is not configured"})
                if value.size is not None and value.size > st.max_bytes:
                    raise HTTPException(413, f"{value.filename}: larger than {st.max_bytes // (1024 * 1024)} MB")
                okey = st.upload_key(value.filename)
                ctype = value.content_type or "application/octet-stream"
                try:
                    await st.put(value.file, okey, ctype)
                    info = await st.head(okey)
                except StorageError as e:
                    raise HTTPException(502, detail={"code": "storage_error", "message": str(e)})
                files.setdefault(key, []).append(st.ref(okey, content_type=ctype, filename=safe_filename(value.filename),
                                                        size=info.size if info else value.size))
            elif key == "params":
                try:
                    extra = json.loads(value)
                except ValueError:
                    raise HTTPException(422, "the `params` field must be a JSON object")
                if not isinstance(extra, dict):
                    raise HTTPException(422, "the `params` field must be a JSON object")
                params.update(extra)
            else:
                kinds = types.get(key, set())
                if kinds and "string" not in kinds:
                    try:
                        params[key] = json.loads(value)
                        continue
                    except ValueError:
                        pass
                params[key] = value
    finally:
        await form.close()
    for key, refs in files.items():
        params[key] = refs if len(refs) > 1 or "array" in types.get(key, set()) else refs[0]
    return params


@router.post("/{token}", status_code=202)
async def trigger(token: str, request: Request, wait: float = Query(0, ge=0, le=600,
                  description="Seconds to wait for the run to end before answering")):
    """Start a run of the instance this webhook belongs to (no sign-in: the token is the credential)."""
    if not token.startswith(TOKEN_PREFIX):
        raise HTTPException(404, "unknown webhook")
    async with dbm.SessionLocal() as db:
        inst = (await db.execute(select(Instance).where(Instance.webhook_hash == token_hash(token)))).scalar_one_or_none()
        if inst is None:
            raise HTTPException(404, "unknown webhook")
        owner = inst.owner
        if owner is None or not owner.is_active or owner.role == Role.viewer:
            raise HTTPException(403, "the instance owner can no longer run workflows: re-create the webhook")
        version = inst.version or inst.workflow.latest_version
        v = (await db.execute(select(WorkflowVersion).where(
            WorkflowVersion.workflow_id == inst.workflow_id, WorkflowVersion.version == version))).scalar_one_or_none()
        types = _param_types((v.graph or {}).get("params_schema") if v else None)

        ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype == "multipart/form-data" or ctype == "application/x-www-form-urlencoded":
            params = await _form_params(request, types)
        elif ctype in ("application/json", ""):
            raw = await request.body()
            try:
                params = json.loads(raw) if raw.strip() else {}
            except ValueError:
                raise HTTPException(422, "the body is not JSON")
            if not isinstance(params, dict):
                raise HTTPException(422, "the body must be a JSON object of parameters")
        else:
            raise HTTPException(415, "send JSON or multipart/form-data")

        run = await launch(db, owner, inst.workflow, inst.version, {**(inst.params or {}), **params}, inst,
                         trigger="webhook")
        run_id = run.id

    deadline = asyncio.get_running_loop().time() + wait
    while wait and asyncio.get_running_loop().time() < deadline:
        async with dbm.SessionLocal() as db:
            r = await db.get(Run, run_id)
            if r is not None and RunStatus(r.status) in TERMINAL_RUN:
                out = await run_out(db, r)
                return JSONResponse(status_code=200, content={
                    "run_id": str(run_id), "status": out.status, "outputs": out.outputs, "error": out.error,
                    "run_path": f"/runs/{run_id}"})
        await asyncio.sleep(0.5)
    return {"run_id": str(run_id), "status": run.status, "run_path": f"/runs/{run_id}",
            "started_at": datetime.now(timezone.utc).isoformat()}
