"""What the platform adds around a service call: file URLs in, file checks out.

Shared by the test console now and by the workflow engine (step 3).
"""
from __future__ import annotations

from typing import Any

from .contract import find_artifacts, map_artifacts
from .storage import StorageError, get_storage


class InvalidArtifact(Exception):
    pass


async def prepare(inputs: dict, run_id: str, node_id: str) -> tuple[dict, dict]:
    """Return (inputs, context.artifacts).

    Every input artifact must exist in our bucket; it gets a pre-signed GET `url` (and its
    size/content type when missing). The service may upload outputs with `upload`.
    """
    st = get_storage()
    refs = find_artifacts(inputs)
    if st is None:
        if refs:
            raise InvalidArtifact("file storage is not configured on this platform")
        return inputs, {}

    known: dict[str, dict] = {}
    for ref in refs:
        try:
            key = st.key_of(ref)
            info = await st.head(key)
        except StorageError as e:
            raise InvalidArtifact(str(e)) from e
        if info is None:
            raise InvalidArtifact(f"file not found: {ref['$artifact']}")
        known[ref["$artifact"]] = {"size": info.size, "content_type": info.content_type, "url": st.presign_get(key)}

    def enrich(ref: dict) -> dict:
        extra = known[ref["$artifact"]]
        return {**ref, "size": ref.get("size") or extra["size"],
                "content_type": ref.get("content_type") or extra["content_type"], "url": extra["url"]}

    try:
        await st.ensure_bucket()
    except StorageError as e:
        raise InvalidArtifact(str(e)) from e
    prefix = st.run_prefix(run_id, node_id)
    return map_artifacts(inputs, enrich), {"bucket": st.bucket, "prefix": prefix, "upload": st.presign_upload(prefix)}


async def content_identity(inputs: Any) -> Any:
    """Inputs with each file reference replaced by what identifies its content (fingerprint and
    size), so the same bytes stored twice (uploaded again, say) count as the same input."""
    st = get_storage()
    refs = find_artifacts(inputs)
    if st is None or not refs:
        return inputs
    ids: dict[str, dict] = {}
    for ref in refs:
        try:
            info = await st.head(st.key_of(ref))
        except StorageError:
            info = None
        ids[ref["$artifact"]] = ({"$content": info.etag, "size": info.size} if info and info.etag
                                 else {"$artifact": ref["$artifact"]})
    return map_artifacts(inputs, lambda ref: ids[ref["$artifact"]])


def strip_urls(data: Any) -> Any:
    """Pre-signed URLs are per call: never keep them in stored data."""
    return map_artifacts(data, lambda ref: {k: v for k, v in ref.items() if k != "url"})


async def check_outputs(outputs: dict | None, inputs: dict, prefix: str | None) -> list[str]:
    """Warnings for output files that do not exist or were not written by this call."""
    st = get_storage()
    if not outputs or st is None:
        return []
    passed_through = {r["$artifact"] for r in find_artifacts(inputs)}
    warnings = []
    for ref in find_artifacts(outputs):
        try:
            key = st.key_of(ref)
        except StorageError as e:
            warnings.append(str(e))
            continue
        if ref["$artifact"] not in passed_through and prefix and not key.startswith(prefix):
            warnings.append(f"{ref['$artifact']} was not written under this call's prefix {prefix}")
        try:
            if await st.head(key) is None:
                warnings.append(f"output file not found: {ref['$artifact']}")
        except StorageError as e:
            warnings.append(str(e))
    return warnings
