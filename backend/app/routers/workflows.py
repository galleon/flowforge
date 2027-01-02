import uuid

from fastapi import APIRouter, Depends, HTTPException
from jmespath.exceptions import JMESPathError
from pydantic import ValidationError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import templates
from ..db import get_db
from ..deps import can_edit, current_user, require
from ..models import AIModel, Instance, NodeRun, Role, Run, Schedule, Service, User, Workflow, WorkflowVersion
from ..schemas import (
    DraftOut,
    EvaluateIn,
    EvaluateOut,
    IssueOut,
    PublishIn,
    ValidateOut,
    VersionOut,
    VersionSummary,
    WorkflowCreate,
    WorkflowOut,
    WorkflowSummary,
    WorkflowUpdate,
)
from ..workflow import Graph, ServiceInfo, evaluate, validate_graph

router = APIRouter(prefix="/workflows", tags=["workflows"])


# ---------------------------------------------------------------------------- helpers
async def service_infos(db: AsyncSession, graph: Graph) -> dict[uuid.UUID, ServiceInfo]:
    ids = {n.service_id for n in graph.nodes}
    if not ids:
        return {}
    rows = (await db.execute(select(Service).where(Service.id.in_(ids)))).scalars().all()
    return {
        s.id: ServiceInfo(
            ref=f"{s.name}@{s.version}",
            input_schema=s.manifest.get("input_schema") or {},
            output_schema=s.manifest.get("output_schema") or {},
            config_schema=s.manifest.get("config_schema"),
            mode=s.manifest.get("mode", "sync"),
            stream_schema=s.manifest.get("stream_schema"),
        )
        for s in rows
    }


async def normalized(db: AsyncSession, graph: Graph) -> tuple[Graph, list[IssueOut]]:
    """Fill in service refs and validate."""
    infos = await service_infos(db, graph)
    for n in graph.nodes:
        if n.service_id in infos:
            n.service = infos[n.service_id].ref
    models = {m.name: {"kind": m.kind, "last_health": m.last_health} for m in (await db.execute(select(AIModel))).scalars()}
    issues = [IssueOut(**i.to_dict()) for i in validate_graph(graph, infos, models)]
    return graph, issues


async def get_workflow(db: AsyncSession, workflow_id: uuid.UUID) -> Workflow:
    w = await db.get(Workflow, workflow_id)
    if not w:
        raise HTTPException(404, "workflow not found")
    return w


def check_edit(user: User, w: Workflow) -> None:
    if not can_edit(user, w.owner_id):
        raise HTTPException(403, "only the owner or an admin can modify this workflow")


async def latest_graph(db: AsyncSession, w: Workflow) -> dict | None:
    if w.latest_version is None:
        return None
    v = (await db.execute(select(WorkflowVersion).where(
        WorkflowVersion.workflow_id == w.id, WorkflowVersion.version == w.latest_version))).scalar_one_or_none()
    return v.graph if v else None


def _editor_graph(raw: dict) -> Graph:
    """Never silently replace unknown settings in a graph an author may save."""
    try:
        return Graph.model_validate(raw)
    except ValidationError as exc:
        location = exc.errors(include_input=False)[0]["loc"]
        field = ".".join(map(str, location)) or "graph"
        raise HTTPException(422, f"Stored workflow field '{field}' is incompatible with this Flowforge release. "
                                 "Open it with a compatible release.") from None


async def to_out(db: AsyncSession, w: Workflow) -> WorkflowOut:
    graph, issues = await normalized(db, _editor_graph(w.draft))
    return WorkflowOut(
        id=w.id, name=w.name, title=w.title, description=w.description, draft=graph,
        latest_version=w.latest_version, draft_changed=w.draft != await latest_graph(db, w), issues=issues,
        owner_id=w.owner_id, owner_email=w.owner.email if w.owner else None,
        created_at=w.created_at, updated_at=w.updated_at,
    )


def version_summary(v: WorkflowVersion) -> dict:
    return dict(version=v.version, comment=v.comment, created_by_email=v.created_by.email if v.created_by else None,
                created_at=v.created_at)


