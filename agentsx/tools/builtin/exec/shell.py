"""Cross-platform shell execution and background process management tools."""

import asyncio
import contextvars
import os
import shutil
import subprocess
import sys
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from agentsx.config import get_settings
from agentsx.protocol.errors import PolicyError
from agentsx.security.path_guard import (
    get_workspace_cwd,
    reset_workspace_cwd,
    resolve_workspace_path,
    set_workspace_cwd,
)
from agentsx.security.sandbox import wrap_subprocess_command
from agentsx.tools import TOOLSET_EXEC, tool

_MAX_OUTPUT_LINES = 2000

__all__ = [
    "ManagedProcess",
    "ProcessManager",
    "bind_sandbox_mode",
    "get_process_manager",
    "get_sandbox_mode",
    "get_workspace_cwd",
    "reset_process_manager",
    "reset_sandbox_mode",
    "reset_workspace_cwd",
    "resolve_shell",
    "set_process_manager",
    "set_workspace_cwd",
    "tool_bash",
    "tool_bash_background",
    "tool_process_status",
    "tool_process_stop",
]


def _shell_flags(executable: str) -> list[str]:
    """Determine invocation flags for a shell executable."""
    stem = Path(executable).stem.lower()
    if stem in ("pwsh", "powershell"):
        return ["-NoProfile", "-NonInteractive", "-Command"]
    if stem == "cmd":
        return ["/c"]
    return ["-c"]


def resolve_shell(override: str = "") -> tuple[str, list[str]]:
    """Resolve the shell executable and command prefix flags.

    Resolution order:
        1. Explicit *override* or ``AGENTSX_SHELL`` setting.
        2. On Windows: ``pwsh`` -> ``powershell`` -> ``COMSPEC`` / ``cmd.exe``.
        3. On POSIX: ``$SHELL`` -> ``bash`` -> ``/bin/sh``.
    """
    configured = override.strip() or get_settings().shell.strip()
    if configured:
        resolved = shutil.which(configured) or configured
        return resolved, _shell_flags(resolved)

    if sys.platform == "win32":
        for candidate in ("pwsh", "powershell"):
            found = shutil.which(candidate)
            if found:
                return found, _shell_flags(found)
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return comspec, _shell_flags(comspec)

    env_shell = os.environ.get("SHELL", "").strip()
    if env_shell:
        return env_shell, _shell_flags(env_shell)
    bash_path = shutil.which("bash")
    if bash_path:
        return bash_path, _shell_flags(bash_path)
    return "/bin/sh", ["-c"]


def _resolve_cwd(cwd: str) -> tuple[str | None, str]:
    """Resolve effective working directory and optional validation error."""
    if cwd:
        cwd_path = resolve_workspace_path(cwd)
        if not cwd_path.is_dir():
            return None, f"Error: directory not found: {cwd}"
        return str(cwd_path), ""
    bound = get_workspace_cwd()
    if bound is not None and bound.is_dir():
        return str(bound), ""
    return None, ""


