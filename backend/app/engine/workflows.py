"""The Temporal workflow that runs one workflow version. Deterministic: all I/O is in activities."""
from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    import jmespath

    from ..workflow import MAX_ITEMS
    from .activities import (approval_close, approval_open, load_items, loop_finished, loop_items, loop_started,
                             node_state, prepare_scheduled_run, run_finished, run_node, run_started)
    from .scheduler import NodeFailed, NodeSkipped, RunCancelled, error_message, execute, stream_source

DEFAULT_NODE_TIMEOUT = timedelta(hours=24)
# A loop's outputs, all items together, stay within this in the engine (each item gets a share;
# the rest of a large item goes to the file store, see values.py).
LOOP_INLINE_KB = 512


def item_kb(count: int | None) -> float:
    """The share of one loop item (a stream's count is not known in advance: the smallest share)."""
    return max(1.0, LOOP_INLINE_KB / (count or MAX_ITEMS))


def is_value_ref(v) -> bool:
    return isinstance(v, dict) and isinstance(v.get("$value"), str)


def truthy(value) -> bool:
    """JMESPath truthiness: false, null, empty string, list and object are false (0 is true)."""
    return not (value is None or value is False or value in ("", [], {}))


BOOKKEEPING = {"start_to_close_timeout": timedelta(seconds=60), "retry_policy": RetryPolicy(maximum_attempts=20)}


