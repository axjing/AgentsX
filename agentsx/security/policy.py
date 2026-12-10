"""Security policy — tool-level access control.

Three-tier decision model inspired by Codex CLI:
    - ``ALLOW``: Execute without confirmation.
    - ``PROMPT``: Ask the user before executing (safe default).
    - ``FORBIDDEN``: Block execution unconditionally.

Rules are evaluated with ``fnmatch`` against a combined
``"tool_name:{json_args}"`` pattern.  More specific rules match first.
"""

import json
import re
import shlex
from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path

from agentsx.config import get_settings
from agentsx.protocol.messages import Decision
from agentsx.security.command_guard import CommandGuard, ThreatLevel
from agentsx.security.path_guard import (
    PathGuard,
    is_subpath,
    resolve_workspace_path,
)
from agentsx.security.saved_rules import SavedRulesStore

_CMD_TRAVERSAL_RE = re.compile(r"(?:^|[\s\"'])\.\.(?:[/\\]|$)")
_SHELL_CHAIN_RE = re.compile(r"[;&|`<>]|\$\(")

_SAFE_SINGLE_CMDS = frozenset(
    {
        "ls",
        "dir",
        "pwd",
        "echo",
        "cat",
        "head",
        "tail",
        "wc",
        "which",
        "where",
        "pytest",
        "mypy",
        "ruff",
    }
)
_SAFE_TWO_TOKEN_CMDS = frozenset(
    {
        ("git", "status"),
        ("git", "diff"),
        ("git", "log"),
        ("git", "branch"),
        ("git", "show"),
        ("ruff", "check"),
        ("uv", "run"),
        ("python", "-m"),
        ("python", "--version"),
    }
)


def is_safe_readonly_command(command: str) -> bool:
    """Return True if *command* is a single unchained read-only/verification cmd."""
    stripped = command.strip()
    if not stripped or _SHELL_CHAIN_RE.search(stripped):
        return False
    try:
        tokens = shlex.split(stripped, posix=True)
    except ValueError:
        return False
    if not tokens:
        return False
    head = Path(tokens[0]).stem.lower()
    if head in _SAFE_SINGLE_CMDS:
        return True
    if len(tokens) >= 2 and (head, tokens[1].lower()) in _SAFE_TWO_TOKEN_CMDS:
        if (head, tokens[1].lower()) == ("uv", "run"):
            return len(tokens) >= 3 and tokens[2].lower() in (
                "pytest",
                "ruff",
                "mypy",
            )
        if (head, tokens[1].lower()) == ("python", "-m"):
            return len(tokens) >= 3 and tokens[2].lower() in (
                "pytest",
                "mypy",
                "ruff",
            )
        return True
    return False


@dataclass
class Rule:
    """A single security rule.

    The ``pattern`` is matched (via ``fnmatch``) against a combined string
    ``"tool_name:{json_args}"``.  Examples::

        Rule("tool_file_read:*", Decision.ALLOW)            # all read calls allowed
        Rule("tool_bash:rm *", Decision.FORBIDDEN)     # rm forbidden in bash
        Rule("*", Decision.PROMPT)                 # everything else: prompt
    """

    pattern: str
    decision: Decision


