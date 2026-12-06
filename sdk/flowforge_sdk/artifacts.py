"""Files in service inputs and outputs.

Declare a file field with the `Artifact` type:

    class In(BaseModel):
        document: Artifact

    class Out(BaseModel):
        archive: Artifact

Read an input with `ctx.read_artifact(inputs.document)` (bytes) and produce an output with
`ctx.write_artifact(data, filename="out.gz", content_type="application/gzip")`. Both have async
twins (`aread_artifact`, `awrite_artifact`) for coroutine handlers.

The platform gives each input file a pre-signed download `url`, and each call a pre-signed
upload policy restricted to its own prefix (context.artifacts). Storage is any S3-compatible
service; the SDK only needs HTTP.
"""
from __future__ import annotations

import mimetypes
import re

import httpx
from pydantic import BaseModel, ConfigDict, Field


class Artifact(BaseModel):
    """Reference to a file held by the platform."""

    model_config = ConfigDict(
        populate_by_name=True,
        serialize_by_alias=True,
        json_schema_extra={"format": "artifact"},
        title="Artifact",
    )

    ref: str = Field(alias="$artifact", description="s3://bucket/key")
    filename: str | None = None
    content_type: str | None = None
    size: int | None = None
    url: str | None = Field(None, description="Pre-signed download URL, set by the platform on inputs")


class ArtifactError(Exception):
    pass


def _ref(value: Artifact | dict) -> dict:
    return value.model_dump(by_alias=True) if isinstance(value, Artifact) else value


def _download_url(value: Artifact | dict) -> str:
    url = _ref(value).get("url")
    if not url:
        raise ArtifactError("this artifact has no download URL: was it passed in by the platform?")
    return url


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name.rsplit("/", 1)[-1]).strip("._") or "file"


def _upload_request(artifacts: dict, data: bytes, filename: str, content_type: str | None) -> tuple[dict, Artifact]:
    upload = (artifacts or {}).get("upload")
    if not upload:
        raise ArtifactError("no upload policy in the call context: is file storage enabled on the platform?")
    name = _safe(filename)
    ctype = content_type or mimetypes.guess_type(name)[0] or "application/octet-stream"
    key = upload["prefix"] + name
    fields = {**upload["fields"], "key": key, "Content-Type": ctype}
    bucket = artifacts.get("bucket")
    art = Artifact(ref=f"s3://{bucket}/{key}", filename=name, content_type=ctype, size=len(data))
    return {"url": upload["url"], "data": fields, "files": {"file": (name, data, ctype)}}, art


def _check(resp: httpx.Response, what: str) -> None:
    if resp.status_code >= 300:
        raise ArtifactError(f"{what} failed: HTTP {resp.status_code} {resp.text[:200]}")


def read(value: Artifact | dict, timeout: float = 300) -> bytes:
    r = httpx.get(_download_url(value), timeout=timeout, follow_redirects=True)
    _check(r, "download")
    return r.content


async def aread(value: Artifact | dict, timeout: float = 300) -> bytes:
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as c:
        r = await c.get(_download_url(value))
    _check(r, "download")
    return r.content


def write(artifacts: dict, data: bytes, filename: str, content_type: str | None = None, timeout: float = 300) -> Artifact:
    req, art = _upload_request(artifacts, data, filename, content_type)
    _check(httpx.post(timeout=timeout, **req), "upload")
    return art


async def awrite(artifacts: dict, data: bytes, filename: str, content_type: str | None = None, timeout: float = 300) -> Artifact:
    req, art = _upload_request(artifacts, data, filename, content_type)
    async with httpx.AsyncClient(timeout=timeout) as c:
        r = await c.post(**req)
    _check(r, "upload")
    return art

