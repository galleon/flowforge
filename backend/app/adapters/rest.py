"""Adapter for plain HTTP APIs: one service per operation, usually imported from an OpenAPI document.

The adapter turns the node's inputs into a request (path, query and header parameters, a JSON,
form or multipart body) and the response into outputs (the JSON object itself, or wrapped under
a key; text; or a file stored as an artifact).
"""
from __future__ import annotations

import mimetypes
import re
from typing import Any, Literal
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field, HttpUrl, field_validator

from ..config import get_settings
from .base import Adapter, AdapterError, InvokeResult, register
from .http import make_client

ARTIFACT_KEY = "$artifact"


class RestParam(BaseModel):
    name: str = Field(description="Parameter name in the request")
    location: Literal["path", "query", "header"] = Field("query", alias="in")
    input: str | None = Field(None, description="Input property holding the value (defaults to name)")

    model_config = {"populate_by_name": True, "serialize_by_alias": True}

    @property
    def key(self) -> str:
        return self.input or self.name


class RestAuth(BaseModel):
    type: Literal["none", "bearer", "header", "query"] = "none"
    name: str | None = Field(None, description="Header or query parameter name (header/query types)")
    config_field: str | None = Field(None, description="Config field (a secret) holding the key; the service token otherwise")


class RestConfig(BaseModel):
    base_url: HttpUrl = Field(description="Root URL of the API, e.g. https://api.example.com/v1")
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"] = "GET"
    path: str = Field("/", description="Path template, e.g. /books/{id}")
    params: list[RestParam] = Field(default_factory=list)
    body: Literal["none", "json", "form", "multipart"] = "none"
    body_input: str | None = Field(None, description="Input property holding the whole body")
    body_fields: list[str] = Field(default_factory=list, description="Input properties sent as body fields")
    file_fields: list[str] = Field(default_factory=list, description="multipart: fields that are files (artifacts)")
    output: Literal["json", "text", "file", "none"] = "json"
    output_key: str | None = Field(None, description="Wrap the response under this output (else it must be an object)")
    headers: dict[str, str] = Field(default_factory=dict, description="Fixed headers")
    auth: RestAuth = Field(default_factory=RestAuth)
    timeout_s: float | None = Field(None, gt=0)

    @field_validator("path")
    @classmethod
    def _path(cls, v: str) -> str:
        if not v.startswith("/"):
            raise ValueError("path must start with /")
        return v


def error_message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        text = resp.text.strip()
        return f"HTTP {resp.status_code}" + (f": {text[:300]}" if text else "")
    if isinstance(body, dict):
        for k in ("detail", "message", "error", "title", "error_description"):
            v = body.get(k)
            if isinstance(v, dict):
                v = v.get("message") or v
            if v:
                return f"HTTP {resp.status_code}: {v if isinstance(v, str) else str(v)[:300]}"
    return f"HTTP {resp.status_code}: {str(body)[:300]}"


def _filename(resp: httpx.Response, path: str, ctype: str) -> str:
    cd = resp.headers.get("content-disposition", "")
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', cd)
    if m:
        return m.group(1)
    last = path.rstrip("/").rsplit("/", 1)[-1]
    if "." in last and "{" not in last:
        return last
    return "response" + (mimetypes.guess_extension(ctype) or ".bin")


