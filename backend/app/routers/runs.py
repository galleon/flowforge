import asyncio
import json
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.service import RPCError

from ..config import get_settings
from .. import db as database
from .. import access, events, retention, values
from .. import launch as launching
from ..db import get_db
from ..deps import current_user, require
from ..engine.client import EngineUnavailable, get_client, temporal_id
from ..models import TERMINAL_RUN, Instance, NodeRun, Role, Run, RunStatus, User, WorkflowVersion
from .. import usage as usage_mod
from ..storage import StorageError
from ..schemas import NodeRunOut, RunCreate, RunOut, RunSummary, UsageOut
from ..workflow import Graph
from .workflows import get_workflow, service_infos

router = APIRouter(tags=["runs"])


def summary(r: Run) -> dict:
    return dict(id=r.id, workflow_id=r.workflow_id, workflow_name=r.workflow.name, workflow_title=r.workflow.title,
                version=r.version, instance_id=r.instance_id, instance_name=r.instance.name if r.instance else None,
                schedule_id=r.schedule_id,
                trigger=r.trigger or "manual", usage=r.usage,
                status=r.status, created_by_email=r.created_by.email if r.created_by else None,
                created_at=r.created_at, started_at=r.started_at, finished_at=r.finished_at)


async def run_out(db: AsyncSession, r: Run) -> RunOut:
    v = (await db.execute(select(WorkflowVersion).where(
        WorkflowVersion.workflow_id == r.workflow_id, WorkflowVersion.version == r.version))).scalar_one_or_none()
    graph = v.graph if v else {"nodes": [], "edges": []}  # a scheduled run refused before any version existed
    rows = (await db.execute(select(NodeRun).where(NodeRun.run_id == r.id)
                             .order_by(NodeRun.node_id, NodeRun.item))).scalars().all()
    nodes: list[NodeRunOut] = []
    entries: dict[str, list] = {}  # node -> its model calls, loop items included
    for row in rows:
        out = NodeRunOut.model_validate(row)
        entries.setdefault(row.node_id, []).extend(row.usage or [])
        if row.item < 0:
            nodes.append(out)
        elif nodes and nodes[-1].node_id == row.node_id:
            nodes[-1].items.append(out)
    for n in nodes:
        if n.items:
            total = usage_mod.summarize(entries.get(n.node_id) or [])
            n.usage = UsageOut.model_validate(total) if total else None
    for n in nodes:  # a loop's progress: the share of its items that are done
        if n.items and n.status == "running":
            done = sum(i.status in ("succeeded", "failed", "skipped", "cancelled") for i in n.items)
            running = sum((i.progress or 0) for i in n.items if i.status in ("running", "retrying"))
            n.progress = (done + running) / len(n.items)
            n.message = f"{done}/{len(n.items)} items"
    secrets = {}
    if r.instance:
        node_ids = {n["id"] for n in graph.get("nodes", [])}
        secrets = {n: sorted(f) for n, f in (r.instance.secrets_enc or {}).items() if n in node_ids and f}
    base = summary(r)
    base["usage"] = usage_mod.summarize(e for es in entries.values() for e in es)  # live, not only once finished
    return RunOut(**base, params=r.params, config=r.config or {}, secrets=secrets,
                  outputs=r.outputs, error=r.error, graph=Graph.model_validate(graph),
                  nodes=nodes)


async def get_run(db: AsyncSession, run_id: uuid.UUID) -> Run:
    r = await db.get(Run, run_id)
    if not r:
        raise HTTPException(404, "run not found")
    return r


