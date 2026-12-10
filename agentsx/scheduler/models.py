"""Data models for scheduled agent tasks."""

from dataclasses import dataclass, field
from typing import Any


@dataclass
class ScheduledJob:
    """Represents a recurring (cron) or one-shot scheduled agent task."""

    id: str
    name: str
    prompt: str
    cron: str = ""
    run_at: str = ""
    workspace: str = ""
    model_name: str = ""
    mode: str = "safe"
    enabled: bool = True
    created_at: str = ""
    last_run_at: str = ""
    next_run_at: str = ""
    last_status: str = ""
    last_error: str = ""
    run_count: int = 0
    notify_urls: list[str] = field(default_factory=list)
    notify_os: bool = False

    @property
    def is_recurring(self) -> bool:
        """Whether this job repeats on a cron schedule."""
        return bool(self.cron)

    def to_dict(self) -> dict[str, Any]:
        """Serialize job metadata to a JSON-compatible dictionary."""
        return {
            "id": self.id,
            "name": self.name,
            "prompt": self.prompt,
            "cron": self.cron,
            "run_at": self.run_at,
            "workspace": self.workspace,
            "model_name": self.model_name,
            "mode": self.mode,
            "enabled": self.enabled,
            "created_at": self.created_at,
            "last_run_at": self.last_run_at,
            "next_run_at": self.next_run_at,
            "last_status": self.last_status,
            "last_error": self.last_error,
            "run_count": self.run_count,
            "notify_urls": list(self.notify_urls),
            "notify_os": self.notify_os,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ScheduledJob":
        """Deserialize a ScheduledJob from a dictionary."""
        return cls(
            id=str(data.get("id", "")),
            name=str(data.get("name", "")),
            prompt=str(data.get("prompt", "")),
            cron=str(data.get("cron", "")),
            run_at=str(data.get("run_at", "")),
            workspace=str(data.get("workspace", "")),
            model_name=str(data.get("model_name", "")),
            mode=str(data.get("mode", "safe")),
            enabled=bool(data.get("enabled", True)),
            created_at=str(data.get("created_at", "")),
            last_run_at=str(data.get("last_run_at", "")),
            next_run_at=str(data.get("next_run_at", "")),
            last_status=str(data.get("last_status", "")),
            last_error=str(data.get("last_error", "")),
            run_count=int(data.get("run_count", 0)),
            notify_urls=[str(u) for u in (data.get("notify_urls") or [])],
            notify_os=bool(data.get("notify_os", False)),
        )
