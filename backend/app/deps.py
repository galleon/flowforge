import uuid
from collections.abc import Callable

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from . import api_tokens
from .db import get_db
from .models import Role, User
from .security import decode_access_token

bearer = HTTPBearer(auto_error=False)

ROLE_RANK = {Role.viewer: 0, Role.editor: 1, Role.admin: 2}


async def current_user(
    creds: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: AsyncSession = Depends(get_db),
) -> User:
    unauthorized = HTTPException(status.HTTP_401_UNAUTHORIZED, "not authenticated", headers={"WWW-Authenticate": "Bearer"})
    if creds is None:
        raise unauthorized
    if creds.credentials.startswith(api_tokens.PREFIX):
        user = await api_tokens.user_for(db, creds.credentials)
        if user is None:
            raise unauthorized
        return user
    try:
        payload = decode_access_token(creds.credentials)
        user_id = uuid.UUID(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError):
        raise unauthorized
    user = await db.get(User, user_id)
    if user is None or not user.is_active:
        raise unauthorized
    return user


def require(role: Role) -> Callable:
    async def dep(user: User = Depends(current_user)) -> User:
        if ROLE_RANK[user.role] < ROLE_RANK[role]:
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"requires role {role.value}")
        return user

    return dep


def can_edit(user: User, owner_id: uuid.UUID | None) -> bool:
    return user.role == Role.admin or (user.role == Role.editor and owner_id == user.id)
