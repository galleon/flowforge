import asyncio

import pytest

from app.engine.scheduler import RunCancelled, execute


def g(nodes, edges):
    return {"nodes": [{"id": n} for n in nodes], "edges": [{"source": a, "target": b} for a, b in edges]}


DIAMOND = g(["a", "b", "c", "d"], [("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")])


async def test_diamond_runs_in_dependency_order_with_parallel_branches():
    log, running, peak = [], set(), [0]

    async def run(node, ctx):
        running.add(node["id"])
        peak[0] = max(peak[0], len(running))
        log.append((node["id"], sorted(ctx["nodes"])))
        await asyncio.sleep(0.01)
        running.discard(node["id"])
        return {"from": node["id"], "p": ctx["params"]["x"]}

    r = await execute(DIAMOND, {"x": 1}, run)
    assert r.status == "succeeded" and r.nodes == dict.fromkeys("abcd", "succeeded")
    assert log[0] == ("a", []) and log[-1] == ("d", ["a", "b", "c"])  # d sees all its ancestors
    assert peak[0] == 2  # b and c ran at the same time
    assert r.outputs["d"] == {"from": "d", "p": 1}


async def test_failure_skips_descendants_but_not_other_branches():
    graph = g(["a", "b", "c", "x"], [("a", "b"), ("b", "c")])

    async def run(node, ctx):
        if node["id"] == "a":
            raise RuntimeError("boom")
        return {}

    r = await execute(graph, {}, run)
    assert r.status == "failed"
    assert r.nodes == {"a": "failed", "b": "skipped", "c": "skipped", "x": "succeeded"}
    assert r.errors == {"a": "boom"}


async def test_context_only_contains_ancestors():
    graph = g(["a", "b", "c"], [("a", "c")])
    seen = {}

    async def run(node, ctx):
        seen[node["id"]] = sorted(ctx["nodes"])
        return {"v": node["id"]}

    await execute(graph, {}, run)
    assert seen == {"a": [], "b": [], "c": ["a"]}


async def test_cancellation_cancels_running_nodes():
    started = asyncio.Event()
    cancelled = []

    async def run(node, ctx):
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(node["id"])
            raise
        return {}

    task = asyncio.ensure_future(execute(g(["a", "b"], [("a", "b")]), {}, run))
    await started.wait()
    task.cancel()
    with pytest.raises(RunCancelled) as e:
        await task
    assert cancelled == ["a"] and e.value.result.nodes == {"a": "cancelled", "b": "cancelled"}


async def test_empty_graph():
    assert (await execute({"nodes": [], "edges": []}, {}, None)).status == "succeeded"


async def test_a_false_condition_skips_without_failing_and_none_failed_joins():
    from app.engine.scheduler import NodeSkipped

    # a -> yes -> after_yes ; a -> no ; (yes, no) -> join[none_failed]
    graph = {"nodes": [{"id": "a"}, {"id": "yes"}, {"id": "no"}, {"id": "after_yes"}, {"id": "join", "trigger": "none_failed"}],
             "edges": [{"source": s, "target": t} for s, t in
                       [("a", "yes"), ("a", "no"), ("yes", "after_yes"), ("yes", "join"), ("no", "join")]]}
    seen = {}

    async def run(node, ctx):
        if node["id"] == "yes":
            raise NodeSkipped()
        seen[node["id"]] = sorted(ctx["nodes"])
        return {"v": node["id"]}

    r = await execute(graph, {}, run)
    assert r.status == "succeeded"
    assert r.nodes == {"a": "succeeded", "yes": "skipped", "no": "succeeded", "after_yes": "skipped", "join": "succeeded"}
    assert seen["join"] == ["a", "no"]  # the skipped branch has no outputs


async def test_a_failure_skips_none_failed_nodes_too_and_lists_are_outputs():
    graph = {"nodes": [{"id": "a"}, {"id": "b"}, {"id": "j", "trigger": "none_failed"}, {"id": "loop"}],
             "edges": [{"source": "a", "target": "j"}, {"source": "b", "target": "j"}]}

    async def run(node, ctx):
        if node["id"] == "a":
            raise RuntimeError("boom")
        return [] if node["id"] == "loop" else {}

    r = await execute(graph, {}, run)
    assert r.status == "failed" and r.nodes["j"] == "skipped" and r.outputs["loop"] == []


async def test_a_stream_consumer_starts_while_its_source_runs():
    graph = {"nodes": [{"id": "src"}, {"id": "use", "for_each": "nodes.src.stream"}, {"id": "after"}],
             "edges": [{"source": "src", "target": "use"}, {"source": "use", "target": "after"}]}
    release = asyncio.Event()
    started = []

    async def run(node, ctx):
        started.append(node["id"])
        if node["id"] == "src":
            await release.wait()  # still running...
        elif node["id"] == "use":
            assert "src" not in ctx["nodes"]  # ...so no outputs yet
            release.set()
        return {}

    r = await execute(graph, {}, run)
    assert started == ["src", "use", "after"] and r.status == "succeeded"
