"""How long runs and files are kept, and deleting them.

A file is kept while something points to it:
- a run keeps the uploads its parameters name, and its own files and large values (`runs/<run>/…`),
  until the run is deleted: by hand, or `run_retention_days` after it ended;
- an instance's settings and a pending approval keep the uploads they name;
- an upload nothing uses goes `upload_retention_days` after it was uploaded;
- a service test's files (`runs/test-…`) go `test_file_retention_days` after the test;
- the files of a run that no longer exists (the runs of a deleted workflow) go at the next clean-up.
Deleting a run also deletes the uploads it was given that nothing else uses.

With `keep_collection_files`, a run that added documents to a vector collection (a node with
rag-ingest's outputs: `collection`, `total_documents`) is kept, past its time, while that
collection exists, so the collection can be built again from the same files (another embedding
model, say). When the collections cannot be listed, such runs are kept.

The worker cleans up on `cleanup_cron` (a Temporal schedule); `python -m app.cli clean-up
--dry-run` shows what it would remove.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from sqlalchemy import String, cast, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from . import access
from .config import get_settings
from .models import TERMINAL_RUN, Approval, ChatMessage, Instance, NodeCache, NodeRun, Run, Upload
from .storage import Storage, get_storage

log = logging.getLogger("flowforge.retention")

DONE = [s.value for s in TERMINAL_RUN]
# The folder of a run that no longer exists is deleted only once untouched this long (a run's row
# is written before its files, so this is only a safety margin).
ORPHAN_GRACE = timedelta(hours=1)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def aware(d: datetime | None) -> datetime | None:
    """Datetimes read back from SQLite have no time zone: they are UTC."""
    return d if d is None or d.tzinfo else d.replace(tzinfo=timezone.utc)


def _days(n: float) -> timedelta | None:
    return timedelta(days=n) if n and n > 0 else None


@dataclass
class Policy:
    runs: timedelta | None  # None: forever
    uploads: timedelta | None
    tests: timedelta | None
    keep_collections: bool

    @classmethod
    def current(cls) -> "Policy":
        s = get_settings()
        return cls(_days(s.run_retention_days), _days(s.upload_retention_days), _days(s.test_file_retention_days),
                   s.keep_collection_files)

    def run_removal(self, run: Run) -> datetime | None:
        """When this run goes (None: not while it runs, or never)."""
        if self.runs is None or run.status not in DONE:
            return None
        return aware(run.finished_at or run.created_at) + self.runs


def _prefix(st: Storage | None) -> str:
    return f"s3://{st.bucket}/" if st else "s3://"


def upload_keys(value: Any, st: Storage | None) -> set[str]:
    return {k for k in access.artifact_keys(value, _prefix(st)) if k.startswith("uploads/")}


async def used_uploads(db: AsyncSession, st: Storage | None, skip_runs: Iterable[uuid.UUID] = ()) -> dict[str, str]:
    """The uploads something still uses -> what uses it ("a run", "an instance", "a pending approval")."""
    skip = set(skip_runs)
    used: dict[str, str] = {}
    for rid, params in (await db.execute(select(Run.id, Run.params)
                                         .where(cast(Run.params, String).contains("uploads/")))).all():
        if rid not in skip:
            used.update(dict.fromkeys(upload_keys(params, st) - used.keys(), "a run"))
    for params, config in (await db.execute(select(Instance.params, Instance.config))).all():
        used.update(dict.fromkeys(upload_keys([params, config], st) - used.keys(), "an instance"))
    for data in await db.scalars(select(Approval.data).where(Approval.status == "pending")):
        used.update(dict.fromkeys(upload_keys(data, st) - used.keys(), "a pending approval"))
    return used


# --------------------------------------------------------------------------- collections
def _collections(outputs: Any) -> set[str]:
    """The collections a node's outputs say it added documents to (rag-ingest's outputs; a loop: a list)."""
    if isinstance(outputs, list):
        return {c for o in outputs for c in _collections(o)}
    if isinstance(outputs, dict) and isinstance(outputs.get("collection"), str) and "total_documents" in outputs:
        return {outputs["collection"]}
    return set()


async def indexing_runs(db: AsyncSession) -> dict[uuid.UUID, set[str]]:
    """Runs that added documents to a collection -> those collections."""
    out: dict[uuid.UUID, set[str]] = {}
    stmt = select(NodeRun.run_id, NodeRun.outputs).where(NodeRun.item == -1,
                                                          cast(NodeRun.outputs, String).contains("total_documents"))
    for rid, outputs in (await db.execute(stmt)).all():
        if cols := _collections(outputs):
            out.setdefault(rid, set()).update(cols)
    return out


async def existing_collections(db: AsyncSession) -> set[str] | None:
    """The collections there are now (None: they cannot be listed; the rag-collections service)."""
    from .routers.storage import _call

    try:
        out = await _call(db, "collections", {})
    except Exception as e:  # noqa: BLE001  (not registered, unreachable)
        log.info("collections not listed (%s): runs that built one are kept", getattr(e, "detail", e))
        return None
    return {c["name"] for c in out.get("collections", []) if isinstance(c, dict) and "name" in c}


async def collection_kept(db: AsyncSession, run_ids: Iterable[uuid.UUID]) -> dict[uuid.UUID, set[str]]:
    """Of these runs, the ones kept for a collection that still exists -> those collections."""
    if not get_settings().keep_collection_files:
        return {}
    wanted = set(run_ids)
    idx = {r: c for r, c in (await indexing_runs(db)).items() if r in wanted}
    if not idx:
        return {}
    existing = await existing_collections(db)
    return {r: (c if existing is None else c & existing) for r, c in idx.items() if existing is None or c & existing}


# ------------------------------------------------------------------------------ deleting
async def _forget_run(db: AsyncSession, run_id: uuid.UUID) -> None:
    """The run's records (SQLite does not apply ON DELETE), and cached outputs that name its files."""
    await db.execute(delete(NodeCache).where(cast(NodeCache.outputs, String).contains(f"runs/{run_id}/")))
    await db.execute(update(ChatMessage).where(ChatMessage.run_id == run_id).values(run_id=None))
    await db.execute(delete(Approval).where(Approval.run_id == run_id))
    await db.execute(delete(NodeRun).where(NodeRun.run_id == run_id))
    await db.execute(delete(Run).where(Run.id == run_id))


