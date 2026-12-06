import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_db
from ..deps import require
from ..models import Role, User
from ..schemas import UserCreate, UserOut, UserUpdate
from ..security import hash_password

router = APIRouter(prefix="/users", tags=["users"], dependencies=[Depends(require(Role.admin))])


@router.get("", response_model=list[UserOut])
async def list_users(db: AsyncSession = Depends(get_db)):
    return (await db.execute(select(User).order_by(User.created_at))).scalars().all()


@router.post("", response_model=UserOut, status_code=201)
async def create_user(body: UserCreate, db: AsyncSession = Depends(get_db)):
    email = body.email.lower()
    if (await db.execute(select(User).where(User.email == email))).scalar_one_or_none():
        raise HTTPException(409, "email already registered")
    user = User(email=email, full_name=body.full_name, role=body.role, hashed_password=hash_password(body.password))
    db.add(user)
    await db.commit()
    return user


async def _get(db: AsyncSession, user_id: uuid.UUID) -> User:
    user = await db.get(User, user_id)
    if not user:
        raise HTTPException(404, "user not found")
    return user


async def _admins_left(db: AsyncSession, excluding: uuid.UUID) -> int:
    q = select(func.count()).select_from(User).where(User.role == Role.admin, User.is_active, User.id != excluding)
    return (await db.execute(q)).scalar_one()


@router.patch("/{user_id}", response_model=UserOut)
async def update_user(user_id: uuid.UUID, body: UserUpdate, db: AsyncSession = Depends(get_db)):
    user = await _get(db, user_id)
    demoting = (body.role and body.role != Role.admin) or body.is_active is False
    if user.role == Role.admin and demoting and await _admins_left(db, user.id) == 0:
        raise HTTPException(400, "cannot remove the last active admin")
    for field in ("full_name", "role", "is_active"):
        value = getattr(body, field)
        if value is not None:
            setattr(user, field, value)
    if body.password:
        user.hashed_password = hash_password(body.password)
    await db.commit()
    return user


@router.delete("/{user_id}", status_code=204)
async def delete_user(user_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    user = await _get(db, user_id)
    if user.role == Role.admin and await _admins_left(db, user.id) == 0:
        raise HTTPException(400, "cannot delete the last active admin")
    await db.delete(user)
    await db.commit()
