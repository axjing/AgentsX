"""Cross-platform notification dispatchers for scheduled agent tasks.

Supports webhooks (Feishu, DingTalk, WeCom, Slack, Discord, generic JSON),
local file/jsonl notification sinks, and best-effort OS desktop notifications.
"""

import json
import logging
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from agentsx.scheduler.models import ScheduledJob

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NotificationResult:
    """Outcome of dispatching a single notification target."""

    target: str
    ok: bool
    status_code: int = 0
    error: str = ""


def detect_webhook_format(url: str) -> str:
    """Infer platform webhook payload format from URL hostname."""
    host = urlparse(url).netloc.lower()
    if "feishu" in host or "larksuite" in host:
        return "feishu"
    if "dingtalk" in host:
        return "dingtalk"
    if "weixin.qq.com" in host:
        return "wecom"
    if "slack.com" in host:
        return "slack"
    if "discord.com" in host or "discordapp.com" in host:
        return "discord"
    return "generic"


def build_webhook_payload(
    url: str,
    title: str,
    body: str,
    *,
    ok: bool = True,
) -> dict[str, Any]:
    """Build a platform-appropriate JSON webhook payload."""
    fmt = detect_webhook_format(url)
    message = f"{title}\n\n{body}".strip() if body.strip() else title
    if fmt == "feishu":
        return {"msg_type": "text", "content": {"text": message}}
    if fmt == "dingtalk":
        return {"msgtype": "text", "text": {"content": message}}
    if fmt == "wecom":
        return {"msgtype": "text", "text": {"content": message}}
    if fmt == "slack":
        return {"text": f"*{title}*\n{body}".strip()}
    if fmt == "discord":
        return {"content": f"**{title}**\n{body}".strip()}
    return {
        "title": title,
        "message": body,
        "status": "success" if ok else "error",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


def send_os_notification(title: str, body: str) -> bool:
    """Best-effort local OS desktop notification (macOS / Linux / Windows)."""
    clean_title = title.replace('"', "'")[:80]
    clean_body = " ".join(body.replace('"', "'").split())[:200]
    try:
        if sys.platform == "darwin" and shutil.which("osascript"):
            script = f'display notification "{clean_body}" with title "{clean_title}"'
            proc = subprocess.run(
                ["osascript", "-e", script],
                check=False,
                capture_output=True,
                timeout=5,
            )
            return proc.returncode == 0
        if sys.platform.startswith("linux") and shutil.which("notify-send"):
            proc = subprocess.run(
                ["notify-send", clean_title, clean_body],
                check=False,
                capture_output=True,
                timeout=5,
            )
            return proc.returncode == 0
        if sys.platform == "win32":
            ps = shutil.which("pwsh") or shutil.which("powershell")
            if not ps:
                return False
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$n = New-Object System.Windows.Forms.NotifyIcon; "
                "$n.Icon = [System.Drawing.SystemIcons]::Information; "
                "$n.Visible = $true; "
                f'$n.ShowBalloonTip(3000, "{clean_title}", "{clean_body}", '
                "[System.Windows.Forms.ToolTipIcon]::Info); "
                "$n.Dispose()"
            )
            proc = subprocess.run(
                [ps, "-NoProfile", "-NonInteractive", "-Command", ps_script],
                check=False,
                capture_output=True,
                timeout=5,
            )
            return proc.returncode == 0
    except (subprocess.SubprocessError, OSError) as exc:
        logger.debug("OS notification skipped: %s", exc)
    return False


class Notifier:
    """Dispatches scheduled job results to configured URLs and OS alerts."""

    def __init__(self, timeout: float = 10.0) -> None:
        self._timeout = timeout

    async def notify(
        self,
        job: ScheduledJob,
        *,
        ok: bool,
        output: str = "",
        error: str = "",
    ) -> list[NotificationResult]:
        """Deliver notifications for a finished scheduled job."""
        status_label = "SUCCEEDED" if ok else "FAILED"
        title = f"[AgentsX Schedule] {job.name}: {status_label}"
        body = (output if ok else error or output).strip()[:1500]
        results: list[NotificationResult] = []

        for target in job.notify_urls:
            res = await self._send_target(target, title, body, ok=ok)
            results.append(res)

        if job.notify_os:
            os_ok = send_os_notification(title, body or status_label)
            results.append(NotificationResult(target="os://desktop", ok=os_ok))

        return results

    async def _send_target(
        self,
        target: str,
        title: str,
        body: str,
        *,
        ok: bool,
    ) -> NotificationResult:
        """Send one notification to an HTTP webhook or local file:// URI."""
        if target.startswith("file://"):
            local_path = Path(target[len("file://") :])
            try:
                local_path.parent.mkdir(parents=True, exist_ok=True)
                record = {
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "title": title,
                    "message": body,
                    "status": "success" if ok else "error",
                }
                with local_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False) + "\n")
                return NotificationResult(target=target, ok=True)
            except OSError as exc:
                return NotificationResult(target=target, ok=False, error=str(exc))

        payload = build_webhook_payload(target, title, body, ok=ok)
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.post(target, json=payload)
            is_ok = 200 <= resp.status_code < 300
            return NotificationResult(
                target=target,
                ok=is_ok,
                status_code=resp.status_code,
                error="" if is_ok else f"HTTP {resp.status_code}",
            )
        except httpx.HTTPError as exc:
            logger.warning("Webhook notification failed for %s: %s", target, exc)
            return NotificationResult(target=target, ok=False, error=str(exc))