async def _run_command(
    command: str,
    timeout: int,
    cwd: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a shell command without blocking the event loop."""
    shell_exe, flags = resolve_shell()
    ws_path = Path(cwd) if cwd else get_workspace_cwd()
    mode = get_sandbox_mode()
    try:
        exec_bin, exec_args, child_env = wrap_subprocess_command(
            shell_exe,
            [*flags, command],
            workspace=ws_path,
            mode=mode,
        )
    except PolicyError as exc:
        return subprocess.CompletedProcess(
            args=command,
            returncode=1,
            stdout="",
            stderr=str(exc),
        )

    proc = await asyncio.create_subprocess_exec(
        exec_bin,
        *exec_args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=cwd,
        env=child_env,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        try:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass
        _close_proc_transport(proc)
        return subprocess.CompletedProcess(
            args=command,
            returncode=-1,
            stdout="",
            stderr=f"command timed out after {timeout}s",
        )

    _close_proc_transport(proc)
    return subprocess.CompletedProcess(
        args=command,
        returncode=proc.returncode or 0,
        stdout=stdout.decode(errors="replace"),
        stderr=stderr.decode(errors="replace"),
    )


def _close_proc_transport(proc: asyncio.subprocess.Process) -> None:
    """Close underlying asyncio pipe transport before loop teardown (Windows)."""
    transport = getattr(proc, "_transport", None)
    if transport is not None:
        close_fn = getattr(transport, "close", None)
        if callable(close_fn):
            close_fn()


@dataclass
class ManagedProcess:
    """Tracked background subprocess with bounded output buffering."""

    process_id: str
    command: str
    cwd: str | None
    proc: asyncio.subprocess.Process
    lines: deque[str] = field(default_factory=lambda: deque(maxlen=_MAX_OUTPUT_LINES))
    reader_tasks: list[asyncio.Task[None]] = field(default_factory=list)


class ProcessManager:
    """Manages background processes spawned by the agent."""

    def __init__(self) -> None:
        self._processes: dict[str, ManagedProcess] = {}

    async def start(self, command: str, cwd: str | None = None) -> str:
        """Start a command in the background and return its process ID."""
        shell_exe, flags = resolve_shell()
        ws_path = Path(cwd) if cwd else get_workspace_cwd()
        exec_bin, exec_args, child_env = wrap_subprocess_command(
            shell_exe,
            [*flags, command],
            workspace=ws_path,
            mode=get_sandbox_mode(),
        )
        proc = await asyncio.create_subprocess_exec(
            exec_bin,
            *exec_args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=child_env,
        )
        proc_id = f"proc_{uuid4().hex[:8]}"
        managed = ManagedProcess(
            process_id=proc_id,
            command=command,
            cwd=cwd,
            proc=proc,
        )
        if proc.stdout is not None:
            managed.reader_tasks.append(
                asyncio.create_task(self._drain_stream(proc.stdout, managed.lines, ""))
            )
        if proc.stderr is not None:
            managed.reader_tasks.append(
                asyncio.create_task(
                    self._drain_stream(proc.stderr, managed.lines, "[stderr] ")
                )
            )
        self._processes[proc_id] = managed
        return proc_id

    async def _drain_stream(
        self,
        stream: asyncio.StreamReader,
        buffer: deque[str],
        prefix: str,
    ) -> None:
        """Continuously drain lines from a subprocess stream into a ring buffer."""
        try:
            while True:
                raw = await stream.readline()
                if not raw:
                    break
                text = raw.decode(errors="replace").rstrip("\r\n")
                buffer.append(f"{prefix}{text}" if prefix else text)
        except asyncio.CancelledError:
            pass

    def get_status(self, process_id: str, tail_lines: int = 50) -> str:
        """Return formatted status and recent output lines for a background process."""
        managed = self._processes.get(process_id)
        if managed is None:
            return f"Error: unknown process ID '{process_id}'"

        rc = managed.proc.returncode
        state = "running" if rc is None else f"exited ({rc})"
        limit = max(1, tail_lines)
        recent = list(managed.lines)[-limit:]
        output = "\n".join(recent) if recent else "(no output yet)"
        return (
            f"Process: {process_id}\n"
            f"Command: {managed.command}\n"
            f"Status: {state}\n"
            f"--- output (last {len(recent)} lines) ---\n{output}"
        )

    async def stop(self, process_id: str) -> str:
        """Terminate a running background process."""
        managed = self._processes.get(process_id)
        if managed is None:
            return f"Error: unknown process ID '{process_id}'"

        if managed.proc.returncode is None:
            try:
                managed.proc.terminate()
                try:
                    await asyncio.wait_for(managed.proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    managed.proc.kill()
                    await managed.proc.wait()
            except ProcessLookupError:
                pass

        for task in managed.reader_tasks:
            if not task.done():
                task.cancel()
        if managed.reader_tasks:
            await asyncio.gather(*managed.reader_tasks, return_exceptions=True)

        _close_proc_transport(managed.proc)
        return f"Process '{process_id}' stopped (exit code {managed.proc.returncode})."

    async def cleanup_all(self) -> None:
        """Terminate and clean up all tracked background processes."""
        for proc_id in list(self._processes):
            await self.stop(proc_id)
        self._processes.clear()

    def list_processes(self) -> list[dict[str, object]]:
        """Return summary metadata for all tracked background processes."""
        return [
            {
                "id": p.process_id,
                "command": p.command,
                "running": p.proc.returncode is None,
                "returncode": p.proc.returncode,
            }
            for p in self._processes.values()
        ]


_PROCESS_MANAGER = ProcessManager()
_SCOPED_PROCESS_MANAGER: contextvars.ContextVar[ProcessManager | None] = (
    contextvars.ContextVar("agentsx_process_manager", default=None)
)
_SANDBOX_MODE_VAR: contextvars.ContextVar[str] = contextvars.ContextVar(
    "agentsx_sandbox_mode",
    default="",
)


def bind_sandbox_mode(mode: str) -> contextvars.Token[str]:
    """Bind an OS sandbox mode (``off``/``auto``/``strict``) in async context."""
    return _SANDBOX_MODE_VAR.set(mode)


def reset_sandbox_mode(token: contextvars.Token[str]) -> None:
    """Restore a previously bound sandbox mode ContextVar token."""
    _SANDBOX_MODE_VAR.reset(token)


def get_sandbox_mode() -> str:
    """Return active sandbox mode from ContextVar or global settings."""
    bound = _SANDBOX_MODE_VAR.get().strip()
    return bound or get_settings().sandbox_mode


def set_process_manager(
    manager: ProcessManager | None,
) -> contextvars.Token[ProcessManager | None]:
    """Bind a runtime-scoped ProcessManager for the current async context."""
    return _SCOPED_PROCESS_MANAGER.set(manager)


def reset_process_manager(token: contextvars.Token[ProcessManager | None]) -> None:
    """Restore a previously bound ProcessManager token."""
    _SCOPED_PROCESS_MANAGER.reset(token)


def get_process_manager() -> ProcessManager:
    """Return the scoped ProcessManager if bound, else the global fallback."""
    scoped = _SCOPED_PROCESS_MANAGER.get()
    return scoped if scoped is not None else _PROCESS_MANAGER


@tool(
    description="Execute a shell command and return its output.", toolset=TOOLSET_EXEC
)
async def tool_bash(
    command: str,
    description: str = "",
    timeout: int = 0,
    cwd: str = "",
) -> str:
    """Run a shell command.

    Args:
        command: The command to execute.
        description: Brief description of what the command does.
        timeout: Timeout in seconds (0 = use AGENTSX_EXEC_TIMEOUT, default 120s).
        cwd: Optional directory to execute the command in.

    Returns:
        Combined stdout and stderr.
    """
    resolved_cwd, err = _resolve_cwd(cwd)
    if err:
        return err

    effective_timeout = timeout if timeout > 0 else get_settings().exec_timeout
    result = await _run_command(command, effective_timeout, cwd=resolved_cwd)

    output = result.stdout
    if result.stderr:
        output += "\n--- stderr ---\n" + result.stderr

    output = output.strip()
    if not output:
        return f"Command completed (exit code {result.returncode})"

    return f"Exit code: {result.returncode}\n{output}"


@tool(
    description="Start a long-running shell command in the background.",
    toolset=TOOLSET_EXEC,
)
async def tool_bash_background(
    command: str,
    description: str = "",
    cwd: str = "",
) -> str:
    """Start a command asynchronously and return its background process ID.

    Args:
        command: The shell command to start.
        description: Brief description of the background job.
        cwd: Optional directory to execute the command in.

    Returns:
        Process identifier for querying status or stopping later.
    """
    resolved_cwd, err = _resolve_cwd(cwd)
    if err:
        return err

    proc_id = await get_process_manager().start(command, cwd=resolved_cwd)
    return f"Started background process '{proc_id}' for command: {command}"


@tool(
    description="Check status and recent output of a background process.",
    toolset=TOOLSET_EXEC,
)
def tool_process_status(process_id: str, tail_lines: int = 50) -> str:
    """Inspect a background process's state and trailing output lines.

    Args:
        process_id: Identifier returned by ``tool_bash_background``.
        tail_lines: Number of recent output lines to return.

    Returns:
        Formatted status and output excerpt.
    """
    return get_process_manager().get_status(process_id, tail_lines=tail_lines)


@tool(
    description="Stop a running background process.",
    toolset=TOOLSET_EXEC,
)
async def tool_process_stop(process_id: str) -> str:
    """Terminate a background process started via ``tool_bash_background``.

    Args:
        process_id: Identifier returned by ``tool_bash_background``.

    Returns:
        Confirmation message with exit code.
    """
    return await get_process_manager().stop(process_id)
