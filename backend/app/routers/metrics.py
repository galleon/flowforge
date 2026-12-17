"""Overview page: platform metrics, and each user's own layout of widgets."""
import copy
import uuid
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from .. import access
from .. import metrics as mx
from ..db import get_db
from ..deps import current_user
from ..models import User

router = APIRouter(tags=["metrics"])


@router.get("/metrics/catalog")
async def get_catalog(_: User = Depends(current_user)) -> dict:
    """What can be shown: metrics (unit, how they split), groups, Claude reference models."""
    return mx.catalog()


class MetricsQuery(BaseModel):
    metrics: list[str] = Field(min_length=1, max_length=12)
    group_by: str | None = None
    by_day: bool = False
    start: date
    end: date
    tz: str = Field("UTC", max_length=64, description="IANA time zone the days are counted in")
    workflow_id: uuid.UUID | None = None
    reference_model: str = mx.DEFAULT_REFERENCE
    limit: int = Field(6, ge=1, le=50, description="Groups kept; the rest are folded into Other")
    compare: bool = Field(False, description="Also the totals of the previous period of the same length")


@router.post("/metrics/query")
async def run_query(q: MetricsQuery, db: AsyncSession = Depends(get_db), user: User = Depends(current_user)) -> dict:
    """Over the runs this user sees (access.py): every run for admins ("scope": "all"), else their own ("mine")."""
    if why := mx.check_group(q.metrics, q.group_by):
        raise HTTPException(422, why)
    try:
        window = mx.make_window(q.start, q.end, q.tz)
        everyone = access.sees_all(user)
        out = await mx.query(db, metrics=q.metrics, group_by=q.group_by, by_day=q.by_day, window=window,
                             workflow_id=q.workflow_id, reference=q.reference_model, limit=q.limit,
                             compare=q.compare, visible=None if everyone else await access.run_clause(db, user))
        return {**out, "scope": "all" if everyone else "mine"}
    except ValueError as e:
        raise HTTPException(422, str(e)) from None


class Widget(BaseModel):
    id: str = Field(min_length=1, max_length=40)
    type: Literal["stat", "chart", "table"]
    title: str | None = Field(None, max_length=100)
    metric: str | None = None
    metrics: list[str] | None = Field(None, max_length=8)
    group_by: str | None = None
    form: Literal["columns", "line"] | None = None
    width: int = Field(1, ge=1, le=4)

    @model_validator(mode="after")
    def _check(self):
        chosen = self.metrics if self.type == "table" else [self.metric] if self.metric else []
        if not chosen:
            raise ValueError(f"widget {self.id}: choose a metric")
        if self.type == "table" and not self.group_by:
            raise ValueError(f"widget {self.id}: a table needs a group")
        if self.type == "stat" and self.group_by:
            raise ValueError(f"widget {self.id}: a stat has no group")
        if why := mx.check_group(chosen, self.group_by):
            raise ValueError(f"widget {self.id}: {why}")
        return self


class Settings(BaseModel):
    days: int = Field(30, ge=1, le=mx.MAX_DAYS)
    reference_model: str = mx.DEFAULT_REFERENCE


class Dashboard(BaseModel):
    settings: Settings = Settings()
    widgets: list[Widget] = Field(max_length=40)
    is_default: bool = False


@router.get("/dashboard", response_model=Dashboard)
async def get_dashboard(user: User = Depends(current_user)):
    """The signed-in user's Overview layout (the default one until they change it)."""
    if user.dashboard:
        try:
            return Dashboard.model_validate(user.dashboard)
        except ValueError:
            pass  # a metric that no longer exists: back to the default
    return Dashboard.model_validate({**copy.deepcopy(mx.DEFAULT_DASHBOARD), "is_default": True})


@router.put("/dashboard", response_model=Dashboard)
async def put_dashboard(body: Dashboard, db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    if len({w.id for w in body.widgets}) != len(body.widgets):
        raise HTTPException(422, "widget ids must be unique")
    user = await db.merge(user)
    user.dashboard = body.model_dump(exclude={"is_default"})
    await db.commit()
    return body.model_copy(update={"is_default": False})


@router.delete("/dashboard", response_model=Dashboard)
async def reset_dashboard(db: AsyncSession = Depends(get_db), user: User = Depends(current_user)):
    user = await db.merge(user)
    user.dashboard = None
    await db.commit()
    return Dashboard.model_validate({**copy.deepcopy(mx.DEFAULT_DASHBOARD), "is_default": True})
