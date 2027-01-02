"""Workflow instances: saved run settings (version, parameters, config overrides, secrets)."""
import asyncio
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import access, speech
from ..config import get_settings
from .. import chat as chat_mod
from ..db import get_db
from ..deps import can_edit, current_user, require
from ..models import Instance, Role, Run, Schedule, User, WorkflowVersion
from ..schemas import ChatSettingsIn, InstanceCreate, InstanceOut, InstanceRunIn, InstanceUpdate, RunOut, WebhookOut
from ..security import encrypt_secret
from ..settings_check import check_settings
from ..workflow import Graph
from . import hooks, mcp, schedules
from .runs import launch
from .workflows import get_workflow, service_infos

router = APIRouter(tags=["instances"])


async def _issues(db: AsyncSession, inst: Instance) -> tuple[int | None, list, dict | None]:
    """The version a run would use now, and what is wrong or missing for it."""
    version = inst.version or inst.workflow.latest_version
    if version is None:
        return None, [], None
    v = (await db.execute(select(WorkflowVersion).where(
        WorkflowVersion.workflow_id == inst.workflow_id, WorkflowVersion.version == version))).scalar_one_or_none()
    if v is None:
        from ..settings_check import SettingIssue
        return version, [SettingIssue("error", f"version {version} does not exist", field="version", hard=True)], None
    graph = Graph.for_execution(v.graph)
    secrets = {n: set(f) for n, f in (inst.secrets_enc or {}).items()}
    issues = check_settings(graph, await service_infos(db, graph), inst.params or {}, inst.config or {},
                            secrets, version=version, params_required=False)
    return version, issues, {**v.graph, "chat_experience": graph.chat_experience}


async def _out(db: AsyncSession, inst: Instance, user: User) -> InstanceOut:
    version, issues, graph = await _issues(db, inst)
    chat_issues = chat_mod.contract_issues(graph) if inst.chat_enabled else []
    return InstanceOut(
        id=inst.id, workflow_id=inst.workflow_id, workflow_name=inst.workflow.name, workflow_title=inst.workflow.title,
        name=inst.name, description=inst.description, version=inst.version, resolved_version=version,
        params=inst.params or {}, config=inst.config or {},
        secrets={n: sorted(f) for n, f in (inst.secrets_enc or {}).items() if f},
        owner_email=inst.owner.email if inst.owner else None,
        can_edit=user.role != Role.viewer and can_edit(user, inst.owner_id),
        issues=[i.to_dict() for i in issues], webhook=inst.webhook_hash is not None,
        mcp_enabled=bool(inst.mcp_enabled), mcp_tool=mcp.tool_name(inst.workflow.name, inst.name),
        chat_enabled=bool(inst.chat_enabled), chat_settings=inst.chat_settings or {}, chat_key=inst.chat_key,
        chat_experience=(graph or {}).get("chat_experience"),
        chat_issues=chat_issues, webhook_created_at=inst.webhook_created_at, created_at=inst.created_at, updated_at=inst.updated_at)


async def _get(db: AsyncSession, instance_id: uuid.UUID) -> Instance:
    inst = await db.get(Instance, instance_id)
    if not inst:
        raise HTTPException(404, "instance not found")
    return inst


async def _check_name(db: AsyncSession, workflow_id: uuid.UUID, name: str, own_id: uuid.UUID | None = None) -> None:
    stmt = select(Instance.id).where(Instance.workflow_id == workflow_id, Instance.name == name)
    if own_id:
        stmt = stmt.where(Instance.id != own_id)
    if (await db.execute(stmt.limit(1))).scalar_one_or_none():
        raise HTTPException(409, f"this workflow already has an instance named '{name}'")


def _clean(d: dict) -> dict:
    """Drop empty per-node maps."""
    return {k: v for k, v in d.items() if v}