@register
class RestAdapter(Adapter):
    kind = "rest"
    config_model = RestConfig

    def _secret(self, config: dict) -> str | None:
        a = self.config.auth
        return (config.get(a.config_field) if a.config_field else None) or self.target.auth_token

    def _client(self) -> httpx.AsyncClient:
        t = self.config.timeout_s or get_settings().service_timeout_s
        return make_client(str(self.config.base_url).rstrip("/"), headers=dict(self.config.headers), timeout=t)

    async def describe(self) -> dict:
        if not self.target.manifest:
            raise AdapterError("a REST service needs a manifest (import it from an OpenAPI document)", code="no_manifest")
        return self.target.manifest

    async def health(self) -> bool:
        """Reachable: any HTTP answer from the API root counts (REST APIs have no common health route)."""
        try:
            async with make_client(str(self.config.base_url).rstrip("/"), timeout=5) as c:
                await c.request("HEAD", "/")
            return True
        except httpx.HTTPError:
            return False

    async def _download(self, client: httpx.AsyncClient, ref: dict) -> tuple[str, bytes, str]:
        url = ref.get("url")
        if not url:
            raise AdapterError(f"file input without a download URL: {ref.get(ARTIFACT_KEY)}", code="invalid_artifact")
        r = await client.get(url, follow_redirects=True)
        if r.status_code >= 300:
            raise AdapterError(f"cannot read input file: HTTP {r.status_code}", code="artifact_unreadable", retryable=True)
        name = ref.get("filename") or ref.get(ARTIFACT_KEY, "file").rsplit("/", 1)[-1]
        return name, r.content, ref.get("content_type") or "application/octet-stream"

    async def _upload(self, client: httpx.AsyncClient, artifacts: dict, data: bytes, filename: str, ctype: str) -> dict:
        upload = (artifacts or {}).get("upload")
        if not upload:
            raise AdapterError("this response is a file but file storage is not enabled", code="no_storage")
        name = re.sub(r"[^A-Za-z0-9._-]+", "_", filename).strip("._") or "file"
        key = upload["prefix"] + name
        r = await client.post(upload["url"], data={**upload["fields"], "key": key, "Content-Type": ctype},
                              files={"file": (name, data, ctype)})
        if r.status_code >= 300:
            raise AdapterError(f"cannot store the response file: HTTP {r.status_code}", code="artifact_upload", retryable=True)
        return {ARTIFACT_KEY: f"s3://{artifacts.get('bucket')}/{key}", "filename": name, "content_type": ctype, "size": len(data)}

    async def invoke(self, inputs: dict, config: dict, context: dict) -> InvokeResult:
        c = self.config
        path = c.path
        query: dict[str, Any] = {}
        headers: dict[str, str] = {}
        for p in c.params:
            v = inputs.get(p.key)
            if v is None:
                if p.location == "path":
                    raise AdapterError(f"missing path parameter '{p.name}'", code="invalid_inputs")
                continue
            if p.location == "path":
                path = path.replace("{" + p.name + "}", quote(str(v), safe=""))
            elif p.location == "query":
                query[p.name] = [_scalar(x) for x in v] if isinstance(v, list) else _scalar(v)
            else:
                headers[p.name] = str(_scalar(v))

        secret = self._secret(config)
        if c.auth.type != "none" and secret:
            if c.auth.type == "bearer":
                headers["Authorization"] = f"Bearer {secret}"
            elif c.auth.type == "header":
                headers[c.auth.name or "X-API-Key"] = secret
            else:
                query[c.auth.name or "api_key"] = secret

        try:
            async with self._client() as client, make_client("", timeout=300) as files_client:
                kw: dict[str, Any] = {}
                if c.body != "none":
                    body = inputs.get(c.body_input) if c.body_input else {k: inputs[k] for k in c.body_fields if k in inputs}
                    if c.body == "json":
                        if body is not None:
                            kw["json"] = body
                    elif c.body == "form":
                        kw["data"] = {k: _scalar(v) for k, v in (body or {}).items() if v is not None}
                    else:  # multipart
                        files, data = {}, {}
                        for k, v in (body or {}).items():
                            if k in c.file_fields and isinstance(v, dict) and ARTIFACT_KEY in v:
                                files[k] = await self._download(files_client, v)
                            elif v is not None:
                                data[k] = _scalar(v)
                        kw["data"], kw["files"] = data, files or None
                resp = await client.request(c.method, path, params=query, headers=headers, **kw)
                if resp.status_code >= 400:
                    raise AdapterError(error_message(resp), code=f"http_{resp.status_code}", status=resp.status_code,
                                       retryable=resp.status_code >= 500 or resp.status_code in (408, 429))
                return InvokeResult(status="succeeded", outputs=await self._outputs(files_client, resp, context))
        except httpx.TimeoutException as e:
            raise AdapterError(f"timeout calling {c.method} {path}", code="timeout", retryable=True) from e
        except httpx.HTTPError as e:
            raise AdapterError(f"cannot reach the API: {e}", code="unreachable", retryable=True) from e

    async def _outputs(self, client: httpx.AsyncClient, resp: httpx.Response, context: dict) -> dict:
        c = self.config
        ctype = resp.headers.get("content-type", "").split(";")[0].strip().lower()
        if c.output == "none" or resp.status_code == 204:
            return {}
        if c.output == "file":
            name = _filename(resp, c.path, ctype or "application/octet-stream")
            art = await self._upload(client, context.get("artifacts") or {}, resp.content,
                                     name, ctype or "application/octet-stream")
            return {c.output_key or "file": art}
        if c.output == "text":
            return {c.output_key or "text": resp.text}
        if not resp.content:
            return {c.output_key: None} if c.output_key else {}
        try:
            value = resp.json()
        except ValueError as e:
            raise AdapterError(f"expected JSON, got {ctype or 'no content type'}: {resp.text[:200]}", code="bad_response") from e
        if c.output_key:
            return {c.output_key: value}
        if not isinstance(value, dict):
            return {"result": value}
        return value


def _scalar(v: Any) -> Any:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (dict, list)):
        import json

        return json.dumps(v)
    return v