async def delete_prefixes(st: Storage, prefixes: list[str]) -> int:
    freed = 0
    for p in prefixes:
        objs, _ = await st.list(p)
        await st.delete([o["key"] for o in objs])
        freed += sum(o["size"] for o in objs)
    return freed


async def delete_uploads(db: AsyncSession, st: Storage | None, keys: list[str]) -> int:
    """Delete uploads (the files and their records); returns the bytes freed."""
    freed = 0
    if st and keys:
        for k in keys:
            if info := await st.head(k):
                freed += info.size
        await st.delete(keys)
    if keys:
        await db.execute(delete(Upload).where(Upload.key.in_(keys)))
        await db.commit()
    return freed


@dataclass
class Deleted:
    runs: int = 0
    uploads: list[str] = field(default_factory=list)
    bytes: int = 0


async def delete_run(db: AsyncSession, run: Run) -> Deleted:
    """Delete a finished run: its records, its files and large values, and the uploads it was given
    that nothing else uses."""
    st = get_storage()
    given = upload_keys(run.params, st)
    await _forget_run(db, run.id)
    await db.commit()
    out = Deleted(runs=1)
    if st:
        out.bytes = await delete_prefixes(st, [f"runs/{run.id}/"])
    if given:
        used = await used_uploads(db, st)
        out.uploads = sorted(given - used.keys())
        out.bytes += await delete_uploads(db, st, out.uploads)
    return out


