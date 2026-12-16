"""Temporal activities: everything that does I/O (database, services, storage).

`run_node` is one attempt at one node. It heartbeats while it works so that Temporal notices a
dead worker and delivers cancellation; the heartbeat carries the service job id, so a retry after
a worker crash follows the job that is already running instead of starting the work again.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import jmespath
from sqlalchemy import select, update
from temporalio import activity
from temporalio.exceptions import ApplicationError

from .. import agent_tools, approvals, chat, db, events, invocation, model_registry, templates, values
from .. import usage as usage_mod
from ..models import AIModel
from ..adapters import AdapterError
from ..contract import node_output_schema, validate_instance
from ..models import Approval, Instance, NodeCache, NodeRun, Run, RunStatus, Schedule, Service
from ..adapters.http import make_client
from ..config import get_settings
from ..security import decrypt_secret
from ..routers.services import adapter_for
from .scheduler import full_context, resolve_outputs

MAX_LOGS = 200


def _budget(node: dict) -> int:
    """How large a node's outputs may stay in the engine (a loop item gets a share: the workflow says)."""
    own = values.budget_bytes()
    return min(own, values.budget_bytes(node["inline_kb"])) if node.get("inline_kb") else own


async def _loaded(context: dict) -> dict:
    """The context with the large values loaded back (activities work on real values)."""
    try:
        return await values.resolve_if_needed(context)
    except values.LargeValueError as e:
        raise _fail(str(e), "large_value", True) from e


async def _spilled(data: Any, run_id: str, budget: int | None = None) -> Any:
    try:
        return await values.spill(data, run_id, budget)
    except values.LargeValueError as e:
        raise _fail(str(e), "large_value", True) from e
FLUSH_EVERY_S = 0.5  # progress and logs reach live views at most this late


def now() -> datetime:
    return datetime.now(timezone.utc)


def _row(run_id: str, node_id: str, item: int = -1):
    return (NodeRun.run_id == uuid.UUID(run_id), NodeRun.node_id == node_id, NodeRun.item == item)


async def _set_node(run_id: str, node_id: str, item: int = -1, **values: Any) -> None:
    """Update one node's row (item -1) or one loop item's row."""
    async with db.SessionLocal() as s:
        await s.execute(update(NodeRun).where(*_row(run_id, node_id, item)).values(**values))
        await events.notify(s, run_id)
        await s.commit()
    events.publish(run_id)


def _fail(message: str, code: str, retryable: bool, details: dict | None = None) -> ApplicationError:
    return ApplicationError(message, details or {"code": code, "message": message}, type=code, non_retryable=not retryable)


# ----------------------------------------------------------------------- scheduled runs
@activity.defn(name="flowforge.prepare_scheduled_run")
async def prepare_scheduled_run(schedule_id: str, engine_id: str) -> dict:
    """A schedule fired: record the run from its instance's current settings.

    Returns {run_id, graph, params}, or {error} when the run cannot start (then a failed run is
    recorded when possible, so the problem shows up in the run history).
    """
    from .. import launch

    async with db.SessionLocal() as s:
        existing = (await s.execute(select(Run).where(Run.engine_id == engine_id))).scalar_one_or_none()
        sched = await s.get(Schedule, uuid.UUID(schedule_id))
        if sched is None:
            return {"error": "the schedule no longer exists"}
        inst, w = sched.instance, sched.instance.workflow
        params = dict(inst.params or {})
        try:
            prepared = await launch.prepare(s, w, inst.version, params, inst)
        except launch.RunRefused as e:
            if existing is None:
                s.add(Run(workflow_id=w.id, version=inst.version or w.latest_version or 0, params=params, config={},
                          instance_id=inst.id, schedule_id=sched.id, engine_id=engine_id, created_by_id=sched.owner_id,
                          trigger="schedule", status=RunStatus.failed.value, finished_at=now(),
                          error={"message": f"scheduled run refused: {e}", "detail": e.detail}))
                await s.commit()
            return {"error": str(e)}
        run = existing or await launch.record(s, w, prepared, params, instance=inst, created_by_id=sched.owner_id,
                                              schedule_id=sched.id, engine_id=engine_id)
        return {"run_id": str(run.id), "graph": prepared.graph, "params": await _spilled(params, str(run.id))}