async def launch(db: AsyncSession, user: User, w, version: int | None, params: dict,
                 instance: Instance | None = None, trigger: str = "manual") -> RunOut:
    """Check the settings, record the run and hand it to the engine."""
    try:
        prepared = await launching.prepare(db, w, version, params, instance)
    except launching.RunRefused as e:
        raise HTTPException(e.status, detail=e.detail)
    try:
        client = await get_client()
    except EngineUnavailable as e:
        raise HTTPException(503, detail={"code": "engine_unavailable", "message": str(e)})
    run = await launching.record(db, w, prepared, params, instance=instance, created_by_id=user.id, trigger=trigger)
    try:
        # The run keeps its parameters whole; the engine gets them within its limits (see values.py).
        engine_params = await values.spill(params, str(run.id))
    except values.LargeValueError as e:
        run.status, run.error, run.finished_at = RunStatus.failed.value, {"message": str(e)}, datetime.now(timezone.utc)
        await db.commit()
        raise HTTPException(502, detail={"code": "storage_error", "message": str(e)})
    try:
        # Secrets stay out of the engine (its history is readable): the worker fetches them itself.
        await client.start_workflow(
            "flowforge.run",
            {"run_id": str(run.id), "graph": prepared.graph, "params": engine_params},
            id=temporal_id(str(run.id)),
            task_queue=get_settings().temporal_task_queue,
        )
    except RPCError as e:
        run.status, run.error, run.finished_at = RunStatus.failed.value, {"message": f"could not start: {e}"}, datetime.now(timezone.utc)
        await db.commit()
        raise HTTPException(503, detail={"code": "engine_unavailable", "message": str(e)})
    await db.refresh(run, ["workflow", "created_by", "instance"])
    return await run_out(db, run)


@router.post("/workflows/{workflow_id}/runs", response_model=RunOut, status_code=201)
async def start_run(workflow_id: uuid.UUID, body: RunCreate, db: AsyncSession = Depends(get_db),
                    user: User = Depends(require(Role.editor))):
    """Run a published version of a workflow with the given parameters (no instance settings)."""
    await access.check_files(db, user, body.params)
    return await launch(db, user, await get_workflow(db, workflow_id), body.version, body.params)


@router.get("/runs", response_model=list[RunSummary])
async def list_runs(workflow_id: uuid.UUID | None = None, status: str | None = None,
                    instance_id: uuid.UUID | None = None, limit: int = 50, mine: bool = False,
                    db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    """The runs this user sees (see access.py), newest first. mine: only the ones they started."""
    stmt = select(Run).where(await access.run_clause(db, user)).order_by(Run.created_at.desc()).limit(min(max(limit, 1), 200))
    if mine:
        stmt = stmt.where(Run.created_by_id == user.id)
    if workflow_id:
        stmt = stmt.where(Run.workflow_id == workflow_id)
    if status:
        stmt = stmt.where(Run.status == status)
    if instance_id:
        stmt = stmt.where(Run.instance_id == instance_id)
    return [RunSummary(**summary(r)) for r in (await db.execute(stmt)).scalars().all()]


@router.get("/runs/{run_id}", response_model=RunOut)
async def read_run(run_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    return await run_out(db, await access.visible_run(db, user, run_id))


@router.post("/runs/{run_id}/cancel", response_model=RunSummary)
async def cancel_run(run_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require(Role.editor))):
    """Ask the engine to cancel a run: running service jobs are cancelled too."""
    r = await access.visible_run(db, user, run_id)
    if user.role != Role.admin and r.created_by_id != user.id and r.workflow.owner_id != user.id:
        raise HTTPException(403, "only who started the run, the workflow owner or an admin can cancel it")
    if RunStatus(r.status) in TERMINAL_RUN:
        raise HTTPException(409, f"run already {r.status}")
    try:
        await (await get_client()).get_workflow_handle(r.engine_id or temporal_id(str(r.id))).cancel()
    except EngineUnavailable as e:
        raise HTTPException(503, detail={"code": "engine_unavailable", "message": str(e)})
    except RPCError as e:
        raise HTTPException(409, f"cannot cancel: {e}")
    return RunSummary(**summary(r))


class RunDeleted(BaseModel):
    uploads: list[str] = Field(description="The uploads it was given that nothing else used: deleted too")
    bytes: int = Field(description="File store space freed")


@router.delete("/runs/{run_id}", response_model=RunDeleted)
async def delete_run(run_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require(Role.editor))):
    """Delete a finished run with its files and large values, and the uploads it was given that
    nothing else uses (see app/retention.py)."""
    r = await access.visible_run(db, user, run_id)
    if user.role != Role.admin and r.created_by_id != user.id and r.workflow.owner_id != user.id:
        raise HTTPException(403, "only who started the run, the workflow owner or an admin can delete it")
    if RunStatus(r.status) not in TERMINAL_RUN:
        raise HTTPException(409, f"the run is {r.status}: cancel it first")
    try:
        out = await retention.delete_run(db, r)
    except StorageError as e:
        raise HTTPException(502, detail={"code": "storage_error", "message": f"run deleted, not all its files: {e}"})
    return RunDeleted(uploads=out.uploads, bytes=out.bytes)


