"""Model registry API: everyone reads, admins declare."""
import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import model_registry
from ..db import get_db
from ..deps import current_user, require
from ..models import AIModel, Role, User
from ..security import encrypt_secret

router = APIRouter(prefix="/models", tags=["models"])


class Prices(BaseModel):
    """USD per million tokens. Empty cache prices are charged as input."""
    input: float | None = Field(None, ge=0)
    output: float | None = Field(None, ge=0)
    cache_read: float | None = Field(None, ge=0)
    cache_write: float | None = Field(None, ge=0)


class ModelIn(BaseModel):
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$", description="How workflows refer to it, e.g. gemma4")
    kind: Literal["chat", "embedding"]
    protocol: Literal["openai", "voyage"] = Field("openai", description="openai: any OpenAI-compatible server "
                                                  "(NIM, vLLM, TEI, Ollama…); voyage: Voyage AI")
    base_url: str = Field("", max_length=500, description="e.g. http://gemma4:8000/v1 (empty for Voyage AI)")
    model: str = Field(min_length=1, max_length=200, description="Model id at the endpoint")
    description: str = ""
    api_key: str | None = Field(None, description="Set to change, empty string to remove")
    query_prefix: str = ""
    document_prefix: str = ""
    prices: Prices | None = Field(None, description="To price its calls in runs; none: tokens are counted, not priced")


class ModelOut(BaseModel):
    id: uuid.UUID
    name: str
    kind: str
    protocol: str
    base_url: str
    model: str
    description: str
    has_api_key: bool
    dims: int | None
    query_prefix: str
    document_prefix: str
    prices: Prices | None
    last_health: str | None
    last_error: str | None
    last_checked_at: datetime | None


def out(m: AIModel) -> ModelOut:
    return ModelOut(id=m.id, name=m.name, kind=m.kind, protocol=m.protocol, base_url=m.base_url, model=m.model,
                    description=m.description or "", has_api_key=bool(m.api_key_enc), dims=m.dims,
                    query_prefix=m.query_prefix or "", document_prefix=m.document_prefix or "", prices=m.prices,
                    last_health=m.last_health, last_error=m.last_error, last_checked_at=m.last_checked_at)


def _apply(m: AIModel, body: ModelIn) -> None:
    if body.protocol == "openai" and not body.base_url.strip():
        raise HTTPException(422, "base_url is required for an OpenAI-compatible server")
    changed = (m.base_url, m.model, m.protocol) != (body.base_url, body.model, body.protocol)
    for f in ("name", "kind", "protocol", "base_url", "model", "description", "query_prefix", "document_prefix"):
        setattr(m, f, getattr(body, f))
    p = body.prices.model_dump() if body.prices else {}
    m.prices = p if any(v is not None for v in p.values()) else None
    if body.api_key is not None:
        m.api_key_enc = encrypt_secret(body.api_key) if body.api_key else None
    if changed:
        m.dims = None  # learnt again on the next check


@router.get("", response_model=list[ModelOut])
async def list_models(db: AsyncSession = Depends(get_db), _: User = Depends(current_user)):
    return [out(m) for m in (await db.execute(select(AIModel).order_by(AIModel.kind, AIModel.name))).scalars()]


async def _get(db: AsyncSession, model_id: uuid.UUID) -> AIModel:
    m = await db.get(AIModel, model_id)
    if m is None:
        raise HTTPException(404, "model not found")
    return m


async def _unique(db: AsyncSession, name: str, own: uuid.UUID | None = None) -> None:
    other = (await db.execute(select(AIModel).where(AIModel.name == name))).scalar_one_or_none()
    if other and other.id != own:
        raise HTTPException(409, f"a model named {name!r} exists")


@router.post("", response_model=ModelOut, status_code=201)
async def create_model(body: ModelIn, db: AsyncSession = Depends(get_db), _: User = Depends(require(Role.admin))):
    await _unique(db, body.name)
    m = AIModel()
    _apply(m, body)
    db.add(m)
    await db.commit()
    return out(await model_registry.check(m.id))


@router.put("/{model_id}", response_model=ModelOut)
async def update_model(model_id: uuid.UUID, body: ModelIn, db: AsyncSession = Depends(get_db),
                       _: User = Depends(require(Role.admin))):
    m = await _get(db, model_id)
    await _unique(db, body.name, m.id)
    _apply(m, body)
    await db.commit()
    return out(await model_registry.check(m.id))


@router.post("/{model_id}/check", response_model=ModelOut)
async def check_model(model_id: uuid.UUID, db: AsyncSession = Depends(get_db), _: User = Depends(current_user)):
    await _get(db, model_id)
    return out(await model_registry.check(model_id))


@router.delete("/{model_id}", status_code=204)
async def delete_model(model_id: uuid.UUID, db: AsyncSession = Depends(get_db), _: User = Depends(require(Role.admin))):
    await db.delete(await _get(db, model_id))
    await db.commit()
