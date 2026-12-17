"""What Flowforge keeps: the files in the file store (when each goes, deleting them: see
app/retention.py), and the vector collections (through the RAG browsing services, when registered)."""
import mimetypes
import uuid
from collections import defaultdict
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import access, model_registry, retention
from ..adapters import AdapterError
from ..db import get_db
from ..deps import require
from ..contract import is_artifact_ref
from ..models import NodeRun, Role, Run, Service, Upload, User
from ..storage import Storage, StorageError, safe_filename
from .artifacts import storage
from .services import adapter_error, adapter_for

router = APIRouter(prefix="/storage", tags=["storage"])

MAX_KEYS = 20_000  # a listing stops there (and says so)
for _ext, _type in {".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                    ".md": "text/markdown"}.items():
    mimetypes.add_type(_type, _ext)  # not in every system's table (slim images)


class Area(BaseModel):
    files: int = 0
    bytes: int = 0


class Source(BaseModel):
    name: str
    kind: str = Field(description="upload, or output (a file of a run)")
    ref: dict


class FileOut(BaseModel):
    key: str
    ref: dict = Field(description="Artifact reference (or large value reference) to open it")
    name: str
    kind: str = Field(description="upload, output or value")
    node: str | None = None
    size: int
    content_type: str | None = None
    modified: datetime
    owner_email: str | None = Field(None, description="Uploads: who gave it (unknown before it was recorded)")
    sources: list[Source] = Field(default_factory=list,
                                  description="The files its node (or loop item) was given: what it was made from")
    removal: datetime | None = Field(None, description="Uploads: when the clean-up removes it (None: see `kept`)")
    kept: str | None = Field(None, description="Why it has no removal date (used by a run, kept for good…)")


class RunFiles(BaseModel):
    run_id: str
    workflow_id: uuid.UUID | None = None
    workflow_title: str | None = Field(None, description="None when the run was deleted (the files stay)")
    version: int | None = None
    status: str | None = None
    created_at: datetime | None = None
    owner_email: str | None = Field(None, description="Who the run belongs to")
    files: int = 0
    values: int = 0
    bytes: int = 0
    modified: datetime
    removal: datetime | None = Field(None, description="When the clean-up removes the run and its files")
    kept: str | None = Field(None, description="Why it has no removal date (running, a collection, kept for good)")


class FilesOut(BaseModel):
    areas: dict[str, Area] = Field(description="uploads, outputs (files services made), values (large values)")
    truncated: bool = Field(description="More than the listing limit: totals are partial")
    uploads: list[FileOut]
    runs: list[RunFiles]
    scope: str = Field(description="mine (the files of this user's runs and uploads) or all (admins)")
    retention: dict = Field(description="The settings: runs, uploads and tests (days; None: forever), collections")


def _file(st: Storage, o: dict) -> FileOut:
    parts = o["key"].split("/")
    kind = "upload" if parts[0] == "uploads" else "value" if len(parts) > 2 and parts[2] == "values" else "output"
    if kind == "value":
        ref = {"$value": st.ref(o["key"])["$artifact"], "size": o["size"]}
    else:
        ref = st.ref(o["key"], filename=parts[-1], size=o["size"])
    ctype = "application/json" if kind == "value" else mimetypes.guess_type(parts[-1])[0]
    if ctype and kind != "value":
        ref["content_type"] = ctype
    node = "/".join(parts[2:-1]) or None if kind == "output" else None
    return FileOut(key=o["key"], ref=ref, name=parts[-1], kind=kind, node=node, size=o["size"],
                   content_type=ctype, modified=o["modified"])


def _run_uuid(s: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(s)
    except ValueError:
        return None  # a service test ("test-…")


@router.get("/files", response_model=FilesOut)
async def list_files(everyone: bool = False, st: Storage = Depends(storage), db: AsyncSession = Depends(get_db),
                     user: User = Depends(require(Role.editor))):
    """Totals, the uploads (newest first) and the runs that left files, with their workflow: the
    user's own (their uploads, the runs they see), or every file for an admin asking for `everyone`."""
    everyone = everyone and access.sees_all(user)
    try:
        uploads, t1 = await st.list("uploads/", MAX_KEYS)
        runs, t2 = await st.list("runs/", MAX_KEYS)
    except StorageError as e:
        raise HTTPException(502, detail={"code": "storage_error", "message": str(e)})

    pol = retention.Policy.current()
    used = await retention.used_uploads(db, st)
    owners = {u.key: u.owner for u in (await db.scalars(select(Upload))).unique()}
    if not everyone:
        uploads = [o for o in uploads if (owner := owners.get(o["key"])) is not None and owner.id == user.id]

    by_run: dict[str, RunFiles] = {}
    for o in runs:
        parts = o["key"].split("/")
        if len(parts) < 3:
            continue
        r = by_run.setdefault(parts[1], RunFiles(run_id=parts[1], modified=o["modified"]))
        r.modified = max(r.modified, o["modified"])
        r.bytes += o["size"]
        if parts[2] == "values":
            r.values += 1
        else:
            r.files += 1
    ids = [u for k in by_run if (u := _run_uuid(k))]
    stmt = select(Run).where(Run.id.in_(ids))
    if not everyone:  # an admin's own: as anybody's (their runs, their instances' runs, their approvals)
        stmt = stmt.where(await access.run_clause(db, user) if not access.sees_all(user) else access.own_runs(user))
    known = set()
    for run in (await db.scalars(stmt)).unique() if ids else []:
        r = by_run[str(run.id)]
        known.add(r.run_id)
        r.workflow_id, r.workflow_title, r.version = run.workflow_id, run.workflow.title, run.version
        r.status, r.created_at = run.status, run.created_at
        r.owner_email = run.created_by.email if run.created_by else None
        r.removal = pol.run_removal(run)
        if r.removal is None:
            r.kept = "kept for good" if pol.runs is None else "running"
    for rid, cols in (await retention.collection_kept(db, [u for k, r in by_run.items() if r.removal
                                                           and (u := _run_uuid(k))])).items():
        r = by_run[str(rid)]  # kept past its time while the collection exists
        r.kept = f"while collection {', '.join(sorted(cols))} exists"
    for r in by_run.values():
        if (owner := access.test_owner(r.run_id)) is not None:
            if owner == user.id.hex:
                known.add(r.run_id)
                r.owner_email = user.email
            elif everyone:
                tester = await db.get(User, uuid.UUID(owner))
                r.owner_email = tester.email if tester else None
        if r.run_id.startswith("test-"):
            r.removal, r.kept = (r.modified + pol.tests, None) if pol.tests else (None, "kept for good")
        elif r.workflow_id is None and everyone and _run_uuid(r.run_id) and not r.status:
            r.removal = r.modified + retention.ORPHAN_GRACE  # its run was deleted: at the next clean-up
    shown = [r for r in by_run.values() if everyone or r.run_id in known]

    areas = {"uploads": Area(files=len(uploads), bytes=sum(o["size"] for o in uploads)), "outputs": Area(), "values": Area()}
    for r in shown:
        areas["values"].files += r.values
        areas["outputs"].files += r.files
    for o in runs:
        parts = o["key"].split("/")
        if len(parts) >= 3 and (everyone or parts[1] in known):
            areas["values" if parts[2] == "values" else "outputs"].bytes += o["size"]

    files = []
    for o in sorted(uploads, key=lambda o: o["modified"], reverse=True)[:500]:
        f = _file(st, o)
        owner = owners.get(o["key"])
        f.owner_email = owner.email if owner else None
        if o["key"] in used:
            f.kept = f"used by {used[o['key']]}"
        elif pol.uploads:
            f.removal = o["modified"] + pol.uploads
        else:
            f.kept = "kept for good"
        files.append(f)
    days = lambda d: d.total_seconds() / 86400 if d else None  # noqa: E731
    return FilesOut(areas=areas, truncated=t1 or t2, uploads=files, scope="all" if everyone else "mine",
                    runs=sorted(shown, key=lambda r: r.modified, reverse=True),
                    retention={"runs_days": days(pol.runs), "uploads_days": days(pol.uploads),
                               "tests_days": days(pol.tests), "keep_collections": pol.keep_collections})


def _artifacts(v) -> list[dict]:
    """Every file reference in a value (inputs as recorded: large values stay references, not searched)."""
    if is_artifact_ref(v):
        return [v]
    if isinstance(v, dict):
        return [a for x in v.values() for a in _artifacts(x)]
    if isinstance(v, list):
        return [a for x in v for a in _artifacts(x)]
    return []


async def _sources(db: AsyncSession, st: Storage, run_id: uuid.UUID) -> dict[str, list[Source]]:
    """Node folder ("convert" or "convert/2" for a loop item) -> the files that node or item was given."""
    out: dict[str, list[Source]] = {}
    for n in await db.scalars(select(NodeRun).where(NodeRun.run_id == run_id)):
        folder = safe_filename(n.node_id) + ("" if n.item < 0 else f"/{n.item}")
        seen, found = set(), []
        for ref in _artifacts(n.inputs):
            try:
                key = st.key_of(ref)
            except StorageError:
                continue
            if key in seen:
                continue
            seen.add(key)
            found.append(Source(name=ref.get("filename") or key.rsplit("/", 1)[-1],
                                kind="upload" if key.startswith("uploads/") else "output", ref=ref))
        if found:
            out[folder] = found
    return out


@router.get("/files/runs/{run_id}", response_model=list[FileOut])
async def run_files(run_id: str, st: Storage = Depends(storage), db: AsyncSession = Depends(get_db),
                    user: User = Depends(require(Role.editor))):
    """The files of one run, by node, each with the files its node was given."""
    if "/" in run_id or ".." in run_id:
        raise HTTPException(422, "not a run id")
    if not await access.can_open(db, user, f"runs/{run_id}/x"):
        raise HTTPException(404, access.NOT_FOUND)
    try:
        objs, _t = await st.list(f"runs/{run_id}/", MAX_KEYS)
    except StorageError as e:
        raise HTTPException(502, detail={"code": "storage_error", "message": str(e)})
    files = [_file(st, o) for o in objs]
    if rid := _run_uuid(run_id):
        sources = await _sources(db, st, rid)
        for f in files:
            if f.node:
                f.sources = sources.get(f.node, [])
    return sorted(files, key=lambda f: (f.kind == "value", f.node or "", f.name))


class FileDeleted(BaseModel):
    bytes: int


@router.delete("/files", response_model=FileDeleted)
async def delete_file(key: str = Query(..., description="An upload's key, or a service test's folder (runs/test-…/)"),
                      st: Storage = Depends(storage), db: AsyncSession = Depends(get_db),
                      user: User = Depends(require(Role.editor))):
    """Delete an upload nothing uses (its owner or an admin), or a service test's files (the tester or
    an admin). A run's files go with the run (DELETE /api/runs/{id})."""
    parts = key.strip("/").split("/")
    if ".." in parts or len(parts) < 2:
        raise HTTPException(422, "not a file of the file store")
    gone = HTTPException(404, "no such file, or not yours")
    try:
        if parts[0] == "uploads":
            owner = await db.scalar(select(Upload.owner_id).where(Upload.key == key))
            if not access.sees_all(user) and owner != user.id:
                raise gone
            if await st.head(key) is None:
                raise gone
            used = await retention.used_uploads(db, st)
            if key in used:
                raise HTTPException(409, detail={"code": "in_use", "message": f"used by {used[key]}: delete that first"})
            return FileDeleted(bytes=await retention.delete_uploads(db, st, [key]))
        if parts[0] == "runs":
            folder = parts[1]
            if (tester := access.test_owner(folder)) is not None or folder.startswith("test-"):
                if not access.sees_all(user) and tester != user.id.hex:
                    raise gone
            elif (rid := _run_uuid(folder)) and await db.get(Run, rid) is not None:
                raise HTTPException(409, detail={"code": "run_exists", "message": "a run's files go with the run: delete the run"})
            elif not access.sees_all(user):
                raise gone
            freed = await retention.delete_prefixes(st, [f"runs/{folder}/"])
            if not freed:
                raise gone
            return FileDeleted(bytes=freed)
    except StorageError as e:
        raise HTTPException(502, detail={"code": "storage_error", "message": str(e)})
    raise HTTPException(422, "only uploads and service test files can be deleted here")


# ----------------------------------------------------------------------------- collections
BROWSE = {"collections": "rag-collections", "documents": "rag-documents", "search": "rag-search"}


async def _service(db: AsyncSession, name: str) -> Service | None:
    return await db.scalar(select(Service).where(Service.name == name).order_by(Service.created_at.desc()).limit(1))


async def _call(db: AsyncSession, what: str, inputs: dict, config: dict | None = None) -> dict:
    s = await _service(db, BROWSE[what])
    if s is None:
        raise HTTPException(404, detail={"code": "not_registered", "service": BROWSE[what],
                                         "message": f"register the {BROWSE[what]} service to browse collections"})
    context = {"run_id": f"storage-{uuid.uuid4().hex[:12]}", "node_id": what, "attempt": 1}
    if models := await model_registry.resolve(s.manifest.get("config_schema"), config or {}):
        context["models"] = models
    try:
        res = await adapter_for(s).invoke(inputs, config or {}, context)
    except AdapterError as e:
        raise adapter_error(e)
    return res.outputs or {}


class CollectionsOut(BaseModel):
    collections: list[dict]
    search: bool = Field(description="rag-search is registered: collections can be searched here")


@router.get("/collections", response_model=CollectionsOut)
async def list_collections(db: AsyncSession = Depends(get_db), _: User = Depends(require(Role.editor))):
    out = await _call(db, "collections", {})
    return CollectionsOut(collections=out.get("collections", []), search=await _service(db, BROWSE["search"]) is not None)


@router.get("/collections/{name}")
async def list_documents(name: str, doc_id: str | None = None, q: str | None = None,
                         offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=500),
                         db: AsyncSession = Depends(get_db), _: User = Depends(require(Role.editor))):
    """A collection's documents (by name), or one document with its passages."""
    inputs = {"collection": name, "offset": offset, "limit": limit,
              **({"doc_id": doc_id} if doc_id else {}), **({"name": q} if q else {})}
    return await _call(db, "documents", inputs)


class SearchIn(BaseModel):
    query: str = Field(min_length=1)
    top_k: int = Field(5, ge=1, le=50)


@router.post("/collections/{name}/search")
async def search(name: str, body: SearchIn, db: AsyncSession = Depends(get_db),
                 _: User = Depends(require(Role.editor))):
    """Try retrieval: the passages closest to a query, embedded with the collection's own model."""
    cols = (await _call(db, "collections", {})).get("collections", [])
    col = next((c for c in cols if c["name"] == name), None)
    if col is None:
        raise HTTPException(404, f"no collection {name!r}")
    return await _call(db, "search", {"query": body.query, "top_k": body.top_k},
                       {"collection": name, "embedding_model": col["embedding_model"]})