class ExecutionPolicy:
    """Tool-call access policy.

    Usage::

        policy = ExecutionPolicy.default()
        decision = policy.evaluate("tool_file_read", {"path": "/tmp/a.txt"})
        # → Decision.ALLOW
    """

    def __init__(
        self,
        rules: list[Rule] | None = None,
        default_decision: Decision = Decision.PROMPT,
        allowed_dirs: list[Path] | None = None,
        saved_rules_store: SavedRulesStore | None = None,
        allow_safe_readonly_commands: bool = False,
    ) -> None:
        self.rules = rules or []
        self._default = default_decision
        self._allowed_dirs = [d.resolve() for d in (allowed_dirs or [])]
        self._saved_store: SavedRulesStore | None = saved_rules_store
        self._allow_safe_readonly_commands = allow_safe_readonly_commands
        self._command_guard = CommandGuard()
        self._path_guards = [PathGuard(workspace=d) for d in self._allowed_dirs]

    @property
    def saved_rules_store(self) -> SavedRulesStore | None:
        """Attached persistent SavedRulesStore, if any."""
        return self._saved_store

    def evaluate(
        self,
        tool_name: str,
        tool_args: dict[str, object] | None = None,
    ) -> Decision:
        """Evaluate a tool call against the rule list.

        Evaluation order:
        1. Path guard (allowed_dirs) — FORBIDDEN if outside.
        1.5 Command guard — FORBIDDEN if dangerous command.
        2. Saved user rules (always allow/deny) — highest priority.
        3. Built-in rules (fnmatch patterns).
        4. Default decision.

        Args:
            tool_name: The tool's name (e.g. ``"tool_file_read"``, ``"tool_bash"``).
            tool_args: The arguments dict passed to the tool.

        Returns:
            ``ALLOW``, ``PROMPT``, or ``FORBIDDEN``.
        """
        # 1. Path guard
        if self._allowed_dirs and tool_name in (
            "tool_file_read",
            "tool_file_write",
            "tool_file_edit",
            "tool_file_delete",
            "tool_file_glob",
            "tool_file_grep",
            "tool_list_dir",
            "tool_bash",
            "tool_bash_background",
        ):
            if not self._check_path_allowed(tool_name, tool_args or {}):
                return Decision.FORBIDDEN

        # 1.5 Command guard for shell/subprocess execution
        if tool_name in ("tool_bash", "tool_bash_background", "tool_mcp_call"):
            cmd = str(
                (tool_args or {}).get(
                    "server_command" if tool_name == "tool_mcp_call" else "command",
                    "",
                )
            )
            if cmd:
                cmd_check = self._command_guard.check(cmd)
                if cmd_check.level in (
                    ThreatLevel.FORBIDDEN,
                    ThreatLevel.DANGEROUS,
                ):
                    return Decision.FORBIDDEN
                if (
                    self._allow_safe_readonly_commands
                    and tool_name == "tool_bash"
                    and cmd_check.level == ThreatLevel.SAFE
                    and is_safe_readonly_command(cmd)
                ):
                    return Decision.ALLOW

        # 2. Saved user rules (persistent allow/deny)
        if self._saved_store is not None:
            path_val = str((tool_args or {}).get("path", ""))
            saved = self._saved_store.evaluate(tool_name, path_val)
            if saved is not None:
                return saved

        # 3. Built-in rules
        args_str = json.dumps(tool_args or {}, sort_keys=True)
        combined = f"{tool_name}:{args_str}"
        for rule in self.rules:
            if fnmatch(combined, rule.pattern):
                return rule.decision

        # 4. Default
        return self._default

    def _check_path_allowed(
        self,
        tool_name: str,
        tool_args: dict[str, object],
    ) -> bool:
        """Check if the target path is within allowed directories."""
        if tool_name in ("tool_bash", "tool_bash_background"):
            cwd_val = tool_args.get("cwd", "")
            if cwd_val and isinstance(cwd_val, str):
                target_cwd = Path(cwd_val)
                if not any(
                    guard.check(target_cwd).is_safe for guard in self._path_guards
                ):
                    return False
            cmd_val = str(tool_args.get("command", ""))
            if cmd_val and _CMD_TRAVERSAL_RE.search(cmd_val):
                return False
            return True

        path_val = tool_args.get("path", "")
        if not path_val:
            path_val = tool_args.get("root", "")
        if not path_val or not isinstance(path_val, str):
            return True
        target = resolve_workspace_path(path_val)
        return any(guard.check(target).is_safe for guard in self._path_guards)

    @classmethod
    def default(
        cls,
        allowed_dirs: list[Path] | None = None,
        default_decision: Decision | None = None,
        *,
        use_saved_rules: bool = True,
        saved_rules_store: SavedRulesStore | None = None,
    ) -> "ExecutionPolicy":
        """Factory: a sensible default policy.

        Read-only tools are allowed automatically.
        Mutating / shell tools require user confirmation.
        """
        if default_decision is None:
            cfg_default = get_settings().policy_default.lower()
            if cfg_default == "allow":
                default_decision = Decision.ALLOW
            elif cfg_default == "forbidden":
                default_decision = Decision.FORBIDDEN
            else:
                default_decision = Decision.PROMPT

        store = saved_rules_store
        if store is None and use_saved_rules:
            store = SavedRulesStore()

        return cls(
            rules=[
                Rule("tool_file_read:*", Decision.ALLOW),
                Rule("tool_file_glob:*", Decision.ALLOW),
                Rule("tool_file_grep:*", Decision.ALLOW),
                Rule("tool_list_dir:*", Decision.ALLOW),
                Rule("tool_repo_outline:*", Decision.ALLOW),
                Rule("tool_request_toolset:*", Decision.ALLOW),
                Rule("tool_web_fetch:*", Decision.ALLOW),
                Rule("tool_web_search:*", Decision.ALLOW),
                Rule("tool_process_status:*", Decision.ALLOW),
                Rule("tool_use_skill:*", Decision.ALLOW),
                Rule("tool_read_skill_resource:*", Decision.ALLOW),
                Rule("tool_plan:*", Decision.ALLOW),
                Rule("tool_remember:*", Decision.ALLOW),
                Rule("tool_file_write:*", Decision.PROMPT),
                Rule("tool_file_edit:*", Decision.PROMPT),
                Rule("tool_file_delete:*", Decision.PROMPT),
                Rule("tool_bash:*", Decision.PROMPT),
                Rule("tool_bash_background:*", Decision.PROMPT),
                Rule("tool_process_stop:*", Decision.PROMPT),
                Rule("tool_create_skill:*", Decision.PROMPT),
                Rule("tool_schedule:*", Decision.PROMPT),
                Rule("tool_mcp_call:*", Decision.PROMPT),
                Rule("mcp_*:*", Decision.PROMPT),
            ],
            default_decision=default_decision,
            allowed_dirs=allowed_dirs,
            saved_rules_store=store,
        )

    @classmethod
    def reversible(
        cls,
        allowed_dirs: list[Path] | None = None,
        *,
        use_saved_rules: bool = True,
        saved_rules_store: SavedRulesStore | None = None,
    ) -> "ExecutionPolicy":
        """Factory for reversible autonomy inside confined workspace boundaries.

        Workspace-confined file mutations (protected by pre-mutation snapshots)
        and verified read-only shell commands are allowed without prompts;
        state-changing shell commands, external MCP calls, and skill/schedule
        mutations still require confirmation.
        """
        store = saved_rules_store
        if store is None and use_saved_rules:
            store = SavedRulesStore()

        confined = allowed_dirs if allowed_dirs is not None else [Path.cwd().resolve()]
        return cls(
            rules=[
                Rule("tool_file_read:*", Decision.ALLOW),
                Rule("tool_file_glob:*", Decision.ALLOW),
                Rule("tool_file_grep:*", Decision.ALLOW),
                Rule("tool_list_dir:*", Decision.ALLOW),
                Rule("tool_repo_outline:*", Decision.ALLOW),
                Rule("tool_request_toolset:*", Decision.ALLOW),
                Rule("tool_web_fetch:*", Decision.ALLOW),
                Rule("tool_web_search:*", Decision.ALLOW),
                Rule("tool_process_status:*", Decision.ALLOW),
                Rule("tool_use_skill:*", Decision.ALLOW),
                Rule("tool_read_skill_resource:*", Decision.ALLOW),
                Rule("tool_plan:*", Decision.ALLOW),
                Rule("tool_remember:*", Decision.ALLOW),
                Rule("tool_file_write:*", Decision.ALLOW),
                Rule("tool_file_edit:*", Decision.ALLOW),
                Rule("tool_file_delete:*", Decision.ALLOW),
                Rule("tool_bash:*", Decision.PROMPT),
                Rule("tool_bash_background:*", Decision.PROMPT),
                Rule("tool_process_stop:*", Decision.PROMPT),
                Rule("tool_create_skill:*", Decision.PROMPT),
                Rule("tool_schedule:*", Decision.PROMPT),
                Rule("tool_mcp_call:*", Decision.PROMPT),
                Rule("mcp_*:*", Decision.PROMPT),
            ],
            default_decision=Decision.PROMPT,
            allowed_dirs=confined,
            saved_rules_store=store,
            allow_safe_readonly_commands=True,
        )


__all__ = [
    "Decision",
    "ExecutionPolicy",
    "Rule",
    "is_subpath",
]
