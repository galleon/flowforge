"""Large values out of the engine's history.

Temporal stores every activity's arguments and result in the run's history, at most ~2 MB per
value. The workflow keeps every node's outputs in its context and hands that context to the next
node, so a long converted document or a big tool answer would fail the run.

So when a node's outputs are larger than a budget, the largest values in them (strings first,
then lists and objects) are stored as JSON in the file store, and replaced by a reference:

    {"$value": "s3://<bucket>/runs/<run_id>/values/<sha256>.json", "size": 123456,
     "type": "string", "preview": "the first characters..."}

The structure around them stays, so conditions and loops (evaluated by the workflow) still see
the small fields. Activities load the references back before mapping a node's inputs, so services,
templates and the run's outputs see the real values; the engine's history and the node rows
(what the run view shows) keep the references.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
from collections import OrderedDict
from typing import Any

from .config import get_settings
from .contract import is_artifact_ref
from .storage import StorageError, get_storage

VALUE_KEY = "$value"
MIN_SPILL = 1024  # smaller values stay where they are: a reference is ~250 bytes
PREVIEW = 160
log = logging.getLogger("flowforge.values")


class LargeValueError(Exception):
    """A value cannot be moved or loaded."""


def is_value_ref(v: Any) -> bool:
    return isinstance(v, dict) and isinstance(v.get(VALUE_KEY), str)


def encode(v: Any) -> bytes:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"), default=str).encode()


def size_of(v: Any) -> int:
    return len(encode(v))


def budget_bytes(kb: float | None = None) -> int:
    return int((kb if kb is not None else get_settings().inline_value_kb) * 1024)


def _preview(v: Any) -> str:
    if isinstance(v, str):
        return v[:PREVIEW]
    if isinstance(v, list):
        return f"{len(v)} items"
    return f"{len(v)} fields: " + ", ".join(list(v)[:8])


def _candidates(v: Any, path: tuple = ()) -> list[tuple[tuple, Any]]:
    """Every sub-value that could be moved (not the root, not references), with its path."""
    out = []
    if isinstance(v, dict):
        if is_value_ref(v) or is_artifact_ref(v):
            return out
        items = v.items()
    elif isinstance(v, list):
        items = enumerate(v)
    else:
        return out
    for k, child in items:
        p = (*path, k)
        if isinstance(child, (str, list, dict)) and not (is_value_ref(child) or is_artifact_ref(child)):
            out.append((p, child))
        out.extend(_candidates(child, p))
    return out


def _get(v: Any, path: tuple) -> Any:
    for k in path:
        v = v[k]
    return v


def _set(v: Any, path: tuple, new: Any) -> None:
    for k in path[:-1]:
        v = v[k]
    v[path[-1]] = new


async def _store(value: Any, data: bytes, run_id: str) -> dict:
    st = get_storage()
    digest = hashlib.sha256(data).hexdigest()
    key = f"runs/{run_id}/values/{digest}.json"
    try:
        if await st.head(key) is None:
            await st.put(io.BytesIO(data), key, "application/json")
    except StorageError as e:
        raise LargeValueError(f"could not store a large value: {e}") from e
    kind = "string" if isinstance(value, str) else "array" if isinstance(value, list) else "object"
    return {VALUE_KEY: st.ref(key)["$artifact"], "size": len(data), "type": kind, "preview": _preview(value)}


async def spill(value: Any, run_id: str, budget: int | None = None) -> Any:
    """`value`, with its largest parts moved to the file store until it fits in `budget` bytes.

    Returns the value unchanged when it fits (or when there is no file store: then the engine's
    own limit applies)."""
    budget = budget_bytes() if budget is None else budget
    total = size_of(value)
    if total <= budget or get_storage() is None:
        return value
    if not isinstance(value, (dict, list)):
        return await _store(value, encode(value), run_id) if isinstance(value, str) else value
    value = json.loads(encode(value))  # a private copy, safe to edit in place
    # Strings first (the bulk, usually, and moving them keeps the structure), largest first;
    # then lists and objects. A parent is sized before its children, so once it moved, its
    # children are gone with it.
    cands = sorted(_candidates(value), key=lambda pc: (not isinstance(pc[1], str), -size_of(pc[1])))
    moved: list[tuple] = []
    for path, _ in cands:
        if total <= budget:
            break
        if any(path[:len(m)] == m for m in moved):
            continue
        current = _get(value, path)
        if is_value_ref(current):
            continue
        data = encode(current)
        if len(data) < MIN_SPILL:
            continue
        ref = await _store(current, data, run_id)
        _set(value, path, ref)
        moved.append(path)
        total -= len(data) - size_of(ref)
    return value


class _Cache:
    """Loaded values, by key (they never change: the key is their digest), up to a size."""

    def __init__(self, max_bytes: int = 128 * 1024 * 1024):
        self.items: OrderedDict[str, tuple[int, Any]] = OrderedDict()
        self.bytes, self.max = 0, max_bytes

    def get(self, key: str) -> Any:
        hit = self.items.get(key)
        if hit is None:
            return None
        self.items.move_to_end(key)
        return hit

    def put(self, key: str, n: int, value: Any) -> None:
        if n > self.max // 4:
            return
        self.items[key] = (n, value)
        self.bytes += n
        while self.bytes > self.max:
            _, (m, _) = self.items.popitem(last=False)
            self.bytes -= m


_cache = _Cache()


def key_of(ref: dict) -> str:
    """The object key of a value reference; only values stored by runs."""
    st = get_storage()
    if st is None:
        raise LargeValueError("a large value was stored, but file storage is not configured")
    try:
        key = st.key_of({"$artifact": ref[VALUE_KEY]})
    except StorageError as e:
        raise LargeValueError(str(e)) from e
    parts = key.split("/")
    if len(parts) != 4 or parts[0] != "runs" or parts[2] != "values" or not parts[3].endswith(".json"):
        raise LargeValueError(f"not a stored value: {ref[VALUE_KEY]!r}")
    return key


async def load(ref: dict) -> Any:
    key = key_of(ref)
    hit = _cache.get(key)
    if hit is not None:
        return hit[1]
    try:
        body, info = await get_storage().open(key)
        data = body.read()
    except StorageError as e:
        raise LargeValueError(f"large value not found: {ref[VALUE_KEY]} ({e})") from e
    value = json.loads(data)
    _cache.put(key, len(data), value)
    return value


async def resolve(value: Any) -> Any:
    """`value` with every reference replaced by what it stands for (references inside included)."""
    if is_value_ref(value):
        return await resolve(await load(value))
    if isinstance(value, dict):
        if is_artifact_ref(value):
            return value
        return {k: await resolve(v) for k, v in value.items()}
    if isinstance(value, list):
        return [await resolve(v) for v in value]
    return value


def has_refs(value: Any) -> bool:
    if is_value_ref(value):
        return True
    if isinstance(value, dict):
        return any(has_refs(v) for v in value.values())
    if isinstance(value, list):
        return any(has_refs(v) for v in value)
    return False


async def resolve_if_needed(value: Any) -> Any:
    return await resolve(value) if has_refs(value) else value
