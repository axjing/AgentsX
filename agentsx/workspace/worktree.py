"""Isolated git worktree session helper for safe code experimentation."""

import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4


@dataclass
class WorktreeInfo:
    """Metadata describing an active temporary git worktree."""

    repo_root: Path
    worktree_path: Path
    branch_name: str


class WorktreeSession:
    """Manages an isolated git worktree directory for safe agent edits."""

    def __init__(self, repo_root: Path | None = None) -> None:
        self._repo_root = (repo_root or Path.cwd()).resolve()
        self._info: WorktreeInfo | None = None

    @property
    def info(self) -> WorktreeInfo | None:
        """Active worktree metadata, if created."""
        return self._info

    def enter(self) -> WorktreeInfo:
        """Create a temporary branch and git worktree directory."""
        top_proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=str(self._repo_root),
            capture_output=True,
            text=True,
        )
        if top_proc.returncode != 0:
            raise RuntimeError(
                f"Directory '{self._repo_root}' is not inside a git repository."
            )

        actual_root = Path(top_proc.stdout.strip()).resolve()
        suffix = uuid4().hex[:8]
        branch_name = f"agentsx-wt-{suffix}"
        wt_dir = Path(tempfile.mkdtemp(prefix=f"agentsx_wt_{suffix}_"))

        add_proc = subprocess.run(
            ["git", "worktree", "add", "-b", branch_name, str(wt_dir)],
            cwd=str(actual_root),
            capture_output=True,
            text=True,
        )
        if add_proc.returncode != 0:
            shutil.rmtree(wt_dir, ignore_errors=True)
            raise RuntimeError(
                f"Failed to create git worktree: {add_proc.stderr.strip()}"
            )

        self._info = WorktreeInfo(
            repo_root=actual_root,
            worktree_path=wt_dir,
            branch_name=branch_name,
        )
        return self._info

    def get_diff_stat(self) -> str:
        """Return ``git status --short`` summary inside the worktree."""
        if self._info is None:
            return ""
        proc = subprocess.run(
            ["git", "status", "--short"],
            cwd=str(self._info.worktree_path),
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()

    def cleanup(self, *, keep_branch: bool = False) -> None:
        """Remove the temporary worktree directory (and optionally its branch)."""
        if self._info is None:
            return
        info = self._info
        self._info = None
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(info.worktree_path)],
            cwd=str(info.repo_root),
            capture_output=True,
            text=True,
        )
        if info.worktree_path.exists():
            shutil.rmtree(info.worktree_path, ignore_errors=True)
        if not keep_branch:
            subprocess.run(
                ["git", "branch", "-D", info.branch_name],
                cwd=str(info.repo_root),
                capture_output=True,
                text=True,
            )
