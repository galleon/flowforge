import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.service import RPCError

from ..config import get_settings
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
    nodes = (await db.execute(select(NodeRun).where(NodeRun.run_id == r.id).order_by(NodeRun.node_id))).scalars().all()
    secrets = {}
    if r.instance:
        node_ids = {n["id"] for n in v.graph.get("nodes", [])}
        secrets = {n: sorted(f) for n, f in (r.instance.secrets_enc or {}).items() if n in node_ids and f}
    return RunOut(**summary(r), params=r.params, config=r.config or {}, secrets=secrets,
                  outputs=r.outputs, error=r.error, graph=Graph.model_validate(v.graph),
                  nodes=[NodeRunOut.model_validate(n) for n in nodes])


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