RECHECK_S = 5.0  # re-read even without a notification (and keep the connection alive)
COALESCE_S = 0.1  # let a burst of changes settle before reading


def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


@router.get("/runs/{run_id}/events")
async def run_events(run_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db),
                     user: User = Depends(current_user)):
    """Live view of a run (Server-Sent Events).

    `snapshot` (the whole run, as GET /runs/{id}) first, then only changes: `run` (run status,
    outputs, error), `node` (the state of a node, or of one loop item when `item` >= 0, without
    logs or items) and `logs` (new log lines: `{node_id, item, entries, reset}`; `reset` means
    "replace", e.g. after the server dropped old lines).
    `end` once the run is over, then the stream closes. Reconnecting starts with a new snapshot.
    """
    await access.visible_run(db, user, run_id)
    await db.close()  # the stream reads with short sessions of its own

    async def stream():
        sent_run: dict | None = None
        sent_nodes: dict[tuple, dict] = {}
        sent_logs: dict[tuple, int] = {}

        def units(out: RunOut):
            for n in out.nodes:
                yield n
                yield from n.items

        def key(n: NodeRunOut) -> tuple:
            return (n.node_id, n.item)

        def state_of(n: NodeRunOut) -> dict:
            return n.model_dump(mode="json", exclude={"logs", "items"})
        async with events.subscribe(str(run_id)) as wake:
            while True:
                wake.clear()  # before reading, so a change made while we read is not missed
                async with database.SessionLocal() as s:
                    r = await s.get(Run, run_id)
                    if r is None:
                        yield _sse("end", {"status": "deleted"})
                        return
                    out = await run_out(s, r)
                run_state = out.model_dump(mode="json", exclude={"nodes", "graph"})
                if sent_run is None:
                    yield _sse("snapshot", out.model_dump(mode="json"))
                    sent_run = run_state
                    for n in units(out):
                        sent_nodes[key(n)] = state_of(n)
                        sent_logs[key(n)] = n.log_count
                else:
                    if run_state != sent_run:
                        yield _sse("run", run_state)
                        sent_run = run_state
                    for n in units(out):
                        k, state = key(n), state_of(n)
                        before = sent_logs.get(k, 0)
                        where = {"node_id": n.node_id, "item": n.item}
                        if n.log_count > before:
                            new = n.log_count - before
                            gap = new > len(n.logs)
                            yield _sse("logs", {**where, "reset": gap, "entries": n.logs if gap else n.logs[-new:]})
                        elif n.log_count < before:
                            yield _sse("logs", {**where, "reset": True, "entries": n.logs})
                        sent_logs[k] = n.log_count
                        if state != sent_nodes.get(k):
                            yield _sse("node", state)
                            sent_nodes[k] = state
                if RunStatus(out.status) in TERMINAL_RUN:
                    yield _sse("end", {"status": out.status})
                    return
                try:
                    await asyncio.wait_for(wake.wait(), RECHECK_S)
                    await asyncio.sleep(COALESCE_S)
                except TimeoutError:
                    yield ": keep-alive\n\n"
                if await request.is_disconnected():
                    return

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
