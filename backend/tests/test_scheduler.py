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
