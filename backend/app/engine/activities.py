"""Temporal activities: everything that does I/O (database, services, storage).

`run_node` is one attempt at one node. It heartbeats while it works so that Temporal notices a
dead worker and delivers cancellation; the heartbeat carries the service job id, so a retry after
a worker crash follows the job that is already running instead of starting the work again.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import jmespath
from sqlalchemy import select, update
from temporalio import activity
from temporalio.exceptions import ApplicationError

from .. import db, events, invocation
from ..adapters import AdapterError
from ..contract import validate_instance
from ..models import Instance, NodeRun, Run, RunStatus, Service
from ..security import decrypt_secret
from ..routers.services import adapter_for
from .scheduler import full_context, resolve_outputs

MAX_LOGS = 200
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
    outputs, out_errors = resolve_outputs(output_exprs, full_context(params, result.get("outputs") or {}), jmespath.search)
    status = result["status"]
    error = None
    if result.get("errors") or out_errors:
        error = {"nodes": result.get("errors") or {}, "outputs": out_errors}
    async with db.SessionLocal() as s:
        run = await s.get(Run, uuid.UUID(run_id))
        if run is None:
            return outputs
        run.status = status
        run.outputs = invocation.strip_urls(outputs) if status == "succeeded" else (invocation.strip_urls(outputs) or None)
        run.error = error
        run.finished_at = now()
        run.started_at = run.started_at or run.finished_at
        # Nodes that never ran.
        final = result.get("nodes") or {}
        rows = (await s.execute(select(NodeRun).where(NodeRun.run_id == run.id))).scalars().all()
        for nr in rows:
            if nr.status not in ("pending", "running", "retrying"):
                continue
            state = final.get(nr.node_id)
            if nr.item >= 0:  # loop items that never ran or never finished
                state = "cancelled" if state == "cancelled" or nr.status != "pending" else "skipped"
            if state in ("skipped", "cancelled", "failed"):
                nr.status = state
                nr.finished_at = nr.finished_at or now()
        await events.notify(s, run_id)
        await s.commit()
    events.publish(run_id)
    return outputs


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
        if self.dirty and (force or time.monotonic() - self.last >= FLUSH_EVERY_S):
            self.dirty, self.last = False, time.monotonic()
            await _set_node(self.run_id, self.node_id, self.item, progress=self.progress, message=self.message, logs=self.logs,
                            log_count=self.log_count)

    async def resume(self, attempt: int) -> None:
        """A retry keeps the earlier attempts' log lines, then marks where this one starts."""
        async with db.SessionLocal() as s:
            row = (await s.execute(select(NodeRun.logs, NodeRun.log_count, NodeRun.error).where(
                *_row(self.run_id, self.node_id, self.item)))).one_or_none()
        if row:
            self.logs, self.log_count = list(row.logs or []), row.log_count or len(row.logs or [])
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


async def _follow(adapter, mode: str, job_id: str, progress: _Progress) -> dict:
    """Wait for a service job to finish; returns its outputs."""
    if mode == "stream":
        final: dict | None = None
        async for ev in adapter.stream(job_id, None):
            if ev.event in ("progress", "log"):
                progress.event(ev.event, ev.data)
                await progress.flush()
            elif ev.event == "result":
                final = {"status": "succeeded", "outputs": ev.data.get("outputs") or {}}
            elif ev.event == "error":
                final = {"status": "failed", "error": ev.data.get("error") or {}}
            elif ev.event == "cancelled":
                final = {"status": "cancelled"}
        if final is None:  # stream closed early: ask for the status
            st = await adapter.get_job(job_id)
            final = {"status": st.status, "outputs": st.outputs, "error": st.error}
    else:
        while True:
            st = await adapter.get_job(job_id)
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


@activity.defn(name="flowforge.run_node")
async def run_node(run_id: str, node: dict, context: dict, max_attempts: int, item: int | None = None) -> dict:
    """One attempt at one node, or at one item of a loop (`item` is its index)."""
    info = activity.info()
    node_id = node["id"]
    key = -1 if item is None else item
    hb_details: dict = {"job_id": info.heartbeat_details[0] if info.heartbeat_details else None}
    hb = asyncio.create_task(_heartbeat(hb_details))
    progress = _Progress(run_id, node_id, key)
    adapter = None
    try:
        async with db.SessionLocal() as s:
            service = await s.get(Service, uuid.UUID(node["service_id"]))
            if service is None:
                raise _fail(f"service {node.get('service') or node['service_id']} is not registered", "service_missing", False)
            manifest = service.manifest
            adapter = adapter_for(service)
        secrets = await _secrets(run_id, node_id)
        progress.redact = Redactor(list(secrets.values()))
        if info.attempt > 1:
            await progress.resume(info.attempt)

        inputs = resolve_inputs(node, context)
        errors = validate_instance(manifest.get("input_schema"), inputs)
        if errors:
            await _set_node(run_id, node_id, key, inputs=invocation.strip_urls(inputs))
            raise _fail("invalid inputs: " + "; ".join(errors), "invalid_inputs", False)
        try:
            call_inputs, artifacts = await invocation.prepare(inputs, run_id, node_id if item is None else f"{node_id}/{item}")
        except invocation.InvalidArtifact as e:
            raise _fail(str(e), "invalid_artifact", False) from e

        await _set_node(run_id, node_id, key, status="running", attempt=info.attempt, inputs=inputs, error=None,
                        started_at=now(), finished_at=None, progress=None, message=None)
        config = {**(node.get("config") or {}), **secrets}
        call_ctx = {"run_id": run_id, "node_id": node_id, "attempt": info.attempt, "artifacts": artifacts}

        job_id = await _resumable_job(adapter, run_id, node_id, key, hb_details["job_id"], info.attempt)
        if job_id:
            hb_details["job_id"] = job_id
            activity.logger.info("resuming job %s of node %s", job_id, node_id)
            outputs = await _follow(adapter, manifest.get("mode", "sync"), job_id, progress)
        else:
            res = await adapter.invoke(call_inputs, config, call_ctx)
            if res.job_id:
                hb_details["job_id"] = res.job_id
                activity.heartbeat(res.job_id)
                await _set_node(run_id, node_id, key, job_id=res.job_id)
                outputs = await _follow(adapter, manifest.get("mode", "sync"), res.job_id, progress)
            else:
                outputs = res.outputs or {}

        outputs = invocation.strip_urls(outputs)
        warnings = validate_instance(manifest.get("output_schema"), outputs)
        warnings += await invocation.check_outputs(outputs, inputs, artifacts.get("prefix"))
        await progress.flush(force=True)
        await _set_node(run_id, node_id, key, status="succeeded", outputs=outputs, warnings=warnings,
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


ALL = [run_started, run_finished, run_node, node_state, loop_started, loop_finished]
