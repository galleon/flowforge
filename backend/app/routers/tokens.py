"""Your personal API tokens: create (shown once), list, revoke."""
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import api_tokens
from ..db import get_db
from ..deps import current_user
from ..models import ApiToken, User

router = APIRouter(prefix="/me/tokens", tags=["auth"])


class TokenIn(BaseModel):
    name: str = Field(min_length=1, max_length=100, description="What it is for, e.g. Claude Code on my laptop")
    expires_in_days: int | None = Field(None, ge=1, le=3650, description="Empty: never expires")


class TokenInfo(BaseModel):
    id: uuid.UUID
    name: str
    prefix: str
    created_at: datetime
    last_used_at: datetime | None
    expires_at: datetime | None


class TokenCreated(TokenInfo):
    token: str = Field(description="The token: shown only now")


def _info(t: ApiToken) -> dict:
    return dict(id=t.id, name=t.name, prefix=t.prefix, created_at=t.created_at, last_used_at=t.last_used_at,
                expires_at=t.expires_at)


@router.get("", response_model=list[TokenInfo])
async def list_tokens(db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    rows = (await db.execute(select(ApiToken).where(ApiToken.user_id == user.id).order_by(ApiToken.created_at))).scalars()
    return [TokenInfo(**_info(t)) for t in rows]


@router.post("", response_model=TokenCreated, status_code=201)
async def create_token(body: TokenIn, db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    token, digest = api_tokens.new_token()
    t = ApiToken(user_id=user.id, name=body.name.strip(), token_hash=digest, prefix=token[:10],
                 created_at=datetime.now(timezone.utc),
                 expires_at=datetime.now(timezone.utc) + timedelta(days=body.expires_in_days) if body.expires_in_days else None)
    db.add(t)
    await db.commit()
    return TokenCreated(**_info(t), token=token)


@router.delete("/{token_id}", status_code=204)
async def delete_token(token_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    t = await db.get(ApiToken, token_id)
    if t is None or t.user_id != user.id:
        raise HTTPException(404, "token not found")
    await db.delete(t)
    await db.commit()
