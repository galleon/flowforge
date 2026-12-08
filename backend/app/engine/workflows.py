"""The Temporal workflow that runs one workflow version. Deterministic: all I/O is in activities."""
from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    import jmespath

    from ..workflow import MAX_ITEMS
    from .activities import loop_finished, loop_started, node_state, run_finished, run_node, run_started
    from .scheduler import NodeFailed, NodeSkipped, RunCancelled, error_message, execute

DEFAULT_NODE_TIMEOUT = timedelta(hours=24)


def truthy(value) -> bool:
    """JMESPath truthiness: false, null, empty string, list and object are false (0 is true)."""
    return not (value is None or value is False or value in ("", [], {}))


BOOKKEEPING = {"start_to_close_timeout": timedelta(seconds=60), "retry_policy": RetryPolicy(maximum_attempts=20)}


@workflow.defn(name="flowforge.run")
class RunWorkflow:
    @workflow.run
    async def run(self, req: dict) -> dict:
        run_id, graph, params = req["run_id"], req["graph"], req.get("params") or {}
        await workflow.execute_activity(run_started, run_id, **BOOKKEEPING)

        async def call(node: dict, context: dict, item: int | None = None):
            attempts = int(node.get("retries", 2)) + 1
            timeout = node.get("timeout_s")
            return await workflow.execute_activity(
                run_node,
                args=[run_id, node, context, attempts, item],
                activity_id=f"node-{node['id']}" + ("" if item is None else f"-{item}"),
                start_to_close_timeout=timedelta(seconds=timeout) if timeout else DEFAULT_NODE_TIMEOUT,
                heartbeat_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(initial_interval=timedelta(seconds=2), backoff_coefficient=2,
                                         maximum_interval=timedelta(minutes=2), maximum_attempts=attempts),
                cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
            )

        async def fail(node_id: str, code: str, message: str):
            await workflow.execute_activity(node_state, args=[run_id, node_id, {
                "status": "failed", "error": {"code": code, "message": message, "final": True},
                "started_at": True, "finished_at": True}], **BOOKKEEPING)
            raise NodeFailed(message)

        def search(node_id: str, what: str, expr: str, context: dict):
            try:
                return True, jmespath.search(expr, context)
            except Exception as e:  # noqa: BLE001  (a type error in a function, say)
                return False, f"{what}: {str(e).splitlines()[0]}"

        async def run_one(node: dict, context: dict):
            nid = node["id"]
            if (node.get("when") or "").strip():
                ok, value = search(nid, "condition", node["when"], context)
                if not ok:
                    await fail(nid, "invalid_condition", value)
                if not truthy(value):
                    await workflow.execute_activity(node_state, args=[run_id, nid, {
                        "status": "skipped", "message": f"condition is false: {node['when']}", "finished_at": True}],
                        **BOOKKEEPING)
                    raise NodeSkipped()
            if not (node.get("for_each") or "").strip():
                return await call(node, context)

            ok, items = search(nid, "for each", node["for_each"], context)
            if not ok:
                await fail(nid, "invalid_loop", items)
            if not isinstance(items, list):
                await fail(nid, "invalid_loop", f"'for each' must give a list, it gave {type(items).__name__}")
            if len(items) > MAX_ITEMS:
                await fail(nid, "too_many_items", f"{len(items)} items: at most {MAX_ITEMS} per loop")
            await workflow.execute_activity(loop_started, args=[run_id, nid, len(items)], **BOOKKEEPING)

            limit = asyncio.Semaphore(int(node.get("max_parallel") or 4))
            results: list = [None] * len(items)
            failures: list[tuple[int, str]] = []

            async def one(i: int):
                async with limit:
                    if failures:  # stop starting items once one failed
                        return
                    try:
                        results[i] = await call(node, {**context, "item": items[i], "index": i}, i)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:  # noqa: BLE001
                        failures.append((i, error_message(e)))

            await asyncio.gather(*(one(i) for i in range(len(items))))
            if failures:
                i, msg = min(failures)
                more = f" (and {len(failures) - 1} more)" if len(failures) > 1 else ""
                error = {"code": "item_failed", "message": f"item {i}: {msg}{more}", "final": True}
                await workflow.execute_activity(loop_finished, args=[run_id, nid, "failed", None, error], **BOOKKEEPING)
                raise NodeFailed(error["message"])
            await workflow.execute_activity(loop_finished, args=[run_id, nid, "succeeded", results, None], **BOOKKEEPING)
            return results

        try:
            result = (await execute(graph, params, run_one)).to_dict()
        except RunCancelled as c:
            # Record the cancellation even though the workflow itself was cancelled.
            await asyncio.shield(asyncio.ensure_future(workflow.execute_activity(
                run_finished, args=[run_id, c.result.to_dict(), params, graph.get("outputs") or {}], **BOOKKEEPING)))
            raise asyncio.CancelledError() from None

        outputs = await workflow.execute_activity(
            run_finished, args=[run_id, result, params, graph.get("outputs") or {}], **BOOKKEEPING)
        return {"status": result["status"], "nodes": result["nodes"], "outputs": outputs}
