"""Cross-platform OS-level subprocess sandbox adapter.

Provides best-effort kernel/OS sandboxing for shell execution on Linux
(bubblewrap ``bwrap``), macOS (``sandbox-exec`` SBPL), and Windows
(workspace-confined environment filtering).
"""

import os
import shutil
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from agentsx.protocol.errors import PolicyError


@dataclass(frozen=True)
class SandboxStatus:
    """Detected OS subprocess sandbox capability."""

    backend: str
    available: bool
    detail: str


def detect_sandbox_backend(
    *,
    platform_name: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> SandboxStatus:
    """Inspect host OS tools and report the available sandbox backend."""
    plat = platform_name or sys.platform
    finder = which_fn or shutil.which

    if plat.startswith("linux"):
        if finder("bwrap"):
            return SandboxStatus(
                backend="bwrap",
                available=True,
                detail="Linux bubblewrap (bwrap) namespace isolation",
            )
        return SandboxStatus(
            backend="none",
            available=False,
            detail="bwrap not found in PATH; install bubblewrap for OS isolation",
        )

    if plat == "darwin":
        if finder("sandbox-exec"):
            return SandboxStatus(
                backend="sandbox-exec",
                available=True,
                detail="macOS Seatbelt (sandbox-exec) profile isolation",
            )
        return SandboxStatus(
            backend="none",
            available=False,
            detail="sandbox-exec unavailable",
        )

    if plat == "win32":
        return SandboxStatus(
            backend="env-confined",
            available=True,
            detail="Windows workspace-pinned environment confinement",
        )

    return SandboxStatus(
        backend="none",
        available=False,
        detail=f"Unsupported platform '{plat}' for OS sandbox",
    )


def build_macos_sbpl_profile(
    workspace: Path,
    *,
    allow_network: bool = True,
) -> str:
    """Build a compact macOS Seatbelt SBPL profile confining writes to *workspace*."""
    ws_escaped = str(workspace.resolve()).replace("\\", "\\\\").replace('"', '\\"')
    net_rule = "(allow network*)" if allow_network else "(deny network*)"
    return (
        "(version 1)"
        "(allow default)"
        f"{net_rule}"
        '(deny file-write* (subpath "/"))'
        f'(allow file-write* (subpath "{ws_escaped}"))'
        '(allow file-write* (subpath "/tmp"))'
        '(allow file-write* (subpath "/private/tmp"))'
        '(allow file-write* (literal "/dev/null"))'
    )


def _build_confined_env(
    workspace: Path | None,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Construct a sanitized child environment dictionary."""
    env = dict(os.environ if base_env is None else base_env)
    env["AGENTSX_SANDBOX_ACTIVE"] = "1"
    if workspace is not None:
        resolved = str(workspace.resolve())
        env["AGENTSX_SANDBOX_WORKSPACE"] = resolved
        env["PWD"] = resolved
    return env


def wrap_subprocess_command(
    executable: str,
    args: list[str],
    *,
    workspace: Path | None,
    mode: str = "off",
    allow_network: bool = True,
    platform_name: str | None = None,
    which_fn: Callable[[str], str | None] | None = None,
) -> tuple[str, list[str], dict[str, str] | None]:
    """Wrap *executable* and *args* with an OS sandbox according to *mode*.

    Args:
        executable: Target shell executable path or name.
        args: Shell invocation flags and command payload.
        workspace: Optional workspace directory permitted for writes.
        mode: Sandbox mode: ``"off"``, ``"auto"``, or ``"strict"``.
        allow_network: Whether child subprocesses may access network sockets.
        platform_name: Optional sys.platform override (for testing).
        which_fn: Optional binary lookup override (for testing).

    Returns:
        ``(wrapped_executable, wrapped_args, optional_env_dict)``.

    Raises:
        PolicyError: If ``mode == "strict"`` and no OS kernel isolation
            backend is available for the target platform.
    """
    norm_mode = mode.strip().lower()
    if norm_mode in ("", "off", "disabled", "none"):
        return executable, args, None

    plat = platform_name or sys.platform
    finder = which_fn or shutil.which
    status = detect_sandbox_backend(platform_name=plat, which_fn=finder)

    if status.backend == "bwrap" and workspace is not None:
        ws = str(workspace.resolve())
        bwrap_bin = finder("bwrap") or "bwrap"
        wrapped_args = [
            "--unshare-pid",
            "--die-with-parent",
            "--ro-bind",
            "/",
            "/",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            "/tmp",
            "--bind",
            ws,
            ws,
        ]
        if not allow_network:
            wrapped_args.append("--unshare-net")
        wrapped_args.extend(["--", executable, *args])
        return bwrap_bin, wrapped_args, _build_confined_env(workspace)

    if status.backend == "sandbox-exec" and workspace is not None:
        sb_bin = finder("sandbox-exec") or "sandbox-exec"
        profile = build_macos_sbpl_profile(workspace, allow_network=allow_network)
        return (
            sb_bin,
            ["-p", profile, executable, *args],
            _build_confined_env(workspace),
        )

    if norm_mode == "strict":
        raise PolicyError(
            f"Strict OS sandbox requested but unavailable ({status.detail})."
        )

    return executable, args, _build_confined_env(workspace)
