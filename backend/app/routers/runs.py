import asyncio
import json
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.service import RPCError

from ..config import get_settings
from .. import db as database
from .. import events
from ..db import get_db
from ..deps import current_user, require
from ..engine.client import EngineUnavailable, get_client, temporal_id
from ..models import TERMINAL_RUN, Instance, NodeRun, Role, Run, RunStatus, User, WorkflowVersion
from ..settings_check import check_settings, merged_graph
from ..schemas import NodeRunOut, RunCreate, RunOut, RunSummary
from ..workflow import Graph
from .workflows import get_workflow, service_infos

router = APIRouter(tags=["runs"])


def summary(r: Run) -> dict:
    return dict(id=r.id, workflow_id=r.workflow_id, workflow_name=r.workflow.name, workflow_title=r.workflow.title,
                version=r.version, instance_id=r.instance_id, instance_name=r.instance.name if r.instance else None,
                status=r.status, created_by_email=r.created_by.email if r.created_by else None,
                created_at=r.created_at, started_at=r.started_at, finished_at=r.finished_at)


async def run_out(db: AsyncSession, r: Run) -> RunOut:
    v = (await db.execute(select(WorkflowVersion).where(
        WorkflowVersion.workflow_id == r.workflow_id, WorkflowVersion.version == r.version))).scalar_one()
    rows = (await db.execute(select(NodeRun).where(NodeRun.run_id == r.id)
                             .order_by(NodeRun.node_id, NodeRun.item))).scalars().all()
    nodes: list[NodeRunOut] = []
    for row in rows:
        out = NodeRunOut.model_validate(row)
        if row.item < 0:
            nodes.append(out)
        elif nodes and nodes[-1].node_id == row.node_id:
            nodes[-1].items.append(out)
    for n in nodes:  # a loop's progress: the share of its items that are done
        if n.items and n.status == "running":
            done = sum(i.status in ("succeeded", "failed", "skipped", "cancelled") for i in n.items)
            running = sum((i.progress or 0) for i in n.items if i.status in ("running", "retrying"))
            n.progress = (done + running) / len(n.items)
            n.message = f"{done}/{len(n.items)} items"
    secrets = {}
    if r.instance:
        node_ids = {n["id"] for n in v.graph.get("nodes", [])}
        secrets = {n: sorted(f) for n, f in (r.instance.secrets_enc or {}).items() if n in node_ids and f}
    return RunOut(**summary(r), params=r.params, config=r.config or {}, secrets=secrets,
                  outputs=r.outputs, error=r.error, graph=Graph.model_validate(v.graph),
                  nodes=nodes)


async def get_run(db: AsyncSession, run_id: uuid.UUID) -> Run:
    r = await db.get(Run, run_id)
    if not r:
        raise HTTPException(404, "run not found")
    return r


async def launch(db: AsyncSession, user: User, w, version: int | None, params: dict,
                 instance: Instance | None = None) -> RunOut:
    """Check the settings, record the run and hand it to the engine."""
    version = version or w.latest_version
    if version is None:
        raise HTTPException(409, "publish a version of this workflow before running it")
    v = (await db.execute(select(WorkflowVersion).where(
        WorkflowVersion.workflow_id == w.id, WorkflowVersion.version == version))).scalar_one_or_none()
    if v is None:
        raise HTTPException(404, f"version {version} not found")
    graph = Graph.model_validate(v.graph)
    config = (instance.config if instance else {}) or {}
    secrets = {n: set(f) for n, f in ((instance.secrets_enc if instance else {}) or {}).items()}
    issues = [i for i in check_settings(graph, await service_infos(db, graph), params, config, secrets,
                                        version=version, params_required=True) if i.level == "error"]
    if issues:
        code = "invalid_params" if all(i.field == "params" for i in issues) else "invalid_settings"
        raise HTTPException(422, detail={"code": code, "errors": [i.message for i in issues],
                                         "issues": [i.to_dict() for i in issues]})
    try:
        client = await get_client()
    except EngineUnavailable as e:
        raise HTTPException(503, detail={"code": "engine_unavailable", "message": str(e)})

    node_ids = {n.id for n in graph.nodes}
    used = {k: c for k, c in config.items() if k in node_ids and c}
    run = Run(workflow_id=w.id, version=version, params=params, config=used, instance_id=instance.id if instance else None,
              status=RunStatus.queued.value, created_by_id=user.id)
    db.add(run)
    await db.flush()
    for n in graph.nodes:
        db.add(NodeRun(run_id=run.id, node_id=n.id, status="pending", attempt=0, warnings=[], logs=[]))
    await db.commit()

    try:
        # Secrets stay out of the engine (its history is readable): the worker fetches them itself.
        await client.start_workflow(
            "flowforge.run",
            {"run_id": str(run.id), "graph": merged_graph(graph, used).model_dump(mode="json"), "params": params},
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
    return await launch(db, user, await get_workflow(db, workflow_id), body.version, body.params)


@router.get("/runs", response_model=list[RunSummary])
async def list_runs(workflow_id: uuid.UUID | None = None, status: str | None = None,
                    instance_id: uuid.UUID | None = None, limit: int = 50,
                    db: AsyncSession = Depends(get_db), _: User = Depends(current_user)):
    stmt = select(Run).order_by(Run.created_at.desc()).limit(min(max(limit, 1), 200))
    if workflow_id:
        stmt = stmt.where(Run.workflow_id == workflow_id)
    if status:
        stmt = stmt.where(Run.status == status)
    if instance_id:
        stmt = stmt.where(Run.instance_id == instance_id)
    return [RunSummary(**summary(r)) for r in (await db.execute(stmt)).scalars().all()]


@router.get("/runs/{run_id}", response_model=RunOut)
async def read_run(run_id: uuid.UUID, db: AsyncSession = Depends(get_db), _: User = Depends(current_user)):
    return await run_out(db, await get_run(db, run_id))


@router.post("/runs/{run_id}/cancel", response_model=RunSummary)
async def cancel_run(run_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require(Role.editor))):
    """Ask the engine to cancel a run: running service jobs are cancelled too."""
    r = await get_run(db, run_id)
    if user.role != Role.admin and r.created_by_id != user.id and r.workflow.owner_id != user.id:
        raise HTTPException(403, "only who started the run, the workflow owner or an admin can cancel it")
    if RunStatus(r.status) in TERMINAL_RUN:
        raise HTTPException(409, f"run already {r.status}")
    try:
        await (await get_client()).get_workflow_handle(temporal_id(str(r.id))).cancel()
    except EngineUnavailable as e:
        raise HTTPException(503, detail={"code": "engine_unavailable", "message": str(e)})
    except RPCError as e:
        raise HTTPException(409, f"cannot cancel: {e}")
    return RunSummary(**summary(r))


RECHECK_S = 5.0  # re-read even without a notification (and keep the connection alive)
COALESCE_S = 0.1  # let a burst of changes settle before reading


def _sse(event: str, data) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


@router.get("/runs/{run_id}/events")
async def run_events(run_id: uuid.UUID, request: Request, db: AsyncSession = Depends(get_db),
                     _: User = Depends(current_user)):
    """Live view of a run (Server-Sent Events).

    `snapshot` (the whole run, as GET /runs/{id}) first, then only changes: `run` (run status,
    outputs, error), `node` (the state of a node, or of one loop item when `item` >= 0, without
    logs or items) and `logs` (new log lines: `{node_id, item, entries, reset}`; `reset` means
    "replace", e.g. after the server dropped old lines).
    `end` once the run is over, then the stream closes. Reconnecting starts with a new snapshot.
    """
    await get_run(db, run_id)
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
