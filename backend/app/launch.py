"""Turning "run this workflow with these settings" into a recorded run, for the API and for schedules."""
from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Instance, NodeRun, Run, RunStatus, Service, Workflow, WorkflowVersion
from .settings_check import check_settings, merged_graph
from .workflow import Graph


class RunRefused(Exception):
    """The run cannot start; `status` and `detail` are what the API answers."""

    def __init__(self, status: int, detail):
        super().__init__(detail if isinstance(detail, str) else detail.get("errors", [detail])[0])
        self.status, self.detail = status, detail


@dataclass
class Prepared:
    version: int
    graph: dict  # with config overrides applied, ready for the engine (no secrets)
    config: dict  # the overrides used, per node
    node_ids: list[str]


async def prepare(db: AsyncSession, w: Workflow, version: int | None, params: dict,
                  instance: Instance | None = None) -> Prepared:
    """Check that a run can start; raises RunRefused otherwise."""
    from .routers.workflows import service_infos  # (routers import this module)

    version = version or w.latest_version
    if version is None:
        raise RunRefused(409, "publish a version of this workflow before running it")
    v = (await db.execute(select(WorkflowVersion).where(
        WorkflowVersion.workflow_id == w.id, WorkflowVersion.version == version))).scalar_one_or_none()
    if v is None:
        raise RunRefused(404, f"version {version} not found")
    graph = Graph.model_validate(v.graph)
    config = (instance.config if instance else {}) or {}
    secrets = {n: set(f) for n, f in ((instance.secrets_enc if instance else {}) or {}).items()}
    issues = [i for i in check_settings(graph, await service_infos(db, graph), params, config, secrets,
                                        version=version, params_required=True) if i.level == "error"]
    if issues:
        code = "invalid_params" if all(i.field == "params" for i in issues) else "invalid_settings"
        raise RunRefused(422, {"code": code, "errors": [i.message for i in issues], "issues": [i.to_dict() for i in issues]})
    node_ids = [n.id for n in graph.nodes]
    used = {k: c for k, c in config.items() if k in node_ids and c}
    engine_graph = merged_graph(graph, used).model_dump(mode="json")
    # Built-in nodes (approval) are run by the engine itself: tell it which ones.
    ids = {n.service_id for n in graph.nodes}
    builtin = dict((await db.execute(select(Service.id, Service.name).where(
        Service.id.in_(ids), Service.adapter == "builtin"))).all()) if ids else {}
    for n in engine_graph["nodes"]:
        if (name := builtin.get(uuid.UUID(str(n["service_id"])))):
            n["builtin"] = name
    return Prepared(version, engine_graph, used, node_ids)


async def record(db: AsyncSession, w: Workflow, p: Prepared, params: dict, *, instance: Instance | None = None,
                 created_by_id=None, schedule_id=None, engine_id: str | None = None, trigger: str | None = None) -> Run:
    """Store a queued run and its pending nodes (committed)."""
    run = Run(workflow_id=w.id, version=p.version, params=params, config=p.config,
              instance_id=instance.id if instance else None, schedule_id=schedule_id, engine_id=engine_id,
              trigger=trigger or ("schedule" if schedule_id else "manual"),
              status=RunStatus.queued.value, created_by_id=created_by_id)
    db.add(run)
    await db.flush()
    for nid in p.node_ids:
        db.add(NodeRun(run_id=run.id, node_id=nid, status="pending", attempt=0, warnings=[], logs=[]))
    await db.commit()
    return run
