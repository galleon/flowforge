"""The Temporal workflow that runs one workflow version. Deterministic: all I/O is in activities."""
from __future__ import annotations

import asyncio
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from .activities import run_finished, run_node, run_started
    from .scheduler import RunCancelled, execute

DEFAULT_NODE_TIMEOUT = timedelta(hours=24)
BOOKKEEPING = {"start_to_close_timeout": timedelta(seconds=60), "retry_policy": RetryPolicy(maximum_attempts=20)}


@workflow.defn(name="flowforge.run")
class RunWorkflow:
    @workflow.run
    async def run(self, req: dict) -> dict:
        run_id, graph, params = req["run_id"], req["graph"], req.get("params") or {}
        await workflow.execute_activity(run_started, run_id, **BOOKKEEPING)

        async def run_one(node: dict, context: dict) -> dict:
            attempts = int(node.get("retries", 2)) + 1
            timeout = node.get("timeout_s")
            return await workflow.execute_activity(
                run_node,
                args=[run_id, node, context, attempts],
                activity_id=f"node-{node['id']}",
                start_to_close_timeout=timedelta(seconds=timeout) if timeout else DEFAULT_NODE_TIMEOUT,
                heartbeat_timeout=timedelta(seconds=30),
                retry_policy=RetryPolicy(initial_interval=timedelta(seconds=2), backoff_coefficient=2,
                                         maximum_interval=timedelta(minutes=2), maximum_attempts=attempts),
                cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
            )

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
