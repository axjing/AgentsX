"""Proactive code verification and syntax quality gate.

Automatically inspects files modified by the agent (e.g. Python syntax,
JSON validity) to catch errors immediately and steer self-healing before
completing the task.
"""

import ast
import asyncio
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class QualityCheckResult:
    """Result of proactive verification on a single file."""

    path: Path
    is_valid: bool
    file_type: str
    error_message: str = ""


class ProactiveQualityGate:
    """Proactively verifies file modifications for syntax/structural integrity."""

    def verify_file(self, path: str | Path) -> QualityCheckResult:
        """Verify the syntax or format of a modified file.

        Args:
            path: Target file path to check.

        Returns:
            QualityCheckResult containing validation status.
        """
        target = Path(path)
        if not target.is_file():
            return QualityCheckResult(
                path=target,
                is_valid=True,
                file_type="unknown",
            )

        suffix = target.suffix.lower()

        if suffix == ".py":
            return self._verify_python(target)
        if suffix == ".json":
            return self._verify_json(target)

        return QualityCheckResult(
            path=target,
            is_valid=True,
            file_type=suffix or "plain",
        )

    def _verify_python(self, path: Path) -> QualityCheckResult:
        """Verify Python syntax using standard ast.parse."""
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
            ast.parse(content, filename=str(path))
            return QualityCheckResult(path=path, is_valid=True, file_type="python")
        except SyntaxError as exc:
            line = exc.lineno or 0
            offset = exc.offset or 0
            msg = exc.msg or "syntax error"
            error_desc = f"line {line}, col {offset}: {msg}"
            return QualityCheckResult(
                path=path,
                is_valid=False,
                file_type="python",
                error_message=error_desc,
            )
        except OSError as exc:
            return QualityCheckResult(
                path=path,
                is_valid=False,
                file_type="python",
                error_message=str(exc),
            )

    def _verify_json(self, path: Path) -> QualityCheckResult:
        """Verify JSON validity using json.loads."""
        try:
            content = path.read_text(encoding="utf-8", errors="replace")
            json.loads(content)
            return QualityCheckResult(path=path, is_valid=True, file_type="json")
        except json.JSONDecodeError as exc:
            error_desc = f"line {exc.lineno}, col {exc.colno}: {exc.msg}"
            return QualityCheckResult(
                path=path,
                is_valid=False,
                file_type="json",
                error_message=error_desc,
            )
        except OSError as exc:
            return QualityCheckResult(
                path=path,
                is_valid=False,
                file_type="json",
                error_message=str(exc),
            )

    def verify_tool_call(
        self,
        tool_name: str,
        arguments: dict[str, object],
    ) -> QualityCheckResult | None:
        """Inspect a file modification tool call and verify target if applicable.

        Args:
            tool_name: Name of tool executed.
            arguments: Arguments passed to the tool.

        Returns:
            QualityCheckResult if target was verified, else None.
        """
        if tool_name not in ("tool_file_write", "tool_file_edit"):
            return None

        path_val = arguments.get("path")
        if not path_val or not isinstance(path_val, str):
            return None

        return self.verify_file(path_val)


def detect_project_verify_command(workspace: Path | None = None) -> str | None:
    """Detect the default non-interactive test/verification command for a project."""
    root = workspace or Path.cwd()
    if (root / "pyproject.toml").is_file() or (root / "pytest.ini").is_file():
        return "uv run pytest -q" if shutil.which("uv") else "pytest -q"
    if (root / "package.json").is_file():
        return "npm test"
    if (root / "Cargo.toml").is_file():
        return "cargo test"
    if (root / "go.mod").is_file():
        return "go test ./..."
    return None


_DIAGNOSTIC_LINE_RE = re.compile(
    r"(?:^\s*FAILED\b|:\d+:(?:\d+:)?\s*(?:error|warning)|"
    r"\berror TS\d+:|\b(?:SyntaxError|TypeError|AssertionError|NameError)\b)",
    re.IGNORECASE,
)


def extract_diagnostic_summary(output: str, limit: int = 30) -> str:
    """Extract high-signal file:line error/failure lines from tool output."""
    lines = [ln.rstrip() for ln in output.splitlines() if ln.strip()]
    if not lines:
        return ""
    matched = [ln for ln in lines if _DIAGNOSTIC_LINE_RE.search(ln)]
    if matched:
        clipped = matched[: max(1, limit)]
        if len(matched) > len(clipped):
            clipped.append(f"... (+{len(matched) - len(clipped)} more diagnostics)")
        return "\n".join(clipped)
    if len(output) > 1500:
        return output[:400] + "\n...[truncated]...\n" + output[-1000:]
    return output


async def run_completion_verification(
    workspace: Path | None = None,
    command: str = "",
    timeout: int = 60,
) -> tuple[bool, str]:
    """Run project verification suite asynchronously before declaring completion."""
    root = workspace or Path.cwd()
    cmd = command.strip() or (detect_project_verify_command(root) or "")
    if not cmd:
        return True, "No verification command detected."

    proc = await asyncio.create_subprocess_shell(
        cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(root),
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass
        return False, f"Verification '{cmd}' timed out after {timeout}s."

    raw_combined = (
        stdout.decode(errors="replace") + "\n" + stderr.decode(errors="replace")
    ).strip()
    ok = proc.returncode == 0
    combined = (
        extract_diagnostic_summary(raw_combined)
        if not ok
        else (raw_combined[-1200:] if len(raw_combined) > 1200 else raw_combined)
    )
    return ok, f"[{cmd}] exit={proc.returncode}\n{combined}".strip()
