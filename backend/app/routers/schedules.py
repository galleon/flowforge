"""Schedules: run an instance on a cron schedule. Temporal schedules do the timing."""
import uuid
from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.client import (Schedule as TSchedule, ScheduleActionStartWorkflow, ScheduleOverlapPolicy, SchedulePolicy,
                               ScheduleSpec, ScheduleState, ScheduleUpdate as TScheduleUpdate)
from temporalio.service import RPCError, RPCStatusCode

from ..config import get_settings
from ..db import get_db
from ..deps import can_edit, current_user, require
from ..engine.client import EngineUnavailable, get_client
from .. import access
from ..models import Instance, Role, Run, Schedule, User
from ..schemas import RunSummary, ScheduleIn, ScheduleOut, ScheduleUpdate
from .runs import summary

router = APIRouter(tags=["schedules"])

OVERLAP = {"skip": ScheduleOverlapPolicy.SKIP, "buffer_one": ScheduleOverlapPolicy.BUFFER_ONE,
           "allow_all": ScheduleOverlapPolicy.ALLOW_ALL}


def engine_id(s: Schedule) -> str:
    return f"schedule-{s.id}"


def _spec(s: Schedule) -> TSchedule:
    return TSchedule(
        action=ScheduleActionStartWorkflow("flowforge.run", {"schedule_id": str(s.id)}, id=f"sched-{s.id}",
                                           task_queue=get_settings().temporal_task_queue),
        spec=ScheduleSpec(cron_expressions=[s.cron], time_zone_name=s.timezone),
        policy=SchedulePolicy(overlap=OVERLAP[s.overlap], catchup_window=timedelta(minutes=10)),
        state=ScheduleState(paused=s.paused, note=s.note or None),
    )


async def _client():
    try:
        return await get_client()
    except EngineUnavailable as e:
        raise HTTPException(503, detail={"code": "engine_unavailable", "message": str(e)})


def _rpc_error(e: RPCError) -> HTTPException:
    if e.status == RPCStatusCode.INVALID_ARGUMENT:
        return HTTPException(422, detail={"code": "invalid_schedule", "message": e.message})
    return HTTPException(503, detail={"code": "engine_error", "message": e.message})


def _check_timezone(tz: str) -> None:
    try:
        ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise HTTPException(422, detail={"code": "invalid_schedule", "message": f"unknown time zone '{tz}'"})


async def _out(db: AsyncSession, s: Schedule, user: User, with_engine: bool = True) -> ScheduleOut:
    next_runs, engine_error = [], None
    if with_engine:
        try:
            desc = await (await get_client()).get_schedule_handle(engine_id(s)).describe()
            next_runs = [] if s.paused else list(desc.info.next_action_times[:5])
        except (EngineUnavailable, RPCError) as e:
            engine_error = str(e)
    last = (await db.execute(select(Run).where(Run.schedule_id == s.id, await access.run_clause(db, user))
                             .order_by(Run.created_at.desc()).limit(1))).scalar_one_or_none()
    inst = s.instance
    return ScheduleOut(
        id=s.id, instance_id=inst.id, instance_name=inst.name, workflow_id=inst.workflow_id,
        workflow_title=inst.workflow.title, cron=s.cron, timezone=s.timezone, overlap=s.overlap, paused=s.paused,
        note=s.note, owner_email=s.owner.email if s.owner else None,
        can_edit=user.role != Role.viewer and can_edit(user, s.owner_id), next_runs=next_runs,
        engine_error=engine_error, last_run=RunSummary(**summary(last)) if last else None,
        created_at=s.created_at, updated_at=s.updated_at)


async def _get(db: AsyncSession, schedule_id: uuid.UUID) -> Schedule:
    s = await db.get(Schedule, schedule_id)
    if not s:
        raise HTTPException(404, "schedule not found")
    return s


def _check_edit(user: User, s: Schedule) -> None:
    if user.role == Role.viewer or not can_edit(user, s.owner_id):
        raise HTTPException(403, "only the schedule owner or an admin can change it")