# ------------------------------------------------------------------------- stateless tools
@router.post("/validate", response_model=ValidateOut)
async def validate(graph: Graph, db: AsyncSession = Depends(get_db), _: User = Depends(current_user)):
    """Validate a graph without saving it (used by the editor while you type)."""
    return ValidateOut(issues=(await normalized(db, graph))[1])


@router.post("/mapping/evaluate", response_model=EvaluateOut)
async def evaluate_mapping(body: EvaluateIn, _: User = Depends(current_user)):
    """Evaluate a JMESPath expression, or render a template, on a sample context (mapping preview)."""
    if body.template is not None:
        try:
            return EvaluateOut(result=templates.render(body.template, body.context if isinstance(body.context, dict) else {}))
        except templates.TemplateFailed as e:
            raise HTTPException(422, detail={"code": "invalid_template", "message": str(e)})
    try:
        return EvaluateOut(result=evaluate(body.expression, body.context))
    except JMESPathError as e:
        raise HTTPException(422, detail={"code": "invalid_expression", "message": str(e).splitlines()[0]})


# ------------------------------------------------------------------------------- CRUD
@router.get("", response_model=list[WorkflowSummary])
async def list_workflows(q: str | None = None, db: AsyncSession = Depends(get_db), _: User = Depends(current_user)):
    stmt = select(Workflow).order_by(Workflow.name)
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.where(Workflow.name.ilike(like) | Workflow.title.ilike(like) | Workflow.description.ilike(like))
    rows = (await db.execute(stmt)).scalars().all()
    return [
        WorkflowSummary(id=w.id, name=w.name, title=w.title, description=w.description, latest_version=w.latest_version,
                        node_count=len((w.draft or {}).get("nodes") or []),
                        owner_email=w.owner.email if w.owner else None, updated_at=w.updated_at)
        for w in rows
    ]


@router.post("", response_model=WorkflowOut, status_code=201)
async def create_workflow(body: WorkflowCreate, db: AsyncSession = Depends(get_db), user: User = Depends(require(Role.editor))):
    if (await db.execute(select(Workflow).where(Workflow.name == body.name))).scalar_one_or_none():
        raise HTTPException(409, f"workflow '{body.name}' already exists")
    graph, _ = await normalized(db, body.graph or Graph())
    w = Workflow(name=body.name, title=body.title or body.name, description=body.description,
                 draft=graph.model_dump(mode="json"), owner_id=user.id)
    db.add(w)
    await db.commit()
    await db.refresh(w, ["owner"])
    return await to_out(db, w)


@router.get("/{workflow_id}", response_model=WorkflowOut)
async def read_workflow(workflow_id: uuid.UUID, db: AsyncSession = Depends(get_db), _: User = Depends(current_user)):
    return await to_out(db, await get_workflow(db, workflow_id))


@router.patch("/{workflow_id}", response_model=WorkflowOut)
async def update_workflow(workflow_id: uuid.UUID, body: WorkflowUpdate, db: AsyncSession = Depends(get_db),
                          user: User = Depends(require(Role.editor))):
    w = await get_workflow(db, workflow_id)
    check_edit(user, w)
    _editor_graph(w.draft)  # Reject incompatible drafts before committing metadata changes.
    for f in ("title", "description"):
        if getattr(body, f) is not None:
            setattr(w, f, getattr(body, f))
    await db.commit()
    await db.refresh(w, ["owner"])
    return await to_out(db, w)


@router.delete("/{workflow_id}", status_code=204)
async def delete_workflow(workflow_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: User = Depends(require(Role.editor))):
    w = await get_workflow(db, workflow_id)
    check_edit(user, w)
    for r in (await db.execute(select(Run).where(Run.workflow_id == w.id))).scalars():
        if r.status in ("queued", "running"):
            raise HTTPException(409, "this workflow has runs in progress: cancel them first")
    await db.execute(delete(NodeRun).where(NodeRun.run_id.in_(select(Run.id).where(Run.workflow_id == w.id))))
    await db.execute(delete(Run).where(Run.workflow_id == w.id))
    inst_ids = select(Instance.id).where(Instance.workflow_id == w.id)
    scheds = (await db.execute(select(Schedule).where(Schedule.instance_id.in_(inst_ids)))).scalars().all()
    from .schedules import forget
    await forget(list(scheds))
    await db.execute(delete(Schedule).where(Schedule.instance_id.in_(inst_ids)))
    await db.execute(delete(Instance).where(Instance.workflow_id == w.id))
    for v in (await db.execute(select(WorkflowVersion).where(WorkflowVersion.workflow_id == w.id))).scalars():
        await db.delete(v)
    await db.delete(w)
    await db.commit()