async def _save(db: AsyncSession, inst: Instance, user: User) -> InstanceOut:
    try:
        await access.check_files(db, user, inst.params)  # files in its settings: the editor's own
    except HTTPException:
        await db.rollback()
        raise
    _, issues, _ = await _issues(db, inst)
    hard = [i for i in issues if i.hard]
    if hard:
        await db.rollback()
        raise HTTPException(422, detail={"code": "invalid_instance", "errors": [i.message for i in hard],
                                         "issues": [i.to_dict() for i in hard]})
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, f"this workflow already has an instance named '{inst.name}'")
    await db.refresh(inst)
    return await _out(db, inst, user)


@router.get("/instances", response_model=list[InstanceOut])
async def list_instances(workflow_id: uuid.UUID | None = None, db: AsyncSession = Depends(get_db),
                         user: User = Depends(current_user)):
    stmt = select(Instance).order_by(Instance.name)
    if workflow_id:
        stmt = stmt.where(Instance.workflow_id == workflow_id)
    return [await _out(db, i, user) for i in (await db.execute(stmt)).scalars().all()]


@router.post("/workflows/{workflow_id}/instances", response_model=InstanceOut, status_code=201)
async def create_instance(workflow_id: uuid.UUID, body: InstanceCreate, db: AsyncSession = Depends(get_db),
                          user: User = Depends(require(Role.editor))):
    w = await get_workflow(db, workflow_id)
    await _check_name(db, w.id, body.name)
    inst = Instance(workflow_id=w.id, name=body.name, description=body.description, version=body.version,
                    params=body.params, config=_clean(body.config), owner_id=user.id,
                    secrets_enc=_clean({n: {k: encrypt_secret(v) for k, v in f.items()} for n, f in body.secrets.items()}))
    db.add(inst)
    await db.flush()
    await db.refresh(inst, ["workflow", "owner"])
    return await _save(db, inst, user)