async def forget(schedules: list[Schedule]) -> None:
    """Delete the engine side of schedules about to be deleted (best effort: a leftover one fires
    into a schedule that no longer exists and does nothing)."""
    try:
        client = await get_client()
    except EngineUnavailable:
        return
    for s in schedules:
        try:
            await client.get_schedule_handle(engine_id(s)).delete()
        except RPCError:
            pass


@router.get("/schedules", response_model=list[ScheduleOut])
async def list_schedules(instance_id: uuid.UUID | None = None, workflow_id: uuid.UUID | None = None,
                         db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    stmt = select(Schedule).join(Instance).order_by(Schedule.created_at)
    if instance_id:
        stmt = stmt.where(Schedule.instance_id == instance_id)
    if workflow_id:
        stmt = stmt.where(Instance.workflow_id == workflow_id)
    return [await _out(db, s, user) for s in (await db.execute(stmt)).unique().scalars().all()]


@router.post("/instances/{instance_id}/schedules", response_model=ScheduleOut, status_code=201)
async def create_schedule(instance_id: uuid.UUID, body: ScheduleIn, db: AsyncSession = Depends(get_db),
                          user: User = Depends(require(Role.editor))):
    inst = await db.get(Instance, instance_id)
    if not inst:
        raise HTTPException(404, "instance not found")
    _check_timezone(body.timezone)
    client = await _client()
    s = Schedule(instance_id=inst.id, cron=body.cron.strip(), timezone=body.timezone, overlap=body.overlap,
                 paused=body.paused, note=body.note, owner_id=user.id)
    db.add(s)
    await db.flush()
    try:
        await client.create_schedule(engine_id(s), _spec(s))
    except RPCError as e:
        await db.rollback()
        raise _rpc_error(e)
    await db.commit()
    await db.refresh(s, ["instance", "owner"])
    return await _out(db, s, user)


@router.get("/schedules/{schedule_id}", response_model=ScheduleOut)
async def read_schedule(schedule_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    return await _out(db, await _get(db, schedule_id), user)


@router.put("/schedules/{schedule_id}", response_model=ScheduleOut)
async def update_schedule(schedule_id: uuid.UUID, body: ScheduleUpdate, db: AsyncSession = Depends(get_db),
                          user: User = Depends(require(Role.editor))):
    s = await _get(db, schedule_id)
    _check_edit(user, s)
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(s, k, v.strip() if k == "cron" else v)
    _check_timezone(s.timezone)
    client = await _client()
    try:
        new = _spec(s)
        await client.get_schedule_handle(engine_id(s)).update(lambda _: TScheduleUpdate(schedule=new))
    except RPCError as e:
        await db.rollback()
        if e.status == RPCStatusCode.NOT_FOUND:  # lost on the engine side (dev server reset…): recreate
            await db.refresh(s)
            for k, v in body.model_dump(exclude_none=True).items():
                setattr(s, k, v.strip() if k == "cron" else v)
            try:
                await client.create_schedule(engine_id(s), _spec(s))
            except RPCError as e2:
                await db.rollback()
                raise _rpc_error(e2)
        else:
            raise _rpc_error(e)
    await db.commit()
    await db.refresh(s)
    return await _out(db, s, user)


@router.delete("/schedules/{schedule_id}", status_code=204)
async def delete_schedule(schedule_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                          user: User = Depends(require(Role.editor))):
    s = await _get(db, schedule_id)
    _check_edit(user, s)
    await forget([s])
    for r in (await db.execute(select(Run).where(Run.schedule_id == s.id))).scalars():
        r.schedule_id = None  # keep the history (SQLite does not apply ON DELETE SET NULL)
    await db.delete(s)
    await db.commit()


@router.post("/schedules/{schedule_id}/trigger", status_code=202)
async def trigger_schedule(schedule_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                           user: User = Depends(require(Role.editor))):
    """Run now, as the schedule would (even when paused)."""
    s = await _get(db, schedule_id)
    client = await _client()
    try:
        await client.get_schedule_handle(engine_id(s)).trigger(overlap=ScheduleOverlapPolicy.ALLOW_ALL)
    except RPCError as e:
        raise _rpc_error(e)
    return {"status": "triggered"}