# ----------------------------------------------------------------------- run state
@activity.defn(name="flowforge.run_started")
async def run_started(run_id: str) -> None:
    async with db.SessionLocal() as s:
        await s.execute(update(Run).where(Run.id == uuid.UUID(run_id), Run.status == RunStatus.queued.value)
                        .values(status=RunStatus.running.value, started_at=now()))
        await events.notify(s, run_id)
        await s.commit()
    events.publish(run_id)


@activity.defn(name="flowforge.run_finished")
async def run_finished(run_id: str, result: dict, params: dict, output_exprs: dict[str, str]) -> dict:
    """Record the final state; evaluate the workflow outputs. Returns them."""
    context = await _loaded(full_context(params, result.get("outputs") or {}))
    outputs, out_errors = resolve_outputs(output_exprs, context, jmespath.search)
    status = result["status"]
    error = None
    if result.get("errors") or out_errors:
        error = {"nodes": result.get("errors") or {}, "outputs": out_errors}
    async with db.SessionLocal() as s:
        run = await s.get(Run, uuid.UUID(run_id))
        if run is None:
            return await _spilled(outputs, run_id)
        run.status = status
        run.outputs = invocation.strip_urls(outputs) if status == "succeeded" else (invocation.strip_urls(outputs) or None)
        run.error = error
        run.finished_at = now()
        run.started_at = run.started_at or run.finished_at
        # Nodes that never ran.
        final = result.get("nodes") or {}
        rows = (await s.execute(select(NodeRun).where(NodeRun.run_id == run.id))).scalars().all()
        for nr in rows:
            if nr.status not in ("pending", "running", "retrying", "waiting"):
                continue
            state = final.get(nr.node_id)
            if nr.item >= 0:  # loop items that never ran or never finished
                state = "cancelled" if state == "cancelled" or nr.status != "pending" else "skipped"
            if state in ("skipped", "cancelled", "failed"):
                nr.status = state
                nr.finished_at = nr.finished_at or now()
        run.usage = usage_mod.summarize(e for nr in rows for e in (nr.usage or []))
        # Requests nobody answered before the run ended (cancelled, or another branch failed).
        withdrawn = await s.execute(update(Approval).where(
            Approval.run_id == run.id, Approval.status == "pending").values(status="cancelled", decided_at=now()))
        await events.notify(s, run_id)
        if withdrawn.rowcount:
            await events.notify(s, events.APPROVALS)
        chat_topic = await chat.finish(s, run) if run.trigger == "chat" else None
        await s.commit()
    events.publish(run_id)
    events.publish(events.APPROVALS)
    if chat_topic:
        events.publish(chat_topic)
    # The run keeps its outputs whole (API, webhooks, chat); the engine gets them within its limits.
    return await _spilled(outputs, run_id)


# ------------------------------------------------------------------------ secrets
REDACTED = "••••••"


