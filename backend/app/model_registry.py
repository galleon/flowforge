"""Model registry: checks declared models and resolves them for the services that use them.

A service config field marked {"x-model": "chat" | "embedding"} holds the name of a declared
model. Before a call, the worker resolves the names into `context.models` (endpoint, model id,
key, vector size, prefixes): the service never needs its own model or key.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select

from . import db
from .adapters.http import make_client
from .models import AIModel
from .security import decrypt_secret

log = logging.getLogger("flowforge.models")
MODEL_FIELD = "x-model"
VOYAGE_URL = "https://api.voyageai.com/v1"
CHECK_INTERVAL_S = float(os.environ.get("FLOWFORGE_MODEL_CHECK_INTERVAL_S", "60"))


def model_fields(config_schema: dict | None) -> dict[str, str]:
    """Config fields that name a model: field -> kind."""
    props = (config_schema or {}).get("properties") or {}
    out = {}
    for name, p in props.items():
        alts = [p] + list(p.get("anyOf") or []) + list(p.get("oneOf") or [])
        kind = next((a.get(MODEL_FIELD) for a in alts if isinstance(a, dict) and a.get(MODEL_FIELD)), None)
        if kind:
            out[name] = kind
    return out


def _key(m: AIModel) -> str | None:
    return decrypt_secret(m.api_key_enc) if m.api_key_enc else None


def describe(m: AIModel, with_key: bool) -> dict:
    d = {"name": m.name, "kind": m.kind, "protocol": m.protocol, "base_url": m.base_url, "model": m.model,
         "dims": m.dims, "query_prefix": m.query_prefix or "", "document_prefix": m.document_prefix or ""}
    if with_key:
        d["api_key"] = _key(m)
    return d


async def resolve(config_schema: dict | None, config: dict, *, with_keys: bool = True) -> dict[str, dict]:
    """The declared models named in this config: name -> description (with key)."""
    names = {config.get(f) for f in model_fields(config_schema)} - {None, ""}
    if not names:
        return {}
    async with db.SessionLocal() as s:
        rows = (await s.execute(select(AIModel).where(AIModel.name.in_(names)))).scalars().all()
    return {m.name: describe(m, with_keys) for m in rows}


async def all_models() -> dict[str, AIModel]:
    async with db.SessionLocal() as s:
        return {m.name: m for m in (await s.execute(select(AIModel))).scalars().all()}


# ------------------------------------------------------------------------------ checks
async def probe(m: AIModel) -> tuple[str, str | None, int | None]:
    """(health, error, dims) of a model endpoint."""
    key = _key(m)
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    base = m.base_url.rstrip("/") if m.protocol == "openai" else (m.base_url or VOYAGE_URL).rstrip("/")
    try:
        async with make_client(base, headers=headers, timeout=20) as c:
            if m.protocol == "openai":
                r = await c.get("/models")
                if r.status_code >= 400:
                    return "down", f"GET /models: HTTP {r.status_code}", m.dims
                served = [x.get("id") for x in (r.json().get("data") or [])]
                if m.model not in served:
                    return "down", f"model {m.model!r} not served here (serves: {', '.join(map(str, served)) or 'none'})", m.dims
            if m.kind == "embedding" and (m.dims is None or m.protocol == "voyage"):
                body: dict[str, Any] = {"model": m.model, "input": ["ping"]}
                if m.protocol == "voyage":
                    body["input_type"] = "query"
                r = await c.post("/embeddings", json=body)
                if r.status_code >= 400:
                    return "down", f"POST /embeddings: HTTP {r.status_code}: {r.text[:200]}", m.dims
                return "ok", None, len(r.json()["data"][0]["embedding"])
            return "ok", None, m.dims
    except Exception as e:  # noqa: BLE001
        return "down", f"unreachable: {e}", m.dims


async def check(model_id) -> AIModel | None:
    async with db.SessionLocal() as s:
        m = await s.get(AIModel, model_id)
        if m is None:
            return None
        health, error, dims = await probe(m)
        m.last_health, m.last_error, m.dims = health, error, dims
        m.last_checked_at = datetime.now(timezone.utc)
        await s.commit()
        await s.refresh(m)
        return m


async def monitor() -> None:
    """Check every declared model regularly (API process)."""
    while True:
        try:
            for m in (await all_models()).values():
                await check(m.id)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("model checks failed")
        await asyncio.sleep(CHECK_INTERVAL_S)
