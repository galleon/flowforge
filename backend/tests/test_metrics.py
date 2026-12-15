"""Overview page: metrics over runs (days in the viewer's time zone, groups, Claude equivalent) and layouts."""
import uuid
from datetime import datetime, timezone

from app import db
from app.models import Run
from app.usage import summarize

from .conftest import login


def at(s: str) -> datetime:
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


def calls(model, inp, out, cost):
    return summarize([{"model": model, "declared": None, "input_tokens": inp, "output_tokens": out,
                       "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": cost}])


async def seed(api, h):
    a = (await api.post("/api/workflows", headers=h, json={"name": "alpha", "title": "Alpha"})).json()["id"]
    b = (await api.post("/api/workflows", headers=h, json={"name": "beta", "title": "Beta"})).json()["id"]
    runs = [  # workflow, created (UTC), status, seconds, usage
        (a, "2026-12-01T10:00", "succeeded", 10, {"model": "gemma4", "calls": (1000, 500, None)}),
        (a, "2026-12-02T23:30", "failed", 4, {"model": "claude-opus-5-5", "calls": (100, 10, 0.0006)}),  # Dec 3 in Paris
        (b, "2026-12-02T12:00", "succeeded", 20, None),
        (b, "2026-11-30T12:00", "succeeded", 5, None),  # the previous period
        (a, "2026-12-05T12:00", "succeeded", 5, None),  # after the window
    ]
    async with db.SessionLocal() as s:
        for wid, created, status, secs, u in runs:
            t = at(created)
            s.add(Run(workflow_id=uuid.UUID(wid), version=1, status=status, created_at=t, started_at=t,
                      finished_at=datetime.fromtimestamp(t.timestamp() + secs, timezone.utc),
                      usage=calls(u["model"], *u["calls"]) if u else None))
        await s.commit()
    return a, b


def window(**kw):
    return {"start": "2026-12-01", "end": "2026-12-03", "tz": "Europe/Paris", **kw}


async def test_totals_days_groups_and_claude_equivalent(api):
    h = await login(api)
    a, _ = await seed(api, h)
    q = lambda **kw: api.post("/api/metrics/query", headers=h, json=window(**kw))  # noqa: E731

    r = (await q(metrics=["runs", "success_rate", "avg_duration_s", "tokens", "cost_usd", "claude_equiv_usd",
                          "savings_usd"], compare=True)).json()
    t = r["totals"]
    assert t["runs"] == 3 and abs(t["success_rate"] - 2 / 3) < 1e-6 and abs(t["avg_duration_s"] - 34 / 3) < 1e-6
    assert t["tokens"] == 1610 and t["cost_usd"] == 0.0006
    # Reference Claude Sonnet 5.5, $2 in / $10 out per MTok: gemma4's tokens too.
    equiv = (1000 * 2 + 500 * 10 + 100 * 2 + 10 * 10) / 1e6
    assert abs(t["claude_equiv_usd"] - equiv) < 1e-9 and abs(t["savings_usd"] - (equiv - 0.0006)) < 1e-9
    assert r["previous"]["runs"] == 1 and r["unpriced_calls"] == 1

    # Days are the viewer's: 23:30 UTC on Dec 2 is Dec 3 in Paris.
    r = (await q(metrics=["runs"], by_day=True)).json()
    assert r["days"] == ["2026-12-01", "2026-12-02", "2026-12-03"]
    assert {row["day"]: row["values"]["runs"] for row in r["rows"]} == {"2026-12-01": 1, "2026-12-02": 1, "2026-12-03": 1}

    r = (await q(metrics=["tokens", "cost_usd"], group_by="model")).json()
    assert [(g["key"], g["totals"]["tokens"]) for g in r["groups"]] == [("gemma4", 1500), ("claude-opus-5-5", 110)]

    r = (await q(metrics=["runs"], group_by="workflow", limit=1)).json()
    assert [(g["label"], g["totals"]["runs"]) for g in r["groups"]] == [("Alpha", 2), ("Other", 1)]

    r = (await q(metrics=["runs"], workflow_id=a, reference_model="claude-haiku-5-5")).json()
    assert r["totals"]["runs"] == 2

    for bad in ({"metrics": ["runs"], "group_by": "model"}, {"metrics": ["nope"]}, {"metrics": ["runs"], "tz": "Mars/Base"},
                {"metrics": ["runs"], "reference_model": "gpt-9"}, {"metrics": ["runs"], "end": "2025-01-01"}):
        assert (await q(**bad)).status_code == 422, bad

    cat = (await api.get("/api/metrics/catalog", headers=h)).json()
    runs = next(m for m in cat["metrics"] if m["key"] == "runs")
    assert "model" not in runs["groups"] and "status" in runs["groups"]
    assert any(m["key"] == "claude-sonnet-5-5" for m in cat["reference_models"])


async def test_dashboard_layout_per_user(api):
    h = await login(api)
    d = (await api.get("/api/dashboard", headers=h)).json()
    assert d["is_default"] and any(w["type"] == "table" for w in d["widgets"])
    mine = {"settings": {"days": 7, "reference_model": "claude-haiku-5-5"},
            "widgets": [{"id": "x", "type": "chart", "metric": "tokens", "group_by": "model", "form": "line", "width": 2}]}
    assert (await api.put("/api/dashboard", headers=h, json=mine)).status_code == 200
    d = (await api.get("/api/dashboard", headers=h)).json()
    assert not d["is_default"] and d["settings"]["days"] == 7 and d["widgets"][0]["form"] == "line"
    for bad in ([{"id": "x", "type": "chart", "metric": "runs", "group_by": "model"}],
                [{"id": "x", "type": "table", "metrics": ["runs"]}],
                [{"id": "x", "type": "stat", "metric": "runs"}, {"id": "x", "type": "stat", "metric": "tokens"}]):
        assert (await api.put("/api/dashboard", headers=h, json={"widgets": bad})).status_code == 422, bad
    assert (await api.delete("/api/dashboard", headers=h)).json()["is_default"]
    assert (await api.get("/api/dashboard", headers=h)).json()["is_default"]
