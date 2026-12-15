"""Build a Flowforge-native service in a few lines.

    from pydantic import BaseModel
    from flowforge_sdk import Service, Context

    class In(BaseModel):
        text: str

    class Out(BaseModel):
        words: int

    svc = Service(name="word-count", version="1.0.0", mode="sync", inputs=In, outputs=Out)

    @svc.handler
    def run(inputs: In, config: dict, ctx: Context) -> Out:
        return Out(words=len(inputs.text.split()))

    app = svc.app   # uvicorn module:app

The handler may be a plain function (run in a worker thread) or a coroutine.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import re
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ValidationError

from . import artifacts as _art
from .artifacts import Artifact

CONTRACT_VERSION = "1"
Mode = Literal["sync", "async", "stream"]
TERMINAL = {"succeeded", "failed", "cancelled"}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9\-_.]*$")


def model_field(kind: str, default: str | None = None, description: str | None = None) -> Any:
    """A config field naming a model declared on the platform (Models page), e.g.
    `embedding_model: str | None = model_field("embedding")`. The platform resolves it before
    each call: read it with `ctx.model(config.embedding_model, "embedding")`."""
    from pydantic import Field
    return Field(default, description=description or f"A {kind} model declared on the platform",
                 json_schema_extra={"x-model": kind})


class ServiceError(Exception):
    """Raise from a handler to return a structured error."""

    def __init__(self, message: str, code: str = "service_error", retryable: bool = False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.usage: list[dict] | None = None  # model calls made before the failure (sync services)

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "retryable": self.retryable}


class Cancelled(Exception):
    """Raised by ctx.check_cancelled() when the job was cancelled."""


# --------------------------------------------------------------------------- jobs


@dataclass
class Job:
    id: str
    loop: asyncio.AbstractEventLoop
    status: str = "queued"
    progress: float | None = None
    message: str | None = None
    outputs: dict | None = None
    error: dict | None = None
    usage: list[dict] = field(default_factory=list)  # model calls reported with ctx.usage
    events: list[dict] = field(default_factory=list)
    cancel_flag: threading.Event = field(default_factory=threading.Event)
    task: asyncio.Task | None = None
    finished_at: float | None = None
    _changed: asyncio.Event = field(default_factory=asyncio.Event)

    # Must run on the event loop thread.
    def _push(self, event: str, data: dict) -> None:
        if self.status in TERMINAL and event not in TERMINAL_EVENTS:
            return
        self.events.append({"id": len(self.events) + 1, "event": event, "data": data})
        if event == "progress":
            self.progress = data.get("progress", self.progress)
            self.message = data.get("message", self.message)
        self._changed.set()
        self._changed = asyncio.Event()

    def push(self, event: str, data: dict) -> None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            self._push(event, data)
        else:
            self.loop.call_soon_threadsafe(self._push, event, data)

    def finish(self, status: str, *, outputs: dict | None = None, error: dict | None = None) -> None:
        if self.status in TERMINAL:
            return
        self.status = status
        self.outputs = outputs
        self.error = error
        self.finished_at = time.time()
        extra = {"usage": list(self.usage)} if self.usage else {}
        if status == "succeeded":
            self.progress = 1.0
            self._push("result", {"outputs": outputs, **extra})
        elif status == "failed":
            self._push("error", {"error": error, **extra})
        else:
            self._push("cancelled", {})

    def snapshot(self) -> dict:
        return {
            "job_id": self.id,
            "status": self.status,
            "progress": self.progress,
            "message": self.message,
            "outputs": self.outputs,
            "error": self.error,
            "usage": list(self.usage),
        }


TERMINAL_EVENTS = {"result", "error", "cancelled"}


def _on_loop(loop: asyncio.AbstractEventLoop) -> bool:
    try:
        return asyncio.get_running_loop() is loop
    except RuntimeError:
        return False


class Context:
    """Passed to handlers. Safe to use from worker threads."""

    def __init__(self, payload: dict, job: Job | None):
        self.run_id: str | None = payload.get("run_id")
        self.node_id: str | None = payload.get("node_id")
        self.attempt: int = payload.get("attempt", 1)
        self.artifacts: dict = payload.get("artifacts") or {}
        #: Declared models named in the config (x-model fields), resolved by the platform:
        #: name -> {kind, protocol, base_url, model, api_key, dims, query_prefix, document_prefix}.
        self.models: dict = payload.get("models") or {}
        #: Agent tools (a config field marked x-services): {url, token, list: [{name, service,
        #: description, input_schema}]}. Call one with POST url, Bearer token, {tool, inputs}.
        self.tools: dict = payload.get("tools") or {}
        self.raw: dict = payload
        self._job = job
        self._usage: list[dict] = job.usage if job else []

    @property
    def job_id(self) -> str | None:
        return self._job.id if self._job else None

    @property
    def cancelled(self) -> bool:
        return bool(self._job and self._job.cancel_flag.is_set())

    def check_cancelled(self) -> None:
        if self.cancelled:
            raise Cancelled()

    def model(self, name: str | None, kind: str | None = None) -> dict:
        """The declared model `name` (from a config field marked x-model)."""
        if not name:
            raise ServiceError(f"no {kind or ''} model chosen: pick one in the node config".replace("  ", " "), "no_model")
        m = self.models.get(name)
        if m is None:
            raise ServiceError(f"model {name!r} is not declared on the platform (Models page)", "unknown_model")
        if kind and m.get("kind") != kind:
            raise ServiceError(f"model {name!r} is a {m.get('kind')} model, not {kind}", "wrong_model_kind")
        return m

    def progress(self, progress: float, message: str | None = None) -> None:
        if self._job:
            self._job.push("progress", {"progress": max(0.0, min(1.0, float(progress))), "message": message})

    def emit(self, data: Any) -> None:
        """Send a chunk of streamed output (stream mode)."""
        if self._job:
            self._job.push("data", {"data": _jsonable(data)})

    def usage(self, model: str, input_tokens: int = 0, output_tokens: int = 0, *, cache_read_tokens: int = 0,
              cache_write_tokens: int = 0, declared: str | None = None, cost_usd: float | None = None) -> None:
        """Report one model call, so the platform counts its tokens and cost.

        `model`: the model id that ran; `declared`: the declared model's name when the call used one
        (ctx.model(...)["name"]), so the platform prices it with that model's prices.
        `input_tokens` counts uncached input only; prompt-cache reads and writes go apart.
        `cost_usd`: only if you know the real cost (the platform prices the others).
        """
        entry = {"model": model, "declared": declared, "input_tokens": int(input_tokens or 0),
                 "output_tokens": int(output_tokens or 0), "cache_read_tokens": int(cache_read_tokens or 0),
                 "cache_write_tokens": int(cache_write_tokens or 0), "cost_usd": cost_usd}
        if self._job:
            # On the job's event loop, in order with the event: the final result lists every call.
            self._job.push("usage", {"usage": entry})
            if _on_loop(self._job.loop):
                self._job.usage.append(entry)
            else:
                self._job.loop.call_soon_threadsafe(self._job.usage.append, entry)
        else:
            self._usage.append(entry)

    def log(self, message: str, level: str = "info") -> None:
        if self._job:
            self._job.push("log", {"level": level, "message": message})

    # -- files ------------------------------------------------------------------
    def read_artifact(self, artifact: Artifact | dict) -> bytes:
        """Download an input file (blocking: use aread_artifact in coroutine handlers)."""
        return _art.read(artifact)

    async def aread_artifact(self, artifact: Artifact | dict) -> bytes:
        return await _art.aread(artifact)

    def write_artifact(self, data: bytes, filename: str, content_type: str | None = None) -> Artifact:
        """Upload an output file and return its reference, to put in the outputs."""
        return _art.write(self.artifacts, data, filename, content_type)

    async def awrite_artifact(self, data: bytes, filename: str, content_type: str | None = None) -> Artifact:
        return await _art.awrite(self.artifacts, data, filename, content_type)


def _jsonable(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", by_alias=True)
    return value


# ------------------------------------------------------------------------ service


SchemaLike = type[BaseModel] | dict | None


def _schema_of(spec: SchemaLike) -> dict:
    if spec is None:
        return {"type": "object", "properties": {}}
    if isinstance(spec, dict):
        return spec
    return spec.model_json_schema()


class Service:
    def __init__(
        self,
        *,
        name: str,
        version: str,
        mode: Mode = "sync",
        inputs: SchemaLike = None,
        outputs: SchemaLike = None,
        config: SchemaLike = None,
        emits: SchemaLike = None,
        title: str | None = None,
        description: str | None = None,
        tags: list[str] | None = None,
        token: str | None = None,
        max_jobs: int = 1000,
    ):
        if not NAME_RE.match(name):
            raise ValueError(f"invalid service name {name!r}")
        if mode not in ("sync", "async", "stream"):
            raise ValueError(f"invalid mode {mode!r}")
        self.name, self.version, self.mode = name, version, mode
        self.inputs, self.outputs, self.config = inputs, outputs, config
        if emits is not None and mode != "stream":
            raise ValueError("emits= is for stream services (what ctx.emit sends)")
        self.emits = emits
        self.title, self.description, self.tags = title, description, tags or []
        self.token = token
        self.max_jobs = max_jobs
        self.jobs: OrderedDict[str, Job] = OrderedDict()
        self._handler: Callable | None = None
        self._app: FastAPI | None = None

    # -- manifest ---------------------------------------------------------------
    def manifest(self) -> dict:
        m = {
            "contract_version": CONTRACT_VERSION,
            "name": self.name,
            "version": self.version,
            "title": self.title or self.name,
            "description": self.description or "",
            "mode": self.mode,
            "input_schema": _schema_of(self.inputs),
            "output_schema": _schema_of(self.outputs),
            "tags": self.tags,
        }
        if self.config is not None:
            m["config_schema"] = _schema_of(self.config)
        if self.emits is not None:
            m["stream_schema"] = _schema_of(self.emits)
        return m

    def handler(self, fn: Callable) -> Callable:
        self._handler = fn
        return fn

    # -- validation -------------------------------------------------------------
    @staticmethod
    def _parse(spec: SchemaLike, data: Any, what: str) -> Any:
        data = data if data is not None else {}
        if isinstance(spec, type) and issubclass(spec, BaseModel):
            try:
                return spec.model_validate(data)
            except ValidationError as e:
                raise ServiceError(f"invalid {what}: {e.errors(include_url=False)}", code=f"invalid_{what}")
        if isinstance(spec, dict):
            import jsonschema

            try:
                jsonschema.validate(data, spec)
            except jsonschema.ValidationError as e:
                raise ServiceError(f"invalid {what}: {e.message}", code=f"invalid_{what}")
        return data

    def _dump_outputs(self, result: Any) -> dict:
        if result is None:
            result = {}
        result = _jsonable(result)
        parsed = self._parse(self.outputs, result, "outputs")
        return _jsonable(parsed)

    async def _call(self, inputs: Any, config: Any, ctx: Context) -> dict:
        assert self._handler is not None, "no handler registered: use @service.handler"
        if inspect.iscoroutinefunction(self._handler):
            result = await self._handler(inputs, config, ctx)
        else:
            result = await asyncio.to_thread(self._handler, inputs, config, ctx)
        return self._dump_outputs(result)

    # -- jobs -------------------------------------------------------------------
    def _register(self, job: Job) -> None:
        self.jobs[job.id] = job
        while len(self.jobs) > self.max_jobs:
            # evict the oldest finished job
            for jid, j in self.jobs.items():
                if j.status in TERMINAL:
                    del self.jobs[jid]
                    break
            else:
                break

    async def _run_job(self, job: Job, inputs: Any, config: Any, ctx: Context) -> None:
        job.status = "running"
        job._push("progress", {"progress": 0.0, "message": "started"})
        try:
            outputs = await self._call(inputs, config, ctx)
            if job.cancel_flag.is_set():
                job.finish("cancelled")
            else:
                job.finish("succeeded", outputs=outputs)
        except (Cancelled, asyncio.CancelledError):
            job.finish("cancelled")
        except ServiceError as e:
            job.finish("failed", error=e.to_dict())
        except Exception as e:  # noqa: BLE001
            job.finish("failed", error={"code": "internal_error", "message": repr(e), "retryable": True})

    def _get_job(self, job_id: str) -> Job:
        job = self.jobs.get(job_id)
        if not job:
            raise HTTPException(404, detail={"code": "job_not_found", "message": job_id})
        return job

    # -- app --------------------------------------------------------------------
    @property
    def app(self) -> FastAPI:
        if self._app is None:
            self._app = self._build_app()
        return self._app

    def _build_app(self) -> FastAPI:
        app = FastAPI(title=self.title or self.name, version=self.version)

        async def auth(request: Request) -> None:
            if self.token and request.headers.get("authorization") != f"Bearer {self.token}":
                raise HTTPException(401, detail={"code": "unauthorized", "message": "bad token"})

        @app.exception_handler(ServiceError)
        async def _service_error(_: Request, exc: ServiceError):
            status = 400 if exc.code.startswith("invalid_") else 500
            body = {"status": "failed", "error": exc.to_dict()}
            if exc.usage:
                body["usage"] = exc.usage
            return JSONResponse(body, status_code=status)

        @app.get("/health")
        async def health():
            return {"status": "ok"}

        @app.get("/describe", dependencies=[Depends(auth)])
        async def describe():
            return self.manifest()

        @app.post("/invoke", dependencies=[Depends(auth)])
        async def invoke(body: dict):
            inputs = self._parse(self.inputs, body.get("inputs"), "inputs")
            config = self._parse(self.config, body.get("config"), "config")
            if self.mode == "sync":
                ctx = Context(body.get("context") or {}, None)
                try:
                    outputs = await self._call(inputs, config, ctx)
                except ServiceError as e:
                    e.usage = ctx._usage or None
                    raise
                except Exception as e:  # noqa: BLE001
                    err = ServiceError(repr(e), code="internal_error", retryable=True)
                    err.usage = ctx._usage or None
                    raise err
                result = {"status": "succeeded", "outputs": outputs}
                if ctx._usage:
                    result["usage"] = ctx._usage
                return result
            job = Job(id=uuid.uuid4().hex, loop=asyncio.get_running_loop())
            ctx = Context(body.get("context") or {}, job)
            self._register(job)
            job.task = asyncio.create_task(self._run_job(job, inputs, config, ctx))
            return JSONResponse({"status": "queued", "job_id": job.id}, status_code=202)

        @app.get("/jobs/{job_id}", dependencies=[Depends(auth)])
        async def get_job(job_id: str):
            return self._get_job(job_id).snapshot()

        @app.post("/jobs/{job_id}/cancel", dependencies=[Depends(auth)])
        async def cancel_job(job_id: str):
            job = self._get_job(job_id)
            if job.status not in TERMINAL:
                job.cancel_flag.set()
                # coroutine handlers are interrupted; thread handlers must poll ctx.cancelled
                if job.task and inspect.iscoroutinefunction(self._handler):
                    job.task.cancel()
                job.finish("cancelled")
            return job.snapshot()

        @app.get("/jobs/{job_id}/stream", dependencies=[Depends(auth)])
        async def stream_job(job_id: str, request: Request):
            job = self._get_job(job_id)
            last = request.headers.get("last-event-id")
            cursor = int(last) if last and last.isdigit() else 0
            if request.query_params.get("from", "").isdigit():
                cursor = int(request.query_params["from"])

            async def gen():
                nonlocal cursor
                while True:
                    waiter = job._changed
                    while cursor < len(job.events):
                        ev = job.events[cursor]
                        cursor += 1
                        yield f"id: {ev['id']}\nevent: {ev['event']}\ndata: {json.dumps(ev['data'])}\n\n"
                        if ev["event"] in TERMINAL_EVENTS:
                            return
                    if await request.is_disconnected():
                        return
                    try:
                        await asyncio.wait_for(waiter.wait(), timeout=15)
                    except asyncio.TimeoutError:
                        yield ": keep-alive\n\n"

            return StreamingResponse(gen(), media_type="text/event-stream",
                                     headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

        return app
