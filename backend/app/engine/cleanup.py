"""The periodic clean-up (app/retention.py): a Temporal schedule starts this workflow on `cleanup_cron`."""
from __future__ import annotations

import logging
from datetime import timedelta

from temporalio import activity, workflow
from temporalio.client import (Client, Schedule, ScheduleActionStartWorkflow, ScheduleOverlapPolicy, SchedulePolicy,
                               ScheduleSpec, ScheduleUpdate)
from temporalio.common import RetryPolicy
from temporalio.service import RPCError, RPCStatusCode

log = logging.getLogger("flowforge.cleanup")

SCHEDULE_ID = "flowforge-cleanup"


@activity.defn(name="flowforge.clean_up")
async def clean_up() -> dict:
    from .. import db, retention

    async with db.SessionLocal() as session:
        return (await retention.clean(session)).to_dict()


@workflow.defn(name="flowforge.cleanup")
class CleanupWorkflow:
    @workflow.run
    async def run(self) -> dict:
        return await workflow.execute_activity(clean_up, start_to_close_timeout=timedelta(hours=1),
                                               retry_policy=RetryPolicy(maximum_attempts=3))


async def ensure_schedule(client: Client, cron: str, task_queue: str) -> None:
    """Create, update or (no cron) remove the clean-up schedule."""
    handle = client.get_schedule_handle(SCHEDULE_ID)
    if not cron.strip():
        try:
            await handle.delete()
            log.info("clean-up schedule removed (FLOWFORGE_CLEANUP_CRON is empty)")
        except RPCError as e:
            if e.status != RPCStatusCode.NOT_FOUND:
                raise
        return
    spec = Schedule(action=ScheduleActionStartWorkflow("flowforge.cleanup", id="flowforge-cleanup-run", task_queue=task_queue),
                    spec=ScheduleSpec(cron_expressions=[cron], time_zone_name="UTC"),
                    policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP, catchup_window=timedelta(hours=1)))
    try:
        await client.create_schedule(SCHEDULE_ID, spec)
    except Exception as e:  # already there (ScheduleAlreadyRunningError): bring it up to date
        if "already" not in str(e).lower() and type(e).__name__ != "ScheduleAlreadyRunningError":
            raise
        await handle.update(lambda _: ScheduleUpdate(schedule=spec))
    log.info("clean-up scheduled: %s (UTC)", cron)
