"""Who sees which runs and files.

A user sees a run when they started it (or own the schedule that did), own its instance (webhook
runs, visitors' chat runs), may decide one of its pending approval requests, or decided one.
Admins see every run.
A run's files and large values (`runs/<run>/…`) follow the run. An upload (`uploads/…`) is seen by
whoever uploaded it, and by whoever sees a run that was given it. A service test's files
(`runs/test-<user>-…`) by the user who ran the test. Anything else: admins only.
"""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import HTTPException
from sqlalchemy import String, cast, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .approvals import may_decide
from .contract import is_artifact_ref
from .models import Approval, Instance, Role, Run, Upload, User

NOT_FOUND = "run not found"


def sees_all(user: User) -> bool:
    return user.role == Role.admin


def _concerns(user: User, a: Approval) -> bool:
    """A request this user must decide now, or decided: they need to see its run."""
    return a.decided_by_id == user.id or (a.status == "pending" and may_decide(user, a))


async def _decidable_runs(db: AsyncSession, user: User) -> list[uuid.UUID]:
    """Runs with a pending request this user may decide, or one they decided."""
    if user.role != Role.editor:
        return []
    rows = (await db.execute(select(Approval.run_id, Approval.approvers, Approval.status, Approval.decided_by_id)
                             .where(or_(Approval.status == "pending", Approval.decided_by_id == user.id)))).all()
    email = user.email.lower()
    return list({r for r, approvers, status, decider in rows
                 if decider == user.id or (status == "pending" and (not approvers or email in approvers))})


def own_runs(user: User):
    """A WHERE clause on Run: the runs that are this user's own (started, or of their instances)."""
    return or_(Run.created_by_id == user.id, Run.instance_id.in_(select(Instance.id).where(Instance.owner_id == user.id)))


async def run_clause(db: AsyncSession, user: User):
    """A WHERE clause on Run: the runs this user sees (everything for admins)."""
    if sees_all(user):
        return Run.id.is_not(None)
    decidable = await _decidable_runs(db, user)
    return or_(own_runs(user), Run.id.in_(decidable) if decidable else false())


async def can_see_run(db: AsyncSession, user: User, run: Run) -> bool:
    if sees_all(user) or run.created_by_id == user.id:
        return True
    if run.instance_id and await db.scalar(select(Instance.owner_id).where(Instance.id == run.instance_id)) == user.id:
        return True
    approvals = (await db.scalars(select(Approval).where(Approval.run_id == run.id))).unique().all()
    return any(_concerns(user, a) for a in approvals)


async def visible_run(db: AsyncSession, user: User, run_id: uuid.UUID) -> Run:
    """The run, or 404 when it does not exist or this user may not see it (the same answer)."""
    run = await db.get(Run, run_id)
    if run is None or not await can_see_run(db, user, run):
        raise HTTPException(404, NOT_FOUND)
    return run


# ------------------------------------------------------------------------------- files
def test_run_id(user: User) -> str:
    """The run id of a service test: its files are the tester's."""
    return f"test-{user.id.hex}-{uuid.uuid4().hex[:8]}"


def test_owner(run_dir: str) -> str | None:
    """The user id (hex) a service test's folder belongs to, if it is one."""
    parts = run_dir.split("-")
    return parts[1] if len(parts) == 3 and parts[0] == "test" and len(parts[1]) == 32 else None


async def can_open(db: AsyncSession, user: User, key: str) -> bool:
    """May this user open the file stored at `key`?"""
    if sees_all(user):
        return True
    parts = key.split("/")
    if parts[0] == "uploads":
        if await db.scalar(select(Upload.owner_id).where(Upload.key == key)) == user.id:
            return True
        # given to a run this user sees (parameters keep the reference whole)
        stmt = select(Run.id).where(await run_clause(db, user), cast(Run.params, String).contains(key)).limit(1)
        return await db.scalar(stmt) is not None
    if parts[0] == "runs" and len(parts) > 2:
        if (owner := test_owner(parts[1])) is not None:
            return owner == user.id.hex
        try:
            run = await db.get(Run, uuid.UUID(parts[1]))
        except ValueError:
            return False
        return run is not None and await can_see_run(db, user, run)
    return False


def artifact_keys(value: Any, bucket_prefix: str) -> list[str]:
    """The keys of every file reference in a value (of this platform's bucket)."""
    if is_artifact_ref(value):
        uri = value["$artifact"]
        return [uri[len(bucket_prefix):]] if isinstance(uri, str) and uri.startswith(bucket_prefix) else []
    if isinstance(value, dict):
        return [k for v in value.values() for k in artifact_keys(v, bucket_prefix)]
    if isinstance(value, list):
        return [k for v in value for k in artifact_keys(v, bucket_prefix)]
    return []


async def check_files(db: AsyncSession, user: User, value: Any) -> None:
    """Refuse inputs that name a file this user may not open (someone else's upload or run file)."""
    from .storage import get_storage

    st = get_storage()
    if st is None or sees_all(user):
        return
    for key in artifact_keys(value, f"s3://{st.bucket}/"):
        if not await can_open(db, user, key):
            raise HTTPException(422, detail={"code": "invalid_artifact",
                                             "message": f"no such file, or not yours: {key.rsplit('/', 1)[-1]}"})


async def record_upload(db: AsyncSession, owner_id: uuid.UUID | None, key: str, filename: str | None,
                        size: int | None, content_type: str | None) -> None:
    db.add(Upload(key=key, owner_id=owner_id, filename=filename, size=size, content_type=content_type))
    await db.commit()