class Redactor:
    """Masks secret values in whatever a run records (logs, messages, errors)."""

    def __init__(self, values: list[str] | None = None):
        # Longest first, so a secret containing another is masked whole; very short values would
        # mask ordinary text and say little anyway.
        self.values = sorted({v for v in values or [] if isinstance(v, str) and len(v) >= 4}, key=len, reverse=True)

    def __call__(self, value: Any) -> Any:
        if not self.values:
            return value
        if isinstance(value, str):
            for v in self.values:
                value = value.replace(v, REDACTED)
            return value
        if isinstance(value, dict):
            return {k: self(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self(v) for v in value]
        return value

    def error(self, err: ApplicationError) -> ApplicationError:
        if not self.values:
            return err
        details = self(err.details[0]) if err.details else {"code": err.type, "message": err.message}
        return ApplicationError(self(err.message), details, type=err.type, non_retryable=err.non_retryable)


async def _secrets(run_id: str, node_id: str) -> dict[str, str]:
    """Decrypted secrets of this node, from the run's instance (read here so they never enter the engine)."""
    async with db.SessionLocal() as s:
        run = await s.get(Run, uuid.UUID(run_id))
        if run is None or run.instance_id is None:
            return {}
        inst = await s.get(Instance, run.instance_id)
        enc = ((inst.secrets_enc or {}) if inst else {}).get(node_id) or {}
    try:
        return {k: decrypt_secret(v) for k, v in enc.items()}
    except ValueError as e:
        raise _fail(str(e), "secret_unreadable", False) from e


# ------------------------------------------------------------------ control flow
@activity.defn(name="flowforge.node_state")
async def node_state(run_id: str, node_id: str, values: dict) -> None:
    """Record a decision the workflow made about a node (skipped by its condition, failed…)."""
    stamp = {k: now() for k in ("started_at", "finished_at") if values.pop(k, None)}
    await _set_node(run_id, node_id, **values, **stamp)


@activity.defn(name="flowforge.loop_started")
async def loop_started(run_id: str, node_id: str, count: int) -> None:
    """A loop node starts: one pending row per item."""
    async with db.SessionLocal() as s:
        exists = {i for (i,) in (await s.execute(select(NodeRun.item).where(
            NodeRun.run_id == uuid.UUID(run_id), NodeRun.node_id == node_id, NodeRun.item >= 0)))}
        for i in range(count):
            if i not in exists:  # the activity may be retried
                s.add(NodeRun(run_id=uuid.UUID(run_id), node_id=node_id, item=i, status="pending", attempt=0,
                              warnings=[], logs=[]))
        await s.execute(update(NodeRun).where(*_row(run_id, node_id)).values(
            status="running", item_count=count, attempt=1, started_at=now(), finished_at=None, error=None))
        await events.notify(s, run_id)
        await s.commit()
    events.publish(run_id)


@activity.defn(name="flowforge.loop_items")
async def loop_items(run_id: str, node_id: str, count: int) -> None:
    """A stream loop got more items: rows up to `count`."""
    async with db.SessionLocal() as s:
        have = (await s.execute(select(NodeRun.item).where(
            NodeRun.run_id == uuid.UUID(run_id), NodeRun.node_id == node_id, NodeRun.item >= 0))).scalars().all()
        for i in range(max(have, default=-1) + 1, count):
            s.add(NodeRun(run_id=uuid.UUID(run_id), node_id=node_id, item=i, status="pending", attempt=0,
                          warnings=[], logs=[]))
        await s.execute(update(NodeRun).where(*_row(run_id, node_id)).values(item_count=count))
        await events.notify(s, run_id)
        await s.commit()
    events.publish(run_id)


@activity.defn(name="flowforge.loop_finished")
async def loop_finished(run_id: str, node_id: str, status: str, outputs: list | None, error: dict | None) -> None:
    async with db.SessionLocal() as s:
        await s.execute(update(NodeRun).where(*_row(run_id, node_id)).values(
            status=status, outputs=outputs, error=error, finished_at=now()))
        # items not started because another failed
        await s.execute(update(NodeRun).where(
            NodeRun.run_id == uuid.UUID(run_id), NodeRun.node_id == node_id, NodeRun.item >= 0,
            NodeRun.status == "pending").values(status="skipped", finished_at=now()))
        await events.notify(s, run_id)
        await s.commit()
    events.publish(run_id)


# ------------------------------------------------------------------------ one node
class _Progress:
    """Collects progress/log events from a job and writes them to the database at most once a second."""

    def __init__(self, run_id: str, node_id: str, item: int = -1):
        self.run_id, self.node_id, self.item = run_id, node_id, item
        self.redact = Redactor()
        self.progress: float | None = None
        self.message: str | None = None
        self.logs: list[dict] = []
        self.log_count = 0  # lines ever logged: live views use it to send only the new ones
        self.dirty = False
        self.last = 0.0
        # Model calls: those of earlier jobs (earlier attempts) and those of the job followed now.
        self.usage_prev: list[dict] = []
        self.usage_cur: list[dict] = []
        self.usage_job_key: str | None = None
        self.usage_dirty = False
        self._prices: dict[str, dict | None] | None = None

    def usage_job(self, key: str) -> None:
        """Count the model calls of this job (a job followed again after a retry is counted once)."""
        self.usage_prev = [e for e in self.usage_prev + self.usage_cur if e.get("job") != key]
        self.usage_cur, self.usage_job_key = [], key

    def usage_add(self, raw: Any) -> None:
        """One more call (a `usage` stream event)."""
        new = [{**e, "job": self.usage_job_key} for e in usage_mod.normalize(raw)]
        if new:
            self.usage_cur += new
            self.usage_dirty = True

    def usage_total(self, raw: Any) -> None:
        """All of the job's calls so far (a job status, a result, a sync answer)."""
        if raw is None:
            return
        self.usage_cur = [{**e, "job": self.usage_job_key} for e in usage_mod.normalize(raw)]
        self.usage_dirty = True

    async def _priced_usage(self) -> list[dict]:
        if self._prices is None:
            async with db.SessionLocal() as s:
                self._prices = {m.name: m.prices for m in (await s.execute(select(AIModel))).scalars()}
        return usage_mod.price(self.usage_prev + self.usage_cur, self._prices)

    def event(self, kind: str, data: dict) -> None:
        if kind == "progress":
            self.progress, self.message = data.get("progress", self.progress), self.redact(data.get("message", self.message))
        elif kind == "log":
            self.logs = (self.logs + [{"level": data.get("level", "info"), "message": self.redact(data.get("message", ""))}])[-MAX_LOGS:]
            self.log_count += 1
        else:
            return
        self.dirty = True

    async def flush(self, force: bool = False) -> None:
        if (self.dirty or self.usage_dirty) and (force or time.monotonic() - self.last >= FLUSH_EVERY_S):
            values: dict[str, Any] = {}
            if self.dirty:
                values |= {"progress": self.progress, "message": self.message, "logs": self.logs, "log_count": self.log_count}
            if self.usage_dirty:
                values["usage"] = await self._priced_usage() or None
            self.dirty = self.usage_dirty = False
            self.last = time.monotonic()
            await _set_node(self.run_id, self.node_id, self.item, **values)

    async def resume(self, attempt: int) -> None:
        """A retry keeps the earlier attempts' log lines, then marks where this one starts."""
        async with db.SessionLocal() as s:
            row = (await s.execute(select(NodeRun.logs, NodeRun.log_count, NodeRun.error, NodeRun.usage).where(
                *_row(self.run_id, self.node_id, self.item)))).one_or_none()
        if row:
            self.logs, self.log_count = list(row.logs or []), row.log_count or len(row.logs or [])
            self.usage_prev = list(row.usage or [])
            why = (row.error or {}).get("message")
        else:
            why = None
        self.event("log", {"level": "warning", "message": f"attempt {attempt}" + (f" (previous: {why})" if why else "")})


async def _heartbeat(details: dict) -> None:
    while True:
        activity.heartbeat(details.get("job_id"))
        await asyncio.sleep(5)


def resolve_inputs(node: dict, context: dict) -> dict:
    inputs = {}
    for name, text in (node.get("templates") or {}).items():
        if text and text.strip():
            try:
                inputs[name] = templates.render(text, context)
            except templates.TemplateFailed as e:
                raise _fail(f"input '{name}': template: {e}", "invalid_template", False) from e
    for name, expr in (node.get("inputs") or {}).items():
        if not expr or not expr.strip():
            continue
        try:
            value = jmespath.search(expr, context)
        except Exception as e:  # noqa: BLE001
            raise _fail(f"input '{name}': {str(e).splitlines()[0]}", "invalid_mapping", False) from e
        if value is not None:
            inputs[name] = value
    return inputs


class _Emitter:
    """Forwards what a stream node emits to its run's workflow (signals), in small batches.

    Signals land in the workflow history before this activity completes, so consumers see every
    item, in order; the workflow drops duplicates (same job and event id) after a retry.
    """

    BATCH, EVERY_S = 50, 0.2

    def __init__(self, node_id: str):
        self.node_id = node_id
        self.pending: list[dict] = []
        self.last = time.monotonic()
        self.sent = 0

    async def add(self, job_id: str, event_id, data: Any) -> None:
        self.pending.append({"job": job_id, "id": event_id, "data": data})
        if len(self.pending) >= self.BATCH or time.monotonic() - self.last >= self.EVERY_S:
            await self.flush()

    async def flush(self) -> None:
        if not self.pending:
            return
        from .client import get_client

        info = activity.info()
        batch, self.pending, self.last = self.pending, [], time.monotonic()
        handle = (await get_client()).get_workflow_handle(info.workflow_id, run_id=info.workflow_run_id)
        await handle.signal("flowforge.emitted", args=[self.node_id, batch])
        self.sent += len(batch)


async def _follow(adapter, mode: str, job_id: str, progress: _Progress, emitter: _Emitter | None = None) -> dict:
    """Wait for a service job to finish; returns its outputs."""
    if mode == "stream":
        final: dict | None = None
        async for ev in adapter.stream(job_id, None):
            if ev.event == "data" and emitter is not None:
                await emitter.add(job_id, ev.id, (ev.data or {}).get("data"))
            elif ev.event in ("progress", "log"):
                progress.event(ev.event, ev.data)
                await progress.flush()
            elif ev.event == "usage":
                progress.usage_add((ev.data or {}).get("usage"))
                await progress.flush()
            elif ev.event == "result":
                progress.usage_total(ev.data.get("usage"))
                final = {"status": "succeeded", "outputs": ev.data.get("outputs") or {}}
            elif ev.event == "error":
                progress.usage_total(ev.data.get("usage"))
                final = {"status": "failed", "error": ev.data.get("error") or {}}
            elif ev.event == "cancelled":
                final = {"status": "cancelled"}
        if final is None:  # stream closed early: ask for the status
            st = await adapter.get_job(job_id)
            progress.usage_total(st.usage)
            final = {"status": st.status, "outputs": st.outputs, "error": st.error}
        if emitter is not None:
            await emitter.flush()
    else:
        while True:
            st = await adapter.get_job(job_id)
            progress.usage_total(st.usage)
            if st.progress is not None or st.message:
                progress.event("progress", {"progress": st.progress, "message": st.message})
            await progress.flush()
            if st.status in ("succeeded", "failed", "cancelled"):
                final = {"status": st.status, "outputs": st.outputs, "error": st.error}
                break
            await asyncio.sleep(1)
    if final["status"] == "succeeded":
        return final.get("outputs") or {}
    if final["status"] == "cancelled":
        raise _fail("the service cancelled the job", "job_cancelled", False)
    err = final.get("error") or {}
    raise _fail(err.get("message") or "the service job failed", err.get("code") or "job_failed",
                bool(err.get("retryable")), err)


# ------------------------------------------------------------------------------ cache
async def _cache_key(service_ref: str, inputs: dict, config: dict, secrets: dict, models: dict | None = None) -> str:
    """What determines a call's outputs: the service version, the inputs (files by content), the
    config, the secrets (by digest only: another key may give other results) and the models it
    names (what they point to: a name moved to another model is another call)."""
    secret_digest = hashlib.sha256(json.dumps(secrets, sort_keys=True, default=str).encode()).hexdigest()
    used = {k: {f: v for f, v in m.items() if f != "api_key"} for k, m in (models or {}).items()}
    material = {"service": service_ref, "inputs": await invocation.content_identity(inputs),
                "config": config, "secrets": secret_digest, "models": used}
    return hashlib.sha256(json.dumps(material, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()


async def _cache_get(key: str) -> dict | None:
    async with db.SessionLocal() as s:
        row = await s.get(NodeCache, key)
        if row is None:
            return None
        expires = row.expires_at
        if expires is not None and expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        if expires is not None and expires <= now():
            await s.delete(row)
            await s.commit()
            return None
        row.hits, row.last_hit_at = row.hits + 1, now()
        outputs = row.outputs
        await s.commit()
        return outputs


async def _cache_put(key: str, service_id, outputs: dict, ttl_s: int | None) -> None:
    async with db.SessionLocal() as s:
        await s.merge(NodeCache(key=key, service_id=service_id, outputs=outputs, created_at=now(), hits=0,
                                expires_at=now() + timedelta(seconds=ttl_s) if ttl_s else None))
        await s.commit()


@activity.defn(name="flowforge.run_node")
async def run_node(run_id: str, node: dict, context: dict, max_attempts: int, item: int | None = None,
                   emit: bool = False) -> dict:
    """One attempt at one node, or at one item of a loop (`item` is its index).

    `emit`: another node consumes this one's stream; forward its `data` events to the workflow.
    """
    info = activity.info()
    node_id = node["id"]
    key = -1 if item is None else item
    hb_details: dict = {"job_id": info.heartbeat_details[0] if info.heartbeat_details else None}
    hb = asyncio.create_task(_heartbeat(hb_details))
    progress = _Progress(run_id, node_id, key)
    emitter = _Emitter(node_id) if emit else None
    adapter = None
    try:
        async with db.SessionLocal() as s:
            service = await s.get(Service, uuid.UUID(node["service_id"]))
            if service is None:
                raise _fail(f"service {node.get('service') or node['service_id']} is not registered", "service_missing", False)
            manifest = service.manifest
            adapter = adapter_for(service)
            service_id, service_ref = service.id, f"{service.name}@{service.version}"
        secrets = await _secrets(run_id, node_id)
        models = await model_registry.resolve(manifest.get("config_schema"), {**(node.get("config") or {}), **secrets})
        inputs = resolve_inputs(node, await _loaded(context))
        recorded = await _spilled(invocation.strip_urls(inputs), run_id)  # what the run view shows
        try:
            async with db.SessionLocal() as s:
                tools = await agent_tools.for_call(s, manifest.get("config_schema"), {**(node.get("config") or {}), **secrets},
                                                   run_id, node_id, key,
                                                   agent_tools.bindings(manifest.get("input_schema"), inputs))
        except agent_tools.ToolsError as e:
            raise _fail(str(e), "invalid_config", False) from e
        progress.redact = Redactor(list(secrets.values()) + [m["api_key"] for m in models.values() if m.get("api_key")]
                                   + ([tools["token"]] if tools else []))
        if info.attempt > 1:
            await progress.resume(info.attempt)

        errors = validate_instance(manifest.get("input_schema"), inputs)
        if errors:
            await _set_node(run_id, node_id, key, inputs=recorded)
            raise _fail("invalid inputs: " + "; ".join(errors), "invalid_inputs", False)
        cache_key = None
        if node.get("cache"):
            cache_key = await _cache_key(service_ref, inputs, node.get("config") or {}, secrets, models)
            hit = await _cache_get(cache_key)
            if hit is not None:
                hit = await _spilled(hit, run_id, _budget(node))
                await _set_node(run_id, node_id, key, status="succeeded", attempt=info.attempt, inputs=recorded,
                                outputs=hit, cached=True, warnings=[], error=None, progress=1.0,
                                message="from cache", started_at=now(), finished_at=now())
                return hit
        try:
            call_inputs, artifacts = await invocation.prepare(inputs, run_id, node_id if item is None else f"{node_id}/{item}")
        except invocation.InvalidArtifact as e:
            raise _fail(str(e), "invalid_artifact", False) from e

        await _set_node(run_id, node_id, key, status="running", attempt=info.attempt, inputs=recorded, error=None,
                        started_at=now(), finished_at=None, progress=None, message=None)
        config = {**(node.get("config") or {}), **secrets}
        call_ctx = {"run_id": run_id, "node_id": node_id, "attempt": info.attempt, "artifacts": artifacts}
        if models:
            call_ctx["models"] = models
        if tools:
            call_ctx["tools"] = tools

        job_id = await _resumable_job(adapter, run_id, node_id, key, hb_details["job_id"], info.attempt)
        if job_id:
            hb_details["job_id"] = job_id
            activity.logger.info("resuming job %s of node %s", job_id, node_id)
            progress.usage_job(job_id)
            outputs = await _follow(adapter, manifest.get("mode", "sync"), job_id, progress, emitter)
        else:
            progress.usage_job(f"call-{info.attempt}")
            res = await adapter.invoke(call_inputs, config, call_ctx)
            if res.job_id:
                hb_details["job_id"] = res.job_id
                activity.heartbeat(res.job_id)
                await _set_node(run_id, node_id, key, job_id=res.job_id)
                progress.usage_job(res.job_id)
                outputs = await _follow(adapter, manifest.get("mode", "sync"), res.job_id, progress, emitter)
            else:
                progress.usage_total(res.usage)
                outputs = res.outputs or {}

        outputs = invocation.strip_urls(outputs)
        warnings = validate_instance(node_output_schema(manifest.get("output_schema"), config), outputs)
        warnings += await invocation.check_outputs(outputs, inputs, artifacts.get("prefix"))
        await progress.flush(force=True)
        outputs = await _spilled(outputs, run_id, _budget(node))
        if cache_key:
            await _cache_put(cache_key, service_id, outputs, node.get("cache_ttl_s"))
        await _set_node(run_id, node_id, key, status="succeeded", outputs=outputs, warnings=warnings, cached=False,
                        progress=1.0, finished_at=now())
        return outputs

    except asyncio.CancelledError:
        if adapter is not None and hb_details["job_id"]:
            try:
                await asyncio.shield(adapter.cancel(hb_details["job_id"]))
            except Exception:  # noqa: BLE001  (best effort)
                pass
        await asyncio.shield(_set_node(run_id, node_id, key, status="cancelled", finished_at=now()))
        raise
    except AdapterError as e:
        progress.usage_total(e.usage)
        err = progress.redact.error(_fail(e.message, e.code, e.retryable, e.to_dict()))
        await _record_failure(run_id, node_id, err, info.attempt, max_attempts, progress)
        raise err from None
    except ApplicationError as e:
        err = progress.redact.error(e)
        await _record_failure(run_id, node_id, err, info.attempt, max_attempts, progress)
        raise err from None
    except Exception as e:  # noqa: BLE001
        err = progress.redact.error(_fail(f"internal error: {e!r}", "internal_error", True))
        await _record_failure(run_id, node_id, err, info.attempt, max_attempts, progress)
        raise err from None
    finally:
        hb.cancel()


async def _resumable_job(adapter, run_id: str, node_id: str, item: int, from_heartbeat: str | None,
                         attempt: int) -> str | None:
    """On a retry, the service job of the previous attempt if it is still worth following.

    Heartbeats are throttled, so the job id may not have reached Temporal before a worker died:
    the database (written as soon as the service answers) is the reliable source.
    """
    job_id = from_heartbeat
    if not job_id and attempt > 1:
        async with db.SessionLocal() as s:
            job_id = (await s.execute(select(NodeRun.job_id).where(*_row(run_id, node_id, item)))).scalar_one_or_none()
    if not job_id:
        return None
    try:
        st = await adapter.get_job(job_id)
    except AdapterError:
        return None  # the service no longer knows it (restarted?): start again
    return job_id if st.status in ("queued", "running", "succeeded") else None


async def _record_failure(run_id: str, node_id: str, err: ApplicationError, attempt: int, max_attempts: int,
                          progress: _Progress) -> None:
    final = err.non_retryable or attempt >= max_attempts
    details = err.details[0] if err.details else {"code": err.type, "message": err.message}
    await progress.flush(force=True)
    await _set_node(run_id, node_id, progress.item, status="failed" if final else "retrying", attempt=attempt,
                    error={**details, "attempt": attempt, "final": final}, finished_at=now() if final else None)


# ---------------------------------------------------------------------------- approvals
@activity.defn(name="flowforge.approval_open")
async def approval_open(run_id: str, node: dict, context: dict, item: int | None = None) -> dict:
    """An approval node starts: record the request (once, even on a retry) and say how long to wait.

    Returns {id, wait_s (None: no expiry), status, on_reject, on_expiry}; `status` is not "pending" when
    the request was already decided (a retry after the decision)."""
    node_id, key = node["id"], -1 if item is None else item
    secrets = await _secrets(run_id, node_id)
    cfg = approvals.settings({**(node.get("config") or {}), **secrets})
    inputs = resolve_inputs(node, await _loaded(context))
    errors = validate_instance(approvals.MANIFEST["input_schema"], inputs)
    if errors:
        message = "invalid inputs: " + "; ".join(errors)
        await _set_node(run_id, node_id, key, inputs=await _spilled(invocation.strip_urls(inputs), run_id), status="failed", finished_at=now(),
                        error={"code": "invalid_inputs", "message": message, "final": True})
        raise _fail(message, "invalid_inputs", False)
    created = False
    async with db.SessionLocal() as s:
        a = (await s.execute(select(Approval).where(Approval.run_id == uuid.UUID(run_id), Approval.node_id == node_id,
                                                    Approval.item == key))).scalar_one_or_none()
        if a is None:
            hours = float(cfg["expires_after_h"] or 0)
            a = Approval(run_id=uuid.UUID(run_id), node_id=node_id, item=key, status="pending",
                         title=str(inputs.get("title") or "")[:2000], details=inputs.get("details"),
                         data=invocation.strip_urls(inputs.get("data")), editable=bool(cfg["editable"]),
                         approvers=cfg["approvers"], created_at=now(),
                         expires_at=now() + timedelta(hours=hours) if hours > 0 else None)
            s.add(a)
            created = True
        who = ", ".join(a.approvers) if a.approvers else "any editor or admin"
        await s.execute(update(NodeRun).where(*_row(run_id, node_id, key)).values(
            status="waiting", attempt=activity.info().attempt, inputs=await _spilled(invocation.strip_urls(inputs), run_id),
            started_at=now(), message=f"waiting for approval ({who})"))
        await events.notify(s, run_id)
        await events.notify(s, events.APPROVALS)
        await s.commit()
        await s.refresh(a)
        exp = a.expires_at
        if exp is not None and exp.tzinfo is None:  # (SQLite gives naive datetimes back)
            exp = exp.replace(tzinfo=timezone.utc)
        out = {"id": str(a.id), "status": a.status, "on_reject": cfg["on_reject"], "on_expiry": cfg["on_expiry"],
               "wait_s": max((exp - now()).total_seconds(), 0.0) if exp else None}
        note = _notification(a, run_id) if created and cfg.get("notify_url") else None
    events.publish(run_id)
    events.publish(events.APPROVALS)
    if note:
        await _notify(cfg["notify_url"], note)
    return out


def _notification(a: Approval, run_id: str) -> dict:
    base = get_settings().public_url.rstrip("/")
    link = f"{base}/approvals/{a.id}" if base else None
    text = f"Approval needed: {a.title}" + (f"\n{link}" if link else "")
    return {"text": text, "approval": {"id": str(a.id), "run_id": run_id, "node_id": a.node_id, "title": a.title,
                                       "details": a.details, "approvers": a.approvers, "url": link,
                                       "expires_at": a.expires_at.isoformat() if a.expires_at else None}}


async def _notify(url: str, body: dict) -> None:
    """Best effort: a notification that cannot be sent does not stop the request (it shows in Approvals)."""
    try:
        async with make_client("", timeout=10) as c:
            r = await c.post(url, json=body)
            if r.status_code >= 400:  # (the URL itself may be a secret: not logged)
                activity.logger.warning("approval notification: the notify URL answered %s", r.status_code)
    except Exception as e:  # noqa: BLE001
        activity.logger.warning("approval notification failed: %s", type(e).__name__)


@activity.defn(name="flowforge.approval_close")
async def approval_close(run_id: str, node_id: str, item: int | None, approval_id: str, reason: str,
                         on_expiry: str, on_reject: str) -> dict:
    """Record the outcome on the node. `reason`: "decided" (a signal came) or "expired" (the timer ran out).

    Returns {outputs, outcome: succeeded | skipped | failed, message}. A rejection skips the node (and so the
    nodes after it), lets it succeed with approved false, or fails it, as on_reject says; a loop item is
    never skipped on its own (skip counts as continue)."""
    key = -1 if item is None else item
    async with db.SessionLocal() as s:
        if reason == "expired":
            await approvals.expire(s, uuid.UUID(approval_id), on_expiry)
            await s.commit()
        a = await s.get(Approval, uuid.UUID(approval_id), populate_existing=True)
        if a is None:
            raise _fail("approval request not found", "approval_missing", False)
        if a.status == "pending":  # the signal came before the decision was committed: try again shortly
            raise ApplicationError("decision not recorded yet", type="approval_pending")
        outputs = await _spilled(approvals.outputs(a, on_expiry), run_id)
        message = {"approved": f"approved by {a.decided_by}", "rejected": f"rejected by {a.decided_by}",
                   "expired": "expired: counted as " + ("approved" if outputs["approved"] else "rejected"),
                   "cancelled": "cancelled"}.get(a.status, a.status)
        if a.comment and a.status in ("approved", "rejected"):
            message += f": {a.comment}"
        outcome = "succeeded"
        if not outputs["approved"]:
            outcome = {"fail": "failed", "skip": "skipped" if key < 0 else "succeeded"}.get(on_reject, "succeeded")
        error = {"code": "rejected", "message": message, "final": True} if outcome == "failed" else None
        await s.execute(update(NodeRun).where(*_row(run_id, node_id, key)).values(
            status=outcome, outputs=outputs, message=message, progress=1.0, error=error, finished_at=now()))
        await events.notify(s, run_id)
        await events.notify(s, events.APPROVALS)  # (an expiry closes a request too)
        await s.commit()
    events.publish(run_id)
    events.publish(events.APPROVALS)
    return {"outputs": outputs, "outcome": outcome, "message": message}


@activity.defn(name="flowforge.load_items")
async def load_items(run_id: str, ref: dict, budget_kb: float) -> Any:
    """A loop over a list that was moved to the file store: the list, each item within the budget."""
    items = await _loaded(ref)
    if not isinstance(items, list):
        return items
    budget = values.budget_bytes(budget_kb)
    return [await _spilled(x, run_id, budget) for x in items]


ALL = [load_items, prepare_scheduled_run, run_started, run_finished, run_node, node_state, loop_started, loop_items, loop_finished,
       approval_open, approval_close]
