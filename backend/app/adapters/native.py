"""Adapter for services that implement the Flowforge HTTP protocol themselves (e.g. via the SDK)."""
from __future__ import annotations

import json
from collections.abc import AsyncIterator

import httpx
from pydantic import BaseModel, Field, HttpUrl

from ..config import get_settings
from .base import Adapter, AdapterError, InvokeResult, JobState, StreamEvent, register
from .http import make_client


class NativeConfig(BaseModel):
    base_url: HttpUrl = Field(description="Root URL of the service, e.g. http://text-stats:8000")
    timeout_s: float | None = Field(None, gt=0, description="HTTP timeout for invoke (defaults to platform setting)")


@register
class NativeAdapter(Adapter):
    kind = "native"
    config_model = NativeConfig

    def _client(self, timeout: float | None = None) -> httpx.AsyncClient:
        headers = {"Authorization": f"Bearer {self.target.auth_token}"} if self.target.auth_token else {}
        t = timeout or self.config.timeout_s or get_settings().service_timeout_s
        return make_client(str(self.config.base_url).rstrip("/"), headers=headers, timeout=t)

    @staticmethod
    def _error(resp: httpx.Response) -> AdapterError:
        usage = None
        try:
            body = resp.json()
            err = body.get("error") or body.get("detail") or {}
            if isinstance(err, str):
                err = {"message": err}
            usage = body.get("usage") if isinstance(body, dict) else None
        except ValueError:
            err = {"message": resp.text[:500]}
        return AdapterError(
            err.get("message") or f"HTTP {resp.status_code}",
            code=err.get("code") or f"http_{resp.status_code}",
            retryable=err.get("retryable", resp.status_code >= 500 or resp.status_code == 429),
            status=resp.status_code,
            usage=usage,
        )

    async def _request(self, method: str, path: str, **kw) -> httpx.Response:
        try:
            async with self._client(kw.pop("timeout", None)) as c:
                resp = await c.request(method, path, **kw)
        except httpx.TimeoutException as e:
            raise AdapterError(f"timeout calling {path}", code="timeout", retryable=True) from e
        except httpx.HTTPError as e:
            raise AdapterError(f"cannot reach service: {e}", code="unreachable", retryable=True) from e
        if resp.status_code >= 400:
            raise self._error(resp)
        return resp

    async def describe(self) -> dict:
        return (await self._request("GET", "/describe")).json()

    async def health(self) -> bool:
        try:
            await self._request("GET", "/health", timeout=5)
            return True
        except AdapterError:
            return False

    async def invoke(self, inputs: dict, config: dict, context: dict) -> InvokeResult:
        resp = await self._request("POST", "/invoke", json={"inputs": inputs, "config": config, "context": context})
        body = resp.json()
        if resp.status_code == 202 or body.get("job_id"):
            return InvokeResult(status="queued", job_id=body["job_id"])
        return InvokeResult(status="succeeded", outputs=body.get("outputs") or {}, usage=body.get("usage"))

    async def get_job(self, job_id: str) -> JobState:
        b = (await self._request("GET", f"/jobs/{job_id}")).json()
        return JobState(**{k: b.get(k) for k in ("job_id", "status", "progress", "message", "outputs", "error", "usage")})

    async def cancel(self, job_id: str) -> JobState:
        b = (await self._request("POST", f"/jobs/{job_id}/cancel")).json()
        return JobState(**{k: b.get(k) for k in ("job_id", "status", "progress", "message", "outputs", "error", "usage")})

    async def stream(self, job_id: str, last_event_id: int | None = None) -> AsyncIterator[StreamEvent]:
        headers = {"Last-Event-ID": str(last_event_id)} if last_event_id else {}
        timeout = httpx.Timeout(10.0, read=None)  # long-lived stream
        try:
            async with self._client() as c, c.stream("GET", f"/jobs/{job_id}/stream", headers=headers, timeout=timeout) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    raise self._error(resp)
                ev: dict = {}
                async for line in resp.aiter_lines():
                    if line == "":
                        if "event" in ev:
                            yield StreamEvent(
                                id=int(ev["id"]) if ev.get("id", "").isdigit() else None,
                                event=ev["event"],
                                data=json.loads(ev.get("data") or "{}"),
                            )
                        ev = {}
                        continue
                    if line.startswith(":"):
                        continue
                    k, _, v = line.partition(":")
                    ev[k] = v[1:] if v.startswith(" ") else v
        except httpx.HTTPError as e:
            raise AdapterError(f"stream interrupted: {e}", code="stream_interrupted", retryable=True) from e
