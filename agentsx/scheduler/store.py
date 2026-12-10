"""Persistent JSON store and run-log manager for scheduled agent tasks."""

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from agentsx.scheduler.cron import next_run_after, parse_cron
from agentsx.scheduler.models import ScheduledJob

logger = logging.getLogger(__name__)

_DEFAULT_STORE_PATH = Path.home() / ".agentsx" / "schedules.json"
_DEFAULT_LOGS_DIR = Path.home() / ".agentsx" / "schedule_runs"


def _utc_now() -> datetime:
    """Return current UTC timestamp."""
    return datetime.now(timezone.utc)


def _parse_iso(ts: str) -> datetime | None:
    """Parse an ISO-8601 timestamp into UTC-aware datetime."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class ScheduleStore:
    """Atomic JSON store for scheduled tasks and execution logs."""

    def __init__(
        self,
        path: Path | None = None,
        logs_dir: Path | None = None,
    ) -> None:
        self._path = path or _DEFAULT_STORE_PATH
        self._logs_dir = logs_dir or _DEFAULT_LOGS_DIR
        self._jobs: dict[str, ScheduledJob] = {}
        self._load()

    @property
    def path(self) -> Path:
        """Path to the backing schedules JSON file."""
        return self._path

    @property
    def logs_dir(self) -> Path:
        """Directory where per-run log files are written."""
        return self._logs_dir

    def _load(self) -> None:
        """Load jobs from disk."""
        if not self._path.is_file():
            self._jobs = {}
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("Failed to load schedules from %s: %s", self._path, exc)
            self._jobs = {}
            return
        if not isinstance(raw, list):
            self._jobs = {}
            return
        loaded: dict[str, ScheduledJob] = {}
        for item in raw:
            if isinstance(item, dict):
                job = ScheduledJob.from_dict(item)
                if job.id:
                    loaded[job.id] = job
        self._jobs = loaded

    def _save(self) -> None:
        """Atomically persist all jobs to disk."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_suffix(".tmp")
        payload = [job.to_dict() for job in self._jobs.values()]
        tmp_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp_path, self._path)

    def list_jobs(self) -> list[ScheduledJob]:
        """Return all scheduled jobs sorted by creation time."""
        self._load()
        return list(self._jobs.values())

    def get(self, job_id: str) -> ScheduledJob | None:
        """Return a job by exact ID or unique prefix."""
        self._load()
        if job_id in self._jobs:
            return self._jobs[job_id]
        matches = [j for jid, j in self._jobs.items() if jid.startswith(job_id)]
        return matches[0] if len(matches) == 1 else None

    def add(
        self,
        name: str,
        prompt: str,
        *,
        cron: str = "",
        delay_seconds: int = 0,
        run_at: datetime | None = None,
        workspace: str = "",
        model_name: str = "",
        mode: str = "safe",
        now: datetime | None = None,
        notify_urls: list[str] | None = None,
        notify_os: bool = False,
    ) -> ScheduledJob:
        """Create and persist a new recurring or one-shot scheduled job."""
        clean_name = name.strip()
        clean_prompt = prompt.strip()
        if not clean_name:
            raise ValueError("Job name cannot be empty")
        if not clean_prompt:
            raise ValueError("Job prompt cannot be empty")

        ref_now = now or _utc_now()
        clean_cron = cron.strip()
        run_at_iso = ""
        next_run_iso = ""

        if clean_cron:
            parse_cron(clean_cron)
            next_dt = next_run_after(clean_cron, ref_now)
            next_run_iso = next_dt.isoformat()
        elif run_at is not None:
            target = (
                run_at.replace(tzinfo=timezone.utc)
                if run_at.tzinfo is None
                else run_at.astimezone(timezone.utc)
            )
            run_at_iso = target.isoformat()
            next_run_iso = run_at_iso
        elif delay_seconds > 0:
            target = ref_now + timedelta(seconds=delay_seconds)
            run_at_iso = target.isoformat()
            next_run_iso = run_at_iso
        else:
            raise ValueError(
                "Must specify either a cron expression, run_at, or delay_seconds > 0"
            )

        self._load()
        job = ScheduledJob(
            id=uuid4().hex[:12],
            name=clean_name,
            prompt=clean_prompt,
            cron=clean_cron,
            run_at=run_at_iso,
            workspace=workspace,
            model_name=model_name,
            mode=mode,
            enabled=True,
            created_at=ref_now.isoformat(),
            next_run_at=next_run_iso,
            notify_urls=list(notify_urls or []),
            notify_os=notify_os,
        )
        self._jobs[job.id] = job
        self._save()
        return job

    def remove(self, job_id: str) -> bool:
        """Delete a job by ID (or unique prefix)."""
        job = self.get(job_id)
        if job is None:
            return False
        self._jobs.pop(job.id, None)
        self._save()
        return True

    def set_enabled(self, job_id: str, enabled: bool) -> ScheduledJob | None:
        """Enable or pause a scheduled job."""
        job = self.get(job_id)
        if job is None:
            return None
        job.enabled = enabled
        if enabled and job.cron:
            job.next_run_at = next_run_after(job.cron, _utc_now()).isoformat()
        self._save()
        return job

    def due_jobs(self, now: datetime | None = None) -> list[ScheduledJob]:
        """Return enabled jobs whose ``next_run_at`` is <= *now*."""
        self._load()
        ref = now or _utc_now()
        due: list[ScheduledJob] = []
        for job in self._jobs.values():
            if not job.enabled or not job.next_run_at:
                continue
            next_dt = _parse_iso(job.next_run_at)
            if next_dt is not None and next_dt <= ref:
                due.append(job)
        return due

    def record_run(
        self,
        job_id: str,
        status: str,
        output: str,
        error: str = "",
        *,
        now: datetime | None = None,
    ) -> Path | None:
        """Update job run metadata, compute next run, and write a log file."""
        job = self.get(job_id)
        if job is None:
            return None

        ref = now or _utc_now()
        job.last_run_at = ref.isoformat()
        job.last_status = status
        job.last_error = error
        job.run_count += 1

        if job.is_recurring:
            job.next_run_at = next_run_after(job.cron, ref).isoformat()
        else:
            job.enabled = False
            job.next_run_at = ""

        self._save()

        job_log_dir = self._logs_dir / job.id
        job_log_dir.mkdir(parents=True, exist_ok=True)
        stamp = ref.strftime("%Y%m%dT%H%M%SZ")
        log_file = job_log_dir / f"{stamp}.log"
        log_body = (
            f"Job: {job.name} ({job.id})\n"
            f"Time: {job.last_run_at}\n"
            f"Status: {status}\n"
            f"Prompt: {job.prompt}\n"
        )
        if error:
            log_body += f"Error: {error}\n"
        log_body += f"\n--- Output ---\n{output}\n"
        log_file.write_text(log_body, encoding="utf-8")
        return log_file
