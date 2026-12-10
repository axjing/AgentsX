"""Agent tool for managing recurring and one-shot scheduled tasks."""

from pathlib import Path

from agentsx.scheduler.store import ScheduleStore
from agentsx.tools import TOOLSET_ORCHESTRATION, tool

_DEFAULT_STORE: ScheduleStore | None = None


def set_schedule_store(store: ScheduleStore | None) -> None:
    """Override the ScheduleStore used by ``tool_schedule`` (useful in tests)."""
    global _DEFAULT_STORE
    _DEFAULT_STORE = store


def _get_store() -> ScheduleStore:
    return _DEFAULT_STORE or ScheduleStore()


@tool(
    description=("Manage scheduled recurring (cron) or one-shot delayed agent tasks."),
    toolset=TOOLSET_ORCHESTRATION,
)
def tool_schedule(
    action: str = "list",
    name: str = "",
    prompt: str = "",
    cron: str = "",
    delay_seconds: int = 0,
    workspace: str = "",
    job_id: str = "",
    notify_urls: list[str] | None = None,
    notify_os: bool = False,
) -> str:
    """Create, list, pause, resume, or remove scheduled tasks.

    Args:
        action: One of ``"list"``, ``"create"``, ``"pause"``, ``"resume"``,
            ``"remove"``.
        name: Short name for the scheduled task (required for ``"create"``).
        prompt: Prompt executed when the task runs (required for ``"create"``).
        cron: 5-field cron expression (e.g. ``"0 9 * * 1-5"`` or ``"@daily"``).
        delay_seconds: Delay in seconds for a one-shot task when *cron* is empty.
        workspace: Optional workspace directory path for task execution.
        job_id: Task ID (or prefix) for ``"pause"``, ``"resume"``, ``"remove"``.
        notify_urls: Optional webhook or file:// notification URLs on completion.
        notify_os: Whether to trigger an OS desktop notification on completion.

    Returns:
        Formatted status or task list.
    """
    store = _get_store()
    act = action.strip().lower()

    if act == "list":
        jobs = store.list_jobs()
        if not jobs:
            return "No scheduled tasks configured."
        lines = ["Scheduled Tasks:"]
        for j in jobs:
            sched = j.cron or f"once@{j.run_at}"
            state = "enabled" if j.enabled else "paused"
            next_str = j.next_run_at or "none"
            lines.append(f"- {j.id} | {j.name} | {sched} | {state} | next={next_str}")
        return "\n".join(lines)

    if act == "create":
        ws = str(Path(workspace).resolve()) if workspace else ""
        try:
            job = store.add(
                name=name,
                prompt=prompt,
                cron=cron,
                delay_seconds=delay_seconds,
                workspace=ws,
                notify_urls=notify_urls,
                notify_os=notify_os,
            )
        except ValueError as exc:
            return f"Error creating scheduled task: {exc}"
        return (
            f"Scheduled task created: id={job.id}, name={job.name!r}, "
            f"next_run_at={job.next_run_at}"
        )

    if act in ("pause", "disable"):
        if not job_id:
            return "Error: job_id is required to pause a task."
        updated = store.set_enabled(job_id, False)
        if updated is None:
            return f"Error: scheduled task '{job_id}' not found."
        return f"Paused scheduled task '{updated.name}' ({updated.id})."

    if act in ("resume", "enable"):
        if not job_id:
            return "Error: job_id is required to resume a task."
        updated = store.set_enabled(job_id, True)
        if updated is None:
            return f"Error: scheduled task '{job_id}' not found."
        return (
            f"Resumed scheduled task '{updated.name}' ({updated.id}), "
            f"next_run_at={updated.next_run_at}."
        )

    if act in ("remove", "delete"):
        if not job_id:
            return "Error: job_id is required to remove a task."
        if not store.remove(job_id):
            return f"Error: scheduled task '{job_id}' not found."
        return f"Removed scheduled task '{job_id}'."

    return (
        f"Unknown action '{action}'. "
        "Supported actions: 'list', 'create', 'pause', 'resume', 'remove'."
    )