@router.get("/instances/{instance_id}", response_model=InstanceOut)
async def read_instance(instance_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    return await _out(db, await _get(db, instance_id), user)


def _check_edit(user: User, inst: Instance) -> None:
    if user.role == Role.viewer or not can_edit(user, inst.owner_id):
        raise HTTPException(403, "only the instance owner or an admin can change it")


@router.post("/instances/{instance_id}/chat-services")
async def chat_services(instance_id: uuid.UUID, settings: ChatSettingsIn, probe: bool = False,
                        db: AsyncSession = Depends(get_db), user: User = Depends(require(Role.editor))):
    """Expose only configured names and health, never operator URLs or provider errors."""
    _check_edit(user, await _get(db, instance_id))
    await db.rollback()
    cfg = get_settings()
    result = {"tts": sorted(cfg.tts_bindings), "stt": sorted(cfg.stt_bindings)}
    if probe:
        async def healthy(factory, name):
            try:
                return await factory(name).healthy()
            except ValueError:
                return False
        result["healthy"] = await asyncio.gather(healthy(speech.synthesis, settings.tts_binding),
                                                 healthy(speech.recognition, settings.stt_binding))
    return result


@router.put("/instances/{instance_id}", response_model=InstanceOut)
async def update_instance(instance_id: uuid.UUID, body: InstanceUpdate, db: AsyncSession = Depends(get_db),
                          user: User = Depends(require(Role.editor))):
    inst = await _get(db, instance_id)
    _check_edit(user, inst)
    if body.name is not None:
        await _check_name(db, inst.workflow_id, body.name, inst.id)
        inst.name = body.name
    if body.description is not None:
        inst.description = body.description
    if body.follow_latest:
        inst.version = None
    elif body.version is not None:
        inst.version = body.version
    if body.params is not None:
        inst.params = body.params
    if body.mcp_enabled is not None:
        inst.mcp_enabled = body.mcp_enabled
    if body.chat_enabled is not None:
        inst.chat_enabled = body.chat_enabled
    if body.chat_settings is not None:
        cfg = get_settings()
        for field, bindings in [("tts_binding", cfg.tts_bindings), ("stt_binding", cfg.stt_bindings)]:
            name = getattr(body.chat_settings, field)
            if name is not None and name != (inst.chat_settings or {}).get(field) and name not in bindings:
                raise HTTPException(422, f"Unknown chat service binding for {field}")
        inst.chat_settings = body.chat_settings.model_dump(exclude_none=True)
    if body.config is not None:
        inst.config = _clean(body.config)
    if body.secrets is not None:
        secrets = {n: dict(f) for n, f in (inst.secrets_enc or {}).items()}
        for node, fields in body.secrets.items():
            for k, v in fields.items():
                if v is None:
                    secrets.get(node, {}).pop(k, None)
                else:
                    secrets.setdefault(node, {})[k] = encrypt_secret(v)
        inst.secrets_enc = _clean(secrets)
    return await _save(db, inst, user)


@router.delete("/instances/{instance_id}", status_code=204)
async def delete_instance(instance_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                          user: User = Depends(require(Role.editor))):
    inst = await _get(db, instance_id)
    _check_edit(user, inst)
    active = (await db.execute(select(Run.id).where(Run.instance_id == inst.id, Run.status.in_(("queued", "running")))
                               .limit(1))).scalar_one_or_none()
    if active:
        raise HTTPException(409, "this instance has runs in progress (they need its secrets): cancel them first")
    for r in (await db.execute(select(Run).where(Run.instance_id == inst.id))).scalars():
        r.instance_id = None  # keep the history (SQLite does not apply ON DELETE SET NULL)
        r.schedule_id = None
    scheds = (await db.execute(select(Schedule).where(Schedule.instance_id == inst.id))).scalars().all()
    await schedules.forget(list(scheds))
    for sc in scheds:
        await db.delete(sc)
    await db.delete(inst)
    await db.commit()


@router.post("/instances/{instance_id}/chat-key", response_model=InstanceOut)
async def create_chat_key(instance_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                          user: User = Depends(require(Role.editor))):
    """Open the assistant to anyone with its link or widget (or change its link: the old one stops working)."""
    inst = await _get(db, instance_id)
    _check_edit(user, inst)
    inst.chat_key = chat_mod.new_key()
    return await _save(db, inst, user)


@router.delete("/instances/{instance_id}/chat-key", response_model=InstanceOut)
async def delete_chat_key(instance_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                          user: User = Depends(require(Role.editor))):
    """Close the assistant to visitors (signed-in users keep it)."""
    inst = await _get(db, instance_id)
    _check_edit(user, inst)
    inst.chat_key = None
    return await _save(db, inst, user)


@router.post("/instances/{instance_id}/webhook", response_model=WebhookOut, status_code=201)
async def create_webhook(instance_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                         user: User = Depends(require(Role.editor))):
    """Turn on the webhook (or replace its URL: the old one stops working). The URL is shown only now."""
    inst = await _get(db, instance_id)
    _check_edit(user, inst)
    token, digest = hooks.new_token()
    inst.webhook_hash, inst.webhook_created_at = digest, datetime.now(timezone.utc)
    await db.commit()
    return WebhookOut(path=f"/api/hooks/{token}", token=token, created_at=inst.webhook_created_at)


@router.delete("/instances/{instance_id}/webhook", status_code=204)
async def delete_webhook(instance_id: uuid.UUID, db: AsyncSession = Depends(get_db),
                         user: User = Depends(require(Role.editor))):
    inst = await _get(db, instance_id)
    _check_edit(user, inst)
    inst.webhook_hash = inst.webhook_created_at = None
    await db.commit()


@router.post("/instances/{instance_id}/runs", response_model=RunOut, status_code=201)
async def run_instance(instance_id: uuid.UUID, body: InstanceRunIn, db: AsyncSession = Depends(get_db),
                       user: User = Depends(require(Role.editor))):
    """Run with the instance's settings; `params` given here override the saved ones."""
    inst = await _get(db, instance_id)
    await access.check_files(db, user, body.params)
    return await launch(db, user, inst.workflow, inst.version, {**(inst.params or {}), **body.params}, inst)
