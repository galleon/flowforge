"""Platform metrics for the Overview page: runs, durations, tokens and costs, by day and by group.

Everything is computed from the runs of the window (their status, times and `usage` summary),
in Python: one query, no SQL dialect specifics (Postgres and SQLite alike), and cheap at the
scale of a workflow platform. The window is a range of whole days in the viewer's time zone.

"Claude equivalent" prices every model call's tokens at the list prices of one Claude model
(the reference), whatever model actually ran: what the same work would have cost on Claude.
Savings are that minus the actual cost. Tokenizers differ between models, so it is an estimate.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import usage as usage_mod
from .models import Instance, Run, Workflow

MAX_DAYS = 366
OTHER = "__other__"
TERMINAL = ("succeeded", "failed", "cancelled")
DEFAULT_REFERENCE = "claude-sonnet-5-5"


@dataclass
class Acc:
    """What a set of runs (or of one model's calls) adds up to; every metric derives from it."""
    runs: int = 0
    succeeded: int = 0
    failed: int = 0
    cancelled: int = 0
    dur_sum: float = 0.0
    dur_n: int = 0
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0
    unpriced_calls: int = 0
    equiv_usd: float = 0.0

    def merge(self, o: "Acc") -> None:
        for f in self.__dataclass_fields__:
            setattr(self, f, getattr(self, f) + getattr(o, f))


def _ratio(a: float, b: float) -> float | None:
    return a / b if b else None


@dataclass(frozen=True)
class Metric:
    key: str
    label: str
    unit: str  # count | ratio | seconds | tokens | usd
    description: str
    value: Callable[[Acc], float | None]
    additive: bool = True  # sums across days and groups (stackable)
    per_model: bool = False  # can be split by model
    higher_is_better: bool | None = True


METRICS: dict[str, Metric] = {m.key: m for m in [
    Metric("runs", "Runs", "count", "Runs started in the period", lambda a: a.runs, higher_is_better=None),
    Metric("runs_succeeded", "Succeeded runs", "count", "Runs that succeeded", lambda a: a.succeeded),
    Metric("runs_failed", "Failed runs", "count", "Runs that failed", lambda a: a.failed, higher_is_better=False),
    Metric("success_rate", "Success rate", "ratio", "Succeeded among finished runs",
           lambda a: _ratio(a.succeeded, a.succeeded + a.failed + a.cancelled), additive=False),
    Metric("avg_duration_s", "Average duration", "seconds", "Mean time from start to end of finished runs",
           lambda a: _ratio(a.dur_sum, a.dur_n), additive=False, higher_is_better=False),
    Metric("model_calls", "Model calls", "count", "Calls to chat and embedding models",
           lambda a: a.calls, per_model=True, higher_is_better=None),
    Metric("tokens", "Tokens", "tokens", "Input, output and prompt-cache tokens of all model calls",
           lambda a: a.input_tokens + a.output_tokens + a.cache_read_tokens + a.cache_write_tokens,
           per_model=True, higher_is_better=None),
    Metric("input_tokens", "Input tokens", "tokens", "Uncached input tokens",
           lambda a: a.input_tokens, per_model=True, higher_is_better=None),
    Metric("output_tokens", "Output tokens", "tokens", "Output tokens",
           lambda a: a.output_tokens, per_model=True, higher_is_better=None),
    Metric("cost_usd", "Cost", "usd", "Cost of the priced model calls (prices on the Models page, Claude list prices)",
           lambda a: a.cost_usd, per_model=True, higher_is_better=False),
    Metric("claude_equiv_usd", "Claude equivalent", "usd",
           "The same tokens at the reference Claude model's list prices (an estimate: tokenizers differ)",
           lambda a: a.equiv_usd, per_model=True, higher_is_better=None),
    Metric("savings_usd", "Savings vs Claude", "usd", "Claude equivalent minus the actual cost",
           lambda a: a.equiv_usd - a.cost_usd, per_model=True),
]}

GROUPS = {
    "workflow": "Workflow",
    "instance": "Instance",
    "status": "Status",
    "trigger": "Trigger",
    "model": "Model",
}


def catalog() -> dict:
    return {
        "metrics": [{"key": m.key, "label": m.label, "unit": m.unit, "description": m.description,
                     "additive": m.additive, "per_model": m.per_model, "higher_is_better": m.higher_is_better,
                     "groups": [g for g in GROUPS if check_group([m.key], g) is None]}
                    for m in METRICS.values()],
        "groups": [{"key": k, "label": v} for k, v in GROUPS.items()],
        "reference_models": [{"key": k, "prices": dict(zip(usage_mod.PRICE_FIELDS, v))}
                             for k, v in usage_mod.CLAUDE_PRICES.items()],
        "default_reference": DEFAULT_REFERENCE,
        "prices_as_of": usage_mod.PRICES_AS_OF,
        "max_days": MAX_DAYS,
    }


def check_group(metrics: list[str], group_by: str | None) -> str | None:
    """Why this combination can't be computed, or None."""
    unknown = [m for m in metrics if m not in METRICS]
    if unknown:
        return f"unknown metric(s): {', '.join(unknown)}"
    if group_by is None:
        return None
    if group_by not in GROUPS:
        return f"unknown group: {group_by}"
    if group_by == "model":
        bad = [m for m in metrics if not METRICS[m].per_model]
        if bad:
            return f"not split by model: {', '.join(bad)} (only token and cost metrics are)"
    if group_by == "status" and "success_rate" in metrics:
        return "the success rate can't be split by status"
    return None


# ------------------------------------------------------------------------------ query
@dataclass
class Window:
    start: date
    end: date  # inclusive
    tz: ZoneInfo

    @property
    def days(self) -> list[date]:
        return [self.start + timedelta(d) for d in range((self.end - self.start).days + 1)]

    def bounds(self) -> tuple[datetime, datetime]:
        lo = datetime.combine(self.start, time(), self.tz).astimezone(timezone.utc)
        hi = datetime.combine(self.end + timedelta(1), time(), self.tz).astimezone(timezone.utc)
        return lo, hi

    def previous(self) -> "Window":
        n = (self.end - self.start).days + 1
        return Window(self.start - timedelta(n), self.start - timedelta(1), self.tz)


def make_window(start: date, end: date, tz: str | None) -> Window:
    try:
        zone = ZoneInfo(tz or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError(f"unknown time zone: {tz}") from None
    if end < start:
        raise ValueError("end is before start")
    if (end - start).days + 1 > MAX_DAYS:
        raise ValueError(f"at most {MAX_DAYS} days")
    return Window(start, end, zone)


def _aware(d: datetime | None) -> datetime | None:
    if d is None:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)  # SQLite returns naive UTC


def _equiv_rates(reference: str) -> tuple[float, float, float, float]:
    if reference not in usage_mod.CLAUDE_PRICES:
        raise ValueError(f"unknown reference model: {reference}")
    return usage_mod.CLAUDE_PRICES[reference]


def _model_accs(u: dict | None, rates) -> dict[str, Acc]:
    """A run's usage summary, per model (declared name or model id)."""
    out = {}
    for m in (u or {}).get("by_model") or []:
        a = Acc(calls=m.get("calls", 0), input_tokens=m.get("input_tokens", 0), output_tokens=m.get("output_tokens", 0),
                cache_read_tokens=m.get("cache_read_tokens", 0), cache_write_tokens=m.get("cache_write_tokens", 0),
                cost_usd=m.get("cost_usd") or 0.0, unpriced_calls=m.get("calls", 0) if m.get("unpriced") else 0)
        a.equiv_usd = (a.input_tokens * rates[0] + a.output_tokens * rates[1] + a.cache_read_tokens * rates[2]
                       + a.cache_write_tokens * rates[3]) / 1_000_000
        out[str(m.get("model") or "unknown")] = a
    return out


def _run_acc(r, models: dict[str, Acc]) -> Acc:
    a = Acc(runs=1, succeeded=r.status == "succeeded", failed=r.status == "failed", cancelled=r.status == "cancelled")
    start, end = _aware(r.started_at), _aware(r.finished_at)
    if r.status in TERMINAL and start and end:
        a.dur_sum, a.dur_n = max(0.0, (end - start).total_seconds()), 1
    for m in models.values():
        for f in ("calls", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "cost_usd",
                  "unpriced_calls", "equiv_usd"):
            setattr(a, f, getattr(a, f) + getattr(m, f))
    return a


async def _runs(db: AsyncSession, w: Window, workflow_id: uuid.UUID | None, visible=None):
    lo, hi = w.bounds()
    q = select(Run.id, Run.workflow_id, Run.instance_id, Run.status, Run.trigger, Run.created_at, Run.started_at,
               Run.finished_at, Run.usage).where(Run.created_at >= lo, Run.created_at < hi)
    if workflow_id:
        q = q.where(Run.workflow_id == workflow_id)
    if visible is not None:  # the runs the asking user sees (access.run_clause)
        q = q.where(visible)
    return (await db.execute(q)).all()


async def _labels(db: AsyncSession, group_by: str | None) -> dict[str, str]:
    if group_by == "workflow":
        return {str(i): t or n for i, n, t in (await db.execute(select(Workflow.id, Workflow.name, Workflow.title))).all()}
    if group_by == "instance":
        rows = (await db.execute(select(Instance.id, Instance.name, Workflow.title)
                                 .join(Workflow, Workflow.id == Instance.workflow_id))).all()
        return {str(i): f"{t} · {n}" for i, n, t in rows}
    return {}


def _keys(r, group_by: str | None, models: dict[str, Acc]) -> list[tuple[str | None, Acc | None]]:
    """The groups a run counts in: (key, the share of it that counts there, None for all of it)."""
    if group_by is None:
        return [(None, None)]
    if group_by == "model":
        return list(models.items())
    if group_by == "workflow":
        return [(str(r.workflow_id), None)]
    if group_by == "instance":
        return [(str(r.instance_id) if r.instance_id else "__none__", None)]
    if group_by == "status":
        return [(r.status, None)]
    return [(r.trigger or "manual", None)]


async def query(db: AsyncSession, *, metrics: list[str], group_by: str | None, by_day: bool, window: Window,
                workflow_id: uuid.UUID | None = None, reference: str = DEFAULT_REFERENCE, limit: int = 6,
                compare: bool = False, visible=None) -> dict:
    rates = _equiv_rates(reference)
    cells: dict[tuple[str | None, date | None], Acc] = {}
    group_totals: dict[str | None, Acc] = {}
    total = Acc()
    for r in await _runs(db, window, workflow_id, visible):
        models = _model_accs(r.usage, rates)
        run = _run_acc(r, models)
        total.merge(run)
        day = _aware(r.created_at).astimezone(window.tz).date() if by_day else None
        for key, share in _keys(r, group_by, models):
            part = share if share is not None else run
            cells.setdefault((key, day), Acc()).merge(part)
            group_totals.setdefault(key, Acc()).merge(part)

    # The biggest groups by the first metric; the rest fold into "Other".
    first = METRICS[metrics[0]]
    ranked = sorted(group_totals, key=lambda k: -(first.value(group_totals[k]) or 0))
    keep = set(ranked[:limit]) if group_by else {None}
    if group_by and len(ranked) > limit:
        folded: dict[tuple[str | None, date | None], Acc] = {}
        for (key, day), a in cells.items():
            folded.setdefault((key if key in keep else OTHER, day), Acc()).merge(a)
        cells = folded
        other = Acc()
        for k in ranked[limit:]:
            other.merge(group_totals[k])
        group_totals = {k: group_totals[k] for k in ranked[:limit]} | {OTHER: other}
        ranked = ranked[:limit] + [OTHER]

    labels = await _labels(db, group_by)
    labels |= {OTHER: "Other", "__none__": "No instance"}

    def values(a: Acc) -> dict[str, float | None]:
        return {m: _round(METRICS[m].value(a)) for m in metrics}

    rows = [{"group": key, "day": day.isoformat() if day else None, "values": values(a)}
            for (key, day), a in sorted(cells.items(), key=lambda kv: (str(kv[0][0]), kv[0][1] or date.min))]
    out = {
        "start": window.start.isoformat(), "end": window.end.isoformat(),
        "days": [d.isoformat() for d in window.days] if by_day else None,
        "groups": [{"key": k, "label": labels.get(k, k), "totals": values(group_totals[k])} for k in ranked]
        if group_by else None,
        "rows": rows,
        "totals": values(total),
        "unpriced_calls": total.unpriced_calls,
        "reference_model": reference,
    }
    if compare:
        prev = Acc()
        pw = window.previous()
        for r in await _runs(db, pw, workflow_id, visible):
            prev.merge(_run_acc(r, _model_accs(r.usage, rates)))
        out["previous"] = values(prev)
        out["previous_window"] = {"start": pw.start.isoformat(), "end": pw.end.isoformat()}
    return out


def _round(v: float | None) -> float | None:
    if v is None:
        return None
    return round(v, 10) if isinstance(v, float) else v


# ------------------------------------------------------------------------- dashboards
DEFAULT_DASHBOARD = {
    "settings": {"days": 30, "reference_model": DEFAULT_REFERENCE},
    "widgets": [
        {"id": "runs", "type": "stat", "metric": "runs", "width": 1},
        {"id": "success", "type": "stat", "metric": "success_rate", "width": 1},
        {"id": "tokens", "type": "stat", "metric": "tokens", "width": 1},
        {"id": "savings", "type": "stat", "metric": "savings_usd", "width": 1},
        {"id": "tokens-day", "type": "chart", "metric": "tokens", "group_by": "model", "form": "columns", "width": 2},
        {"id": "equiv-day", "type": "chart", "metric": "claude_equiv_usd", "group_by": "workflow", "form": "columns",
         "width": 2},
        {"id": "workflows", "type": "table", "group_by": "workflow", "width": 4,
         "metrics": ["runs", "success_rate", "avg_duration_s", "tokens", "cost_usd", "claude_equiv_usd"]},
        {"id": "runs-day", "type": "chart", "metric": "runs", "group_by": "status", "form": "columns", "width": 2},
        {"id": "duration-day", "type": "chart", "metric": "avg_duration_s", "group_by": "workflow", "form": "line",
         "width": 2},
    ],
}
