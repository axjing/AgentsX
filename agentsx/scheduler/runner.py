"""Cross-platform asynchronous scheduler runner for AgentsX tasks."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

from agentsx.runtime import AgentRuntime, RuntimeConfig, coerce_agent_mode
from agentsx.scheduler.models import ScheduledJob
from agentsx.scheduler.notifier import Notifier
from agentsx.scheduler.store import ScheduleStore

logger = logging.getLogger(__name__)

JobExecutor = Callable[[ScheduledJob], Awaitable[str]]


async def _default_executor(job: ScheduledJob) -> str:
    """Execute a ScheduledJob inside an isolated AgentRuntime."""
    workspace = Path(job.workspace).resolve() if job.workspace else None
    cfg = RuntimeConfig(
        model_name=job.model_name,
        workspace=workspace,
        mode=coerce_agent_mode(job.mode),
        enable_tools=True,
        enable_mcp=True,
        enable_skills=True,
        enable_extensions=True,
    )
    async with await AgentRuntime.create(cfg) as runtime:
        return await runtime.ask(job.prompt)


class SchedulerRunner:
    """Executes due scheduled jobs and provides a polling daemon loop."""

    def __init__(
        self,
        store: ScheduleStore | None = None,
        executor: JobExecutor | None = None,
        notifier: Notifier | None = None,
    ) -> None:
        self._store = store or ScheduleStore()
        self._executor = executor or _default_executor
        self._notifier = notifier or Notifier()

    @property
    def store(self) -> ScheduleStore:
        """Backing schedule store."""
        return self._store

    async def run_job(
        self,
        job_id: str,
        *,
        now: datetime | None = None,
    ) -> tuple[bool, str]:
        """Run a single scheduled job immediately and record its result."""
        job = self._store.get(job_id)
        if job is None:
            return False, f"Scheduled job '{job_id}' not found."

        try:
            output = await self._executor(job)
            self._store.record_run(job.id, "success", output, now=now)
            if job.notify_urls or job.notify_os:
                await self._notifier.notify(job, ok=True, output=output)
            return True, output
        except Exception as exc:  # noqa: BLE001
            err_msg = str(exc)
            logger.exception("Scheduled job '%s' (%s) failed", job.name, job.id)
            self._store.record_run(job.id, "error", "", error=err_msg, now=now)
            if job.notify_urls or job.notify_os:
                await self._notifier.notify(job, ok=False, error=err_msg)
            return False, err_msg

    async def tick_once(
        self,
        now: datetime | None = None,
    ) -> list[tuple[str, bool, str]]:
        """Check for due jobs at *now* and execute each one."""
        due = self._store.due_jobs(now=now)
        results: list[tuple[str, bool, str]] = []
        for job in due:
            ok, output = await self.run_job(job.id, now=now)
            results.append((job.id, ok, output))
        return results

    async def run_daemon(
        self,
        poll_interval: float = 15.0,
        stop_event: asyncio.Event | None = None,
    ) -> None:
        """Run the scheduler loop until *stop_event* is set or cancelled."""
        logger.info("Scheduler daemon started (poll_interval=%.1fs)", poll_interval)
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            await self.tick_once()
            if stop_event is not None:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=poll_interval)
                except asyncio.TimeoutError:
                    continue
            else:
                await asyncio.sleep(poll_interval)
