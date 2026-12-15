"""Personal API tokens (`ffk_…`): sign a user in from a script or an MCP client, without a
password and without expiring after 12 hours like a sign-in does. Whoever holds one acts as its
user, with that user's role; disabling the user or deleting the token stops it at once."""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import ApiToken, User

PREFIX = "ffk_"
TOUCH_EVERY = timedelta(minutes=5)  # how often last_used_at is written


def new_token() -> tuple[str, str]:
    token = PREFIX + secrets.token_urlsafe(32)
    return token, token_hash(token)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


async def user_for(db: AsyncSession, token: str) -> User | None:
    t = (await db.execute(select(ApiToken).where(ApiToken.token_hash == token_hash(token)))).scalar_one_or_none()
    if t is None:
        return None
    now = datetime.now(timezone.utc)
    expires = t.expires_at.replace(tzinfo=timezone.utc) if t.expires_at and t.expires_at.tzinfo is None else t.expires_at
    if expires is not None and expires <= now:
        return None
    if t.user is None or not t.user.is_active:
        return None
    last = t.last_used_at.replace(tzinfo=timezone.utc) if t.last_used_at and t.last_used_at.tzinfo is None else t.last_used_at
    if last is None or now - last > TOUCH_EVERY:
        t.last_used_at = now
        await db.commit()
    return t.user