# ------------------------------------------------------------------------------ clean-up
@dataclass
class Report:
    dry_run: bool
    runs: list[str] = field(default_factory=list)  # run ids
    uploads: list[str] = field(default_factory=list)  # keys
    folders: list[str] = field(default_factory=list)  # runs/<dir>/ of service tests and of runs gone
    bytes: int = 0
    kept_for_collections: int = 0
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        verb = "would remove" if self.dry_run else "removed"
        kept = f"; kept {self.kept_for_collections} run(s) for their collection" if self.kept_for_collections else ""
        errors = f"; {len(self.errors)} error(s)" if self.errors else ""
        return (f"clean-up {verb} {len(self.runs)} run(s), {len(self.uploads)} upload(s), {len(self.folders)} "
                f"other folder(s): {self.bytes / 1e6:.1f} MB{kept}{errors}")

    def to_dict(self) -> dict:
        return {"dry_run": self.dry_run, "runs": self.runs, "uploads": self.uploads, "folders": self.folders,
                "bytes": self.bytes, "kept_for_collections": self.kept_for_collections, "errors": self.errors,
                "summary": self.summary()}


async def clean(db: AsyncSession, dry_run: bool = False, now: datetime | None = None) -> Report:
    """Remove what the retention settings say is due (or, with dry_run, only say what it is)."""
    now, pol, st = now or utcnow(), Policy.current(), get_storage()
    rep = Report(dry_run=dry_run)

    # runs past their time
    expired: dict[uuid.UUID, dict] = {}
    if pol.runs:
        rows = (await db.execute(select(Run.id, Run.finished_at, Run.created_at, Run.params)
                                 .where(Run.status.in_(DONE)))).all()
        expired = {rid: params for rid, done, created, params in rows if aware(done or created) + pol.runs < now}
        if expired and pol.keep_collections:
            kept = await collection_kept(db, expired)
            rep.kept_for_collections = len(kept)
            expired = {r: p for r, p in expired.items() if r not in kept}
    rep.runs = sorted(str(r) for r in expired)

    # uploads: those of the expired runs nothing else uses, and old ones nothing uses
    used = await used_uploads(db, st, expired)
    freed = {k for params in expired.values() for k in upload_keys(params, st)} - used.keys()
    objects: dict[str, list[dict]] = {}  # runs/<dir> -> its objects
    if st:
        uploads, _ = await st.list("uploads/")
        for o in uploads:
            old = pol.uploads is not None and o["modified"] + pol.uploads < now
            if o["key"] not in used and (o["key"] in freed or old):
                rep.uploads.append(o["key"])
                rep.bytes += o["size"]
        for o in (await st.list("runs/"))[0]:
            parts = o["key"].split("/")
            if len(parts) > 2:
                objects.setdefault(parts[1], []).append(o)
        runs_there = {str(r) for r in await db.scalars(select(Run.id))}
        for d, objs in objects.items():
            newest = max(o["modified"] for o in objs)
            if d in rep.runs:
                rep.bytes += sum(o["size"] for o in objs)
                continue
            if d.startswith("test-"):
                due = pol.tests is not None and newest + pol.tests < now
            else:
                due = _is_uuid(d) and d not in runs_there and newest + ORPHAN_GRACE < now
            if due:
                rep.folders.append(f"runs/{d}/")
                rep.bytes += sum(o["size"] for o in objs)
    rep.uploads.sort()
    if dry_run:
        return rep

    for rid in expired:
        try:
            await _forget_run(db, rid)
            await db.commit()
        except Exception as e:  # noqa: BLE001
            await db.rollback()
            rep.errors.append(f"run {rid}: {e}")
    if st:
        gone = [f"runs/{r}/" for r in rep.runs] + rep.folders
        for p in gone:
            try:
                await st.delete([o["key"] for o in objects.get(p.split("/")[1], [])])
            except Exception as e:  # noqa: BLE001
                rep.errors.append(f"{p}: {e}")
        try:
            await st.delete(rep.uploads)
        except Exception as e:  # noqa: BLE001
            rep.errors.append(f"uploads: {e}")
    if rep.uploads:
        await db.execute(delete(Upload).where(Upload.key.in_(rep.uploads)))
        await db.commit()
    log.info(rep.summary())
    for line in rep.runs[:50] + rep.uploads[:50] + rep.folders[:50]:
        log.info("  removed %s", line)
    return rep


def _is_uuid(s: str) -> bool:
    try:
        uuid.UUID(s)
        return True
    except ValueError:
        return False