@workflow.defn(name="flowforge.run")
class RunWorkflow:
    def __init__(self) -> None:
        self.streams: dict[str, list] = {}  # stream node -> what it emitted so far
        self.seen: dict[str, set] = {}
        self.stream_end: dict[str, str] = {}  # stream node -> how it ended
        self.decided: set[str] = set()  # approval requests someone decided

    @workflow.signal(name="flowforge.emitted")
    def emitted(self, node_id: str, batch: list[dict]) -> None:
        """Data a stream node emitted (sent by its activity); duplicates after a retry are dropped."""
        seen, out = self.seen.setdefault(node_id, set()), self.streams.setdefault(node_id, [])
        for e in batch:
            key = (e.get("job"), e.get("id"))
            if e.get("id") is not None and key in seen:
                continue
            seen.add(key)
            out.append(e.get("data"))

    @workflow.signal(name="flowforge.decided")
    def decision(self, approval_id: str) -> None:
        """Someone approved or rejected this request (recorded in the database before the signal)."""
        self.decided.add(approval_id)

    @workflow.run
    async def run(self, req: dict) -> dict:
        if "schedule_id" in req:  # started by a schedule: the run is recorded here
            req = await workflow.execute_activity(prepare_scheduled_run, args=[req["schedule_id"], workflow.info().workflow_id],
                                                  **BOOKKEEPING)
            if "error" in req:
                return {"status": "failed", "error": req["error"]}
        run_id, graph, params = req["run_id"], req["graph"], req.get("params") or {}
        await workflow.execute_activity(run_started, run_id, **BOOKKEEPING)
        node_ids = {n["id"] for n in graph.get("nodes", [])}
        sources = {src for n in graph.get("nodes", []) if (src := stream_source(n.get("for_each"))) in node_ids}

        async def approval(node: dict, context: dict, item: int | None):
            """Wait for a person's decision (or the expiry), then record it. Returns the node's outputs."""
            suffix = "" if item is None else f"-{item}"
            req = await workflow.execute_activity(approval_open, args=[run_id, node, context, item],
                                                  activity_id=f"approval-open-{node['id']}{suffix}", **BOOKKEEPING)
            reason = "decided"
            if req["status"] == "pending":
                try:
                    timeout = timedelta(seconds=req["wait_s"]) if req["wait_s"] is not None else None
                    await workflow.wait_condition(lambda: req["id"] in self.decided, timeout=timeout)
                except asyncio.TimeoutError:
                    reason = "expired"
            res = await workflow.execute_activity(
                approval_close, args=[run_id, node["id"], item, req["id"], reason, req["on_expiry"], req["on_reject"]],
                activity_id=f"approval-close-{node['id']}{suffix}", **BOOKKEEPING)
            if res["outcome"] == "skipped":
                raise NodeSkipped()
            if res["outcome"] == "failed":
                raise NodeFailed(res["message"])
            return res["outputs"]

        async def call(node: dict, context: dict, item: int | None = None):
            if node.get("builtin") == "approval":
                return await approval(node, context, item)
            emit = item is None and node["id"] in sources
            attempts = int(node.get("retries", 2)) + 1
            timeout = node.get("timeout_s")
            return await workflow.execute_activity(
                run_node,
                args=[run_id, node, context, attempts, item, emit],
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

            src = stream_source(node["for_each"])
            if src:  # what `src` emits, as it emits it
                items = self.streams.setdefault(src, [])
                await workflow.execute_activity(loop_started, args=[run_id, nid, 0], **BOOKKEEPING)
            else:
                ok, items = search(nid, "for each", node["for_each"], context)
                if not ok:
                    await fail(nid, "invalid_loop", items)
                if is_value_ref(items):  # a large list, moved to the file store
                    items = await workflow.execute_activity(load_items, args=[run_id, items, item_kb(None)],
                                                            activity_id=f"load-items-{nid}", **BOOKKEEPING)
                if not isinstance(items, list):
                    await fail(nid, "invalid_loop", f"'for each' must give a list, it gave {type(items).__name__}")
                if len(items) > MAX_ITEMS:
                    await fail(nid, "too_many_items", f"{len(items)} items: at most {MAX_ITEMS} per loop")
                await workflow.execute_activity(loop_started, args=[run_id, nid, len(items)], **BOOKKEEPING)

            node = {**node, "inline_kb": item_kb(None if src else len(items))}
            limit = asyncio.Semaphore(int(node.get("max_parallel") or 4))
            results: dict[int, object] = {}
            failures: list[tuple[int, str]] = []

            async def one(i: int, value):
                async with limit:
                    if failures:  # stop starting items once one failed
                        return
                    try:
                        results[i] = await call(node, {**context, "item": value, "index": i}, i)
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:  # noqa: BLE001
                        failures.append((i, error_message(e)))

            if not src:
                await asyncio.gather(*(one(i, v) for i, v in enumerate(items)))
                count = len(items)
            else:
                tasks, count = [], 0
                while True:
                    await workflow.wait_condition(lambda: len(items) > count or src in self.stream_end or bool(failures))
                    if failures:
                        break
                    if len(items) > MAX_ITEMS:
                        failures.append((MAX_ITEMS, f"'{src}' emitted more than {MAX_ITEMS} items"))
                        break
                    if len(items) > count:
                        new = len(items)
                        await workflow.execute_activity(loop_items, args=[run_id, nid, new], **BOOKKEEPING)
                        tasks += [asyncio.ensure_future(one(i, items[i])) for i in range(count, new)]
                        count = new
                    elif src in self.stream_end:
                        break
                await asyncio.gather(*tasks)
                if not failures and self.stream_end.get(src) != "succeeded":
                    failures.append((count, f"stream source '{src}' {self.stream_end.get(src, 'stopped')}"))

            if failures:
                i, msg = min(failures)
                more = f" (and {len(failures) - 1} more)" if len(failures) > 1 else ""
                where = f"item {i}: " if i < count else ""
                error = {"code": "item_failed", "message": f"{where}{msg}{more}", "final": True}
                await workflow.execute_activity(loop_finished, args=[run_id, nid, "failed", None, error], **BOOKKEEPING)
                raise NodeFailed(error["message"])
            outputs = [results.get(i) for i in range(count)]
            await workflow.execute_activity(loop_finished, args=[run_id, nid, "succeeded", outputs, None], **BOOKKEEPING)
            return outputs

        async def run_tracked(node: dict, context: dict):
            nid = node["id"]
            if nid not in sources:
                return await run_one(node, context)
            try:
                out = await run_one(node, context)
                self.stream_end[nid] = "succeeded"
                return out
            except NodeSkipped:
                self.stream_end[nid] = "skipped"
                raise
            except asyncio.CancelledError:
                self.stream_end[nid] = "cancelled"
                raise
            except Exception:
                self.stream_end[nid] = "failed"
                raise

        try:
            result = (await execute(graph, params, run_tracked)).to_dict()
        except RunCancelled as c:
            # Record the cancellation even though the workflow itself was cancelled.
            await asyncio.shield(asyncio.ensure_future(workflow.execute_activity(
                run_finished, args=[run_id, c.result.to_dict(), params, graph.get("outputs") or {}], **BOOKKEEPING)))
            raise asyncio.CancelledError() from None

        outputs = await workflow.execute_activity(
            run_finished, args=[run_id, result, params, graph.get("outputs") or {}], **BOOKKEEPING)
        return {"status": result["status"], "nodes": result["nodes"], "outputs": outputs}
