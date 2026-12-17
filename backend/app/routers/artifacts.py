from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile
from fastapi.concurrency import iterate_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from sqlalchemy.ext.asyncio import AsyncSession

from .. import access, values
from ..contract import is_artifact_ref
from ..db import get_db
from ..deps import current_user, require
from ..models import Role, User
from ..storage import Storage, StorageError, get_storage, safe_filename

router = APIRouter(prefix="/artifacts", tags=["artifacts"])

# Shown in the browser; anything else is downloaded. Never HTML/SVG/JS from the app origin.
INLINE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/avif", "application/pdf",
                "text/plain", "text/csv", "application/json", "audio/mpeg", "audio/wav", "video/mp4", "video/webm"}


def storage() -> Storage:
    s = get_storage()
    if s is None:
        raise HTTPException(503, detail={"code": "storage_disabled", "message": "file storage is not configured"})
    return s


class LinkIn(BaseModel):
    ref: dict


class LinkOut(BaseModel):
    url: str
    expires_at: int


@router.post("", status_code=201)
async def upload(file: UploadFile, st: Storage = Depends(storage), db: AsyncSession = Depends(get_db),
                 user: User = Depends(require(Role.editor))):
    """Store a file and return its artifact reference (use it as a service input)."""
    if file.size is not None and file.size > st.max_bytes:
        raise HTTPException(413, f"file larger than {st.max_bytes // (1024 * 1024)} MB")
    key = st.upload_key(file.filename)
    content_type = file.content_type or "application/octet-stream"
    try:
        await st.put(file.file, key, content_type)
        info = await st.head(key)
    except StorageError as e:
        raise HTTPException(502, detail={"code": "storage_error", "message": str(e)})
    size = info.size if info else file.size
    await access.record_upload(db, user.id, key, safe_filename(file.filename), size, content_type)
    return st.ref(key, content_type=content_type, size=size, filename=safe_filename(file.filename))


@router.post("/link", response_model=LinkOut)
async def link(body: LinkIn, st: Storage = Depends(storage), db: AsyncSession = Depends(get_db),
               user: User = Depends(current_user)):
    """A short-lived URL to download (or display) an artifact, or a run's large value, in the browser."""
    try:
        if values.is_value_ref(body.ref):  # a large value of a run (see values.py)
            key = values.key_of(body.ref)
        elif is_artifact_ref(body.ref):
            key = st.key_of(body.ref)
        else:
            raise HTTPException(422, "not an artifact reference")
    except (StorageError, values.LargeValueError) as e:
        raise HTTPException(422, str(e))
    if not await access.can_open(db, user, key):
        raise HTTPException(404, "no such file, or not yours")
    url, exp = st.browser_link(key)
    return LinkOut(url=url, expires_at=exp)


@router.get("/raw/{key:path}", include_in_schema=False)
async def raw(key: str, exp: int = Query(...), sig: str = Query(...), st: Storage = Depends(storage)):
    """Download through a link from POST /artifacts/link (no bearer token: links are signed)."""
    if not st.check_link(key, exp, sig):
        raise HTTPException(403, "link expired or invalid")
    try:
        body, info = await st.open(key)
    except StorageError:
        raise HTTPException(404, "artifact not found")
    ctype = (info.content_type or "application/octet-stream").split(";")[0].strip().lower()
    disposition = "inline" if ctype in INLINE_TYPES else "attachment"
    if ctype == "text/plain" or ctype == "text/csv" or ctype == "application/json":
        ctype += "; charset=utf-8"
    headers = {
        "Content-Disposition": f'{disposition}; filename="{safe_filename(key.rsplit("/", 1)[-1])}"',
        "Content-Length": str(info.size),
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox; default-src 'none'; img-src 'self'; media-src 'self'",
        "Cache-Control": "private, max-age=300",
    }
    return StreamingResponse(iterate_in_threadpool(body.iter_chunks(1024 * 256)), media_type=ctype, headers=headers)