# ------------------------------------------------------------------------ draft & versions
@router.put("/{workflow_id}/draft", response_model=DraftOut)
async def save_draft(workflow_id: uuid.UUID, graph: Graph, db: AsyncSession = Depends(get_db),
                     user: User = Depends(require(Role.editor))):
    """Save the editable draft. Always succeeds if the graph is well-formed; issues are returned."""
    w = await get_workflow(db, workflow_id)
    check_edit(user, w)
    graph, issues = await normalized(db, graph)
    w.draft = graph.model_dump(mode="json")
    await db.commit()
    return DraftOut(draft=graph, issues=issues, draft_changed=w.draft != await latest_graph(db, w), updated_at=w.updated_at)


@router.post("/{workflow_id}/versions", response_model=VersionOut, status_code=201)
async def publish(workflow_id: uuid.UUID, body: PublishIn, db: AsyncSession = Depends(get_db),
                  user: User = Depends(require(Role.editor))):
    """Freeze the current draft as a new immutable version. Refused while the draft has errors."""
    w = await get_workflow(db, workflow_id)
    check_edit(user, w)
    graph, issues = await normalized(db, _editor_graph(w.draft))
    errors = [i for i in issues if i.level == "error"]
    if errors:
        raise HTTPException(422, detail={"code": "invalid_workflow", "issues": [i.model_dump() for i in errors]})
    if not graph.nodes:
        raise HTTPException(422, detail={"code": "empty_workflow", "message": "add at least one node"})
    dumped = graph.model_dump(mode="json")
    if dumped == await latest_graph(db, w):
        raise HTTPException(409, f"the draft is identical to version {w.latest_version}")
    v = WorkflowVersion(workflow_id=w.id, version=(w.latest_version or 0) + 1, graph=dumped,
                        comment=body.comment, created_by_id=user.id)
    w.latest_version = v.version
    w.draft = dumped
    db.add(v)
    await db.commit()
    await db.refresh(v, ["created_by"])
    return VersionOut(**version_summary(v), graph=graph)


@router.get("/{workflow_id}/versions", response_model=list[VersionSummary])
async def list_versions(workflow_id: uuid.UUID, db: AsyncSession = Depends(get_db), _: User = Depends(current_user)):
    await get_workflow(db, workflow_id)
    rows = (await db.execute(select(WorkflowVersion).where(WorkflowVersion.workflow_id == workflow_id)
                             .order_by(WorkflowVersion.version.desc()))).scalars().all()
    return [VersionSummary(**version_summary(v)) for v in rows]


async def get_version(db: AsyncSession, workflow_id: uuid.UUID, version: int) -> WorkflowVersion:
    v = (await db.execute(select(WorkflowVersion).where(
        WorkflowVersion.workflow_id == workflow_id, WorkflowVersion.version == version))).scalar_one_or_none()
    if not v:
        raise HTTPException(404, "version not found")
    return v


@router.get("/{workflow_id}/versions/{version}", response_model=VersionOut)
async def read_version(workflow_id: uuid.UUID, version: int, db: AsyncSession = Depends(get_db), _: User = Depends(current_user)):
    v = await get_version(db, workflow_id, version)
    return VersionOut(**version_summary(v), graph=_editor_graph(v.graph))


@router.post("/{workflow_id}/versions/{version}/restore", response_model=DraftOut)
async def restore_version(workflow_id: uuid.UUID, version: int, db: AsyncSession = Depends(get_db),
                          user: User = Depends(require(Role.editor))):
    """Replace the draft with a published version (the version itself is unchanged)."""
    w = await get_workflow(db, workflow_id)
    check_edit(user, w)
    v = await get_version(db, workflow_id, version)
    graph, issues = await normalized(db, _editor_graph(v.graph))
    w.draft = v.graph
    await db.commit()
    return DraftOut(draft=graph, issues=issues, draft_changed=w.draft != await latest_graph(db, w), updated_at=w.updated_at)
