"""Tests for Phase 5 cross-platform cron parser, ScheduleStore, runner, and tool."""

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agentsx.scheduler import (
    ScheduledJob,
    ScheduleStore,
    next_run_after,
    parse_cron,
)
from agentsx.scheduler.runner import SchedulerRunner
from agentsx.tools.builtin.orchestration.schedule import (
    set_schedule_store,
    tool_schedule,
)


def test_cron_parsing_and_next_run() -> None:
    """5-field cron expressions and aliases compute expected next UTC times."""
    base = datetime(2026, 6, 1, 8, 30, tzinfo=timezone.utc)  # Monday
    nxt = next_run_after("0 9 * * 1-5", base)
    assert nxt == datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc)

    hourly = next_run_after("@hourly", base)
    assert hourly == datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc)

    step = next_run_after("*/15 * * * *", base)
    assert step == datetime(2026, 6, 1, 8, 45, tzinfo=timezone.utc)


def test_cron_invalid_expression_raises() -> None:
    """Malformed cron expressions raise ValueError."""
    with pytest.raises(ValueError, match="expected 5 fields"):
        parse_cron("* * *")
    with pytest.raises(ValueError, match="out of bounds"):
        parse_cron("75 * * * *")


def test_schedule_store_crud_and_persistence(tmp_path: Path) -> None:
    """ScheduleStore persists recurring & one-shot jobs and writes run logs."""
    store_path = tmp_path / "schedules.json"
    logs_dir = tmp_path / "logs"
    base = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)

    store = ScheduleStore(path=store_path, logs_dir=logs_dir)
    job = store.add("daily-audit", "Check repo", cron="30 10 * * *", now=base)
    assert (
        job.next_run_at == datetime(2026, 6, 1, 10, 30, tzinfo=timezone.utc).isoformat()
    )

    # Reload from disk
    reloaded = ScheduleStore(path=store_path, logs_dir=logs_dir)
    assert len(reloaded.list_jobs()) == 1
    assert reloaded.get(job.id[:6]) is not None

    assert reloaded.due_jobs(now=base) == []
    due = reloaded.due_jobs(now=base + timedelta(minutes=31))
    assert len(due) == 1

    log_file = reloaded.record_run(
        job.id,
        "success",
        "All green",
        now=base + timedelta(minutes=31),
    )
    assert log_file is not None
    assert log_file.is_file()
    assert "All green" in log_file.read_text(encoding="utf-8")

    # One-shot job auto-disables after execution
    once = reloaded.add("once-task", "Ping", delay_seconds=10, now=base)
    reloaded.record_run(once.id, "success", "Pong", now=base + timedelta(seconds=15))
    updated_once = reloaded.get(once.id)
    assert updated_once is not None
    assert updated_once.enabled is False
    assert updated_once.next_run_at == ""

    assert reloaded.remove(once.id) is True
    assert reloaded.get(once.id) is None


@pytest.mark.asyncio
async def test_scheduler_runner_tick_and_daemon(tmp_path: Path) -> None:
    """SchedulerRunner executes due jobs and honors daemon stop_event."""
    store = ScheduleStore(
        path=tmp_path / "schedules.json",
        logs_dir=tmp_path / "logs",
    )
    base = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    job = store.add("check", "Run health check", delay_seconds=5, now=base)

    executed: list[str] = []

    async def fake_exec(j: ScheduledJob) -> str:
        executed.append(j.id)
        return f"ran:{j.prompt}"

    runner = SchedulerRunner(store=store, executor=fake_exec)
    results = await runner.tick_once(now=base + timedelta(seconds=10))
    assert results == [(job.id, True, "ran:Run health check")]
    assert executed == [job.id]

    stop = asyncio.Event()
    stop.set()
    await runner.run_daemon(poll_interval=0.01, stop_event=stop)


@pytest.mark.asyncio
async def test_tool_schedule_actions(tmp_path: Path) -> None:
    """tool_schedule supports create, list, pause, resume, and remove."""
    store = ScheduleStore(
        path=tmp_path / "schedules.json",
        logs_dir=tmp_path / "logs",
    )
    set_schedule_store(store)
    try:
        created = await tool_schedule.call(
            action="create",
            name="nightly",
            prompt="Run tests",
            cron="0 2 * * *",
        )
        assert "Scheduled task created" in created.content
        job_id = store.list_jobs()[0].id

        listed = await tool_schedule.call(action="list")
        assert "nightly" in listed.content

        paused = await tool_schedule.call(action="pause", job_id=job_id)
        assert "Paused" in paused.content

        resumed = await tool_schedule.call(action="resume", job_id=job_id)
        assert "Resumed" in resumed.content

        removed = await tool_schedule.call(action="remove", job_id=job_id)
        assert "Removed" in removed.content
    finally:
        set_schedule_store(None)
