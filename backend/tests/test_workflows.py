import uuid

import jmespath
import pytest
from sqlalchemy import inspect

from app.workflow import Graph, ServiceInfo, compatible, infer, referenced_nodes, validate_graph

from .conftest import login
from .test_api import make_user



# ------------------------------------------------------------------ pure validation
STATS = ServiceInfo(
    ref="text-stats@1.0.0",
    input_schema={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    output_schema={"type": "object", "properties": {
        "words": {"type": "integer"},
        "top_words": {"type": "array", "items": {"type": "object", "properties": {"word": {"type": "string"}}}},
    }},
    config_schema={"type": "object", "properties": {"top_n": {"type": "integer"}, "api_key": {"type": "string", "x-secret": True}}},
)
COUNTER = ServiceInfo(
    ref="slow-counter@1.0.0",
    input_schema={"type": "object", "properties": {"count": {"type": "integer"}}},
    output_schema={"type": "object", "properties": {"total": {"type": "integer"}}},
    config_schema=None,
)
S1, S2 = uuid.uuid4(), uuid.uuid4()
SERVICES = {S1: STATS, S2: COUNTER}


def graph(**kw) -> Graph:
    base = {
        "params_schema": {"type": "object", "properties": {"text": {"type": "string"}, "n": {"type": "integer"}}},
        "nodes": [
            {"id": "stats", "service_id": str(S1), "inputs": {"text": "params.text"}},
            {"id": "count", "service_id": str(S2), "inputs": {"count": "nodes.stats.outputs.words"}},
        ],
        "edges": [{"source": "stats", "target": "count"}],
    }
    base.update(kw)
    return Graph.model_validate(base)


def msgs(issues, level=None):
    return [(i.node_id, i.field, i.message) for i in issues if level is None or i.level == level]


def test_valid_graph_has_no_issues():
    assert validate_graph(graph(), SERVICES) == []


def test_infer_types():
    ctx = {"type": "object", "properties": {"a": {"type": "array", "items": {"type": "object", "properties": {"b": {"type": "integer"}}}}}}
    assert infer(jmespath.compile("a[*].b").parsed, ctx) == {"type": "array", "items": {"type": "integer"}}
    assert infer(jmespath.compile("a[0].b").parsed, ctx) == {"type": "integer"}
    assert infer(jmespath.compile("length(a)").parsed, ctx) == {"type": "integer"}
    assert infer(jmespath.compile("a[].b").parsed, ctx) == {"type": "array", "items": {"type": "integer"}}
    assert compatible({"type": "integer"}, {"type": "number"})
    assert not compatible({"type": "string"}, {"type": "integer"})
    assert not compatible({"type": "array", "items": {"type": "string"}}, {"type": "array", "items": {"type": "integer"}})
    assert referenced_nodes(jmespath.compile("join(',', nodes.a.outputs.x[*].y)").parsed) == {"a"}


def test_required_input_and_upstream_rules():
    g = graph(edges=[])  # count reads stats without an edge
    g.nodes[0].inputs = {}
    issues = validate_graph(g, SERVICES)
    assert ("stats", "inputs.text", "required input 'text' is not mapped") in msgs(issues, "error")
    assert any("not upstream" in m for _, _, m in msgs(issues, "error"))


def test_type_mismatch_unknown_field_and_bad_expression():
    g = graph()
    g.nodes[1].inputs = {"count": "nodes.stats.outputs.top_words[*].word"}
    g.nodes[0].inputs = {"text": "params.text ||"}
    issues = validate_graph(g, SERVICES)
    assert any(f == "inputs.count" and "type mismatch" in m and "array<string>" in m for _, f, m in msgs(issues, "warning"))
    assert any(f == "inputs.text" and "invalid JMESPath" in m for _, f, m in msgs(issues, "error"))
    g.nodes[0].inputs = {"text": "nodes.nope.outputs.x"}
    assert any("unknown node 'nope'" in m for _, _, m in msgs(validate_graph(g, SERVICES), "error"))


def test_cycle_secret_and_config():
    g = graph(edges=[{"source": "stats", "target": "count"}, {"source": "count", "target": "stats"}])
    g.nodes[0].config = {"api_key": "x", "top_n": "three"}
    errors = msgs(validate_graph(g, SERVICES), "error")
    assert any(m.startswith("cycle:") for _, _, m in errors)
    assert any(f == "config.api_key" and "secret" in m for _, f, m in errors)
    assert any(f == "config.top_n" for _, f, _ in errors)


def test_missing_service():
    issues = validate_graph(graph(), {S1: STATS})
    assert any(n == "count" and "not registered" in m for n, _, m in msgs(issues, "error"))


# ------------------------------------------------------------------------- the API
async def setup(api):
    h = await login(api)
    stats = (await api.post("/api/services/import", headers=h, json={"base_url": "http://text-stats"})).json()
    counter = (await api.post("/api/services/import", headers=h, json={"base_url": "http://slow-counter"})).json()
    return h, stats["id"], counter["id"]


def api_graph(stats_id, counter_id, edges=True):
    return {
        "params_schema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
        "nodes": [
            {"id": "stats", "service_id": stats_id, "position": {"x": 0, "y": 0}, "inputs": {"text": "params.text"},
             "config": {"top_n": 2}},
            {"id": "count", "service_id": counter_id, "position": {"x": 300, "y": 0},
             "inputs": {"count": "nodes.stats.outputs.words"}},
        ],
        "edges": [{"source": "stats", "target": "count"}] if edges else [],
        "outputs": {"total": "nodes.count.outputs.total"},
    }


async def test_workflow_lifecycle(api):
    h, stats_id, counter_id = await setup(api)
    r = await api.post("/api/workflows", headers=h, json={"name": "demo", "title": "Demo"})
    assert r.status_code == 201, r.text
    wid = r.json()["id"]
    assert (await api.post("/api/workflows", headers=h, json={"name": "demo"})).status_code == 409

    # empty workflow cannot be published
    assert (await api.post(f"/api/workflows/{wid}/versions", headers=h, json={})).status_code == 422

    # a draft with errors saves, but cannot be published
    r = await api.put(f"/api/workflows/{wid}/draft", headers=h, json=api_graph(stats_id, counter_id, edges=False))
    assert r.status_code == 200, r.text
    assert any("not upstream" in i["message"] for i in r.json()["issues"])
    assert r.json()["draft"]["nodes"][0]["service"] == "text-stats@1.0.0"
    r = await api.post(f"/api/workflows/{wid}/versions", headers=h, json={"comment": "v1"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_workflow"

    # fixed draft publishes as v1
    r = await api.put(f"/api/workflows/{wid}/draft", headers=h, json=api_graph(stats_id, counter_id))
    assert r.json()["issues"] == [] and r.json()["draft_changed"] is True
    r = await api.post(f"/api/workflows/{wid}/versions", headers=h, json={"comment": "first"})
    assert r.status_code == 201, r.text
    assert (r.json()["version"], r.json()["created_by_email"]) == (1, "admin@test.io")
    assert (await api.post(f"/api/workflows/{wid}/versions", headers=h, json={})).status_code == 409

    # v2, then restore v1 into the draft
    g = api_graph(stats_id, counter_id)
    g["nodes"][0]["config"] = {"top_n": 5}
    await api.put(f"/api/workflows/{wid}/draft", headers=h, json=g)
    assert (await api.post(f"/api/workflows/{wid}/versions", headers=h, json={"comment": "more words"})).json()["version"] == 2
    versions = (await api.get(f"/api/workflows/{wid}/versions", headers=h)).json()
    assert [v["version"] for v in versions] == [2, 1]
    r = await api.post(f"/api/workflows/{wid}/versions/1/restore", headers=h)
    assert r.json()["draft"]["nodes"][0]["config"] == {"top_n": 2} and r.json()["draft_changed"] is True
    w = (await api.get(f"/api/workflows/{wid}", headers=h)).json()
    assert w["latest_version"] == 2 and w["draft"]["nodes"][0]["config"] == {"top_n": 2}
    v1 = (await api.get(f"/api/workflows/{wid}/versions/1", headers=h)).json()
    assert v1["graph"]["outputs"] == {"total": "nodes.count.outputs.total"}

    listing = (await api.get("/api/workflows", headers=h)).json()
    assert [(x["name"], x["latest_version"], x["node_count"]) for x in listing] == [("demo", 2, 2)]

    # services used by a workflow cannot be deleted
    r = await api.delete(f"/api/services/{stats_id}", headers=h)
    assert r.status_code == 409 and "demo" in r.json()["detail"]

    assert (await api.delete(f"/api/workflows/{wid}", headers=h)).status_code == 204
    assert (await api.delete(f"/api/services/{stats_id}", headers=h)).status_code == 204


async def test_workflow_permissions(api):
    admin, stats_id, counter_id = await setup(api)
    viewer = await make_user(api, admin, "v@test.io", "viewer")
    editor = await make_user(api, admin, "e@test.io", "editor")
    assert (await api.post("/api/workflows", headers=viewer, json={"name": "x"})).status_code == 403
    wid = (await api.post("/api/workflows", headers=admin, json={"name": "x"})).json()["id"]
    assert (await api.get(f"/api/workflows/{wid}", headers=viewer)).status_code == 200
    g = api_graph(stats_id, counter_id)
    assert (await api.put(f"/api/workflows/{wid}/draft", headers=editor, json=g)).status_code == 403
    assert (await api.post("/api/workflows/validate", headers=viewer, json=g)).json() == {"issues": []}


async def test_bad_node_id_and_evaluate(api):
    h = await login(api)
    bad = {"nodes": [{"id": "Has-Dash", "service_id": str(uuid.uuid4())}]}
    assert (await api.post("/api/workflows/validate", headers=h, json=bad)).status_code == 422
    r = await api.post("/api/workflows/mapping/evaluate", headers=h,
                       json={"expression": "nodes.a.outputs.items[*].n", "context": {"nodes": {"a": {"outputs": {"items": [{"n": 1}, {"n": 2}]}}}}})
    assert r.json() == {"result": [1, 2]}
    r = await api.post("/api/workflows/mapping/evaluate", headers=h, json={"expression": "a[", "context": {}})
    assert r.status_code == 422


# ----------------------------------------------------------------------- migrations
async def test_migrations_match_models(tmp_path):
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    from app import db

    db.configure(f"sqlite+aiosqlite:///{tmp_path}/m.db")
    await db.migrate()

    def diff(conn):
        return compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), db.Base.metadata)

    async with db.engine.connect() as conn:
        assert await conn.run_sync(diff) == []
    await db.engine.dispose()


async def test_migrate_stamps_step1_database(tmp_path):
    """A database created by step 1 (create_all, no alembic_version) is upgraded in place."""
    from app import db, models

    db.configure(f"sqlite+aiosqlite:///{tmp_path}/old.db")
    async with db.engine.begin() as conn:
        await conn.run_sync(lambda c: db.Base.metadata.create_all(c, tables=[models.User.__table__, models.Service.__table__]))
        await conn.exec_driver_sql("ALTER TABLE users DROP COLUMN dashboard")  # added later, by 0013
    await db.migrate()
    async with db.engine.connect() as conn:
        tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
        version = (await conn.exec_driver_sql("select version_num from alembic_version")).scalar_one()
    assert {"workflows", "workflow_versions"} <= tables and version == "0015"
    await db.engine.dispose()


async def test_validation_of_conditions_and_loops(api):
    from .test_runs import publish, services  # noqa: F401

    h = await login(api)
    stats = (await api.post("/api/services/import", headers=h, json={"base_url": "http://text-stats"})).json()["id"]
    wid = (await api.post("/api/workflows", headers=h, json={"name": "ctl"})).json()["id"]
    graph = {
        "params_schema": {"type": "object", "properties": {"docs": {"type": "array", "items": {"type": "string"}},
                                                           "go": {"type": "boolean"}}},
        "nodes": [
            {"id": "each", "service_id": stats, "for_each": "params.docs", "inputs": {"text": "item"}, "when": "params.go"},
            {"id": "after", "service_id": stats, "inputs": {"text": "nodes.each.outputs[0].top_words[0].word"}},
            {"id": "bad", "service_id": stats, "inputs": {"text": "item"}, "for_each": "params.go", "when": "nodes.after.outputs"},
        ],
        "edges": [{"source": "each", "target": "after"}],
    }
    issues = (await api.put(f"/api/workflows/{wid}/draft", headers=h, json=graph)).json()["issues"]
    by = {(i["node_id"], i["field"]): i["message"] for i in issues}
    assert not any(k[0] in ("each", "after") for k in by), issues  # item is typed from params.docs; outputs are a list
    assert "type mismatch" in by[("bad", "for_each")]
    assert "not upstream" in by[("bad", "when")]
    graph["nodes"][1]["inputs"]["text"] = "nodes.each.outputs.words"  # a list has no field 'words'
    graph["nodes"][0]["inputs"]["text"] = "index"
    issues = (await api.put(f"/api/workflows/{wid}/draft", headers=h, json=graph)).json()["issues"]
    by = {(i["node_id"], i["field"]): i["message"] for i in issues}
    assert ("after", "inputs.text") in by and "type mismatch" in by[("each", "inputs.text")]
    graph["nodes"][0]["for_each"] = ""
    issues = (await api.put(f"/api/workflows/{wid}/draft", headers=h, json=graph)).json()["issues"]
    assert any("'item' and 'index' are not set" in i["message"] for i in issues if i["node_id"] == "each")
