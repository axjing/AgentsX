"""Autonomous Recursive Self-Improvement (RSI) crystallizer.

Automatically observes failure-and-recovery patterns in tool execution
trajectories and crystallizes actionable rules into persistent memory
without requiring manual user intervention.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from agentsx.protocol import ToolResult

_META_SUFFIX_RE = re.compile(r"\s*\[source=[^\]]+\]\s*$")


def _normalize_rule_key(line: str) -> str:
    """Normalize a bullet rule line for duplicate detection."""
    stripped = line.strip()
    if stripped.startswith("- "):
        stripped = stripped[2:]
    stripped = _META_SUFFIX_RE.sub("", stripped)
    return " ".join(stripped.split()).lower()


def append_memory_rule(
    rule_text: str,
    *,
    workspace_root: Path | None = None,
    scope: str = "project",
    source: str = "rsi",
) -> tuple[bool, Path]:
    """Append a normalized, deduplicated rule locally to memory.md.

    Returns:
        ``(written, target_path)`` where *written* is False if already present.
    """
    clean = " ".join(rule_text.strip().splitlines())
    if not clean:
        target = (
            Path.home() / ".agentsx" / "memory.md"
            if scope.strip().lower() == "global"
            else (workspace_root or Path.cwd()) / ".agentsx" / "memory.md"
        )
        return False, target

    norm_scope = scope.strip().lower()
    if norm_scope == "global":
        memory_path = Path.home() / ".agentsx" / "memory.md"
    else:
        memory_path = (workspace_root or Path.cwd()) / ".agentsx" / "memory.md"

    memory_path.parent.mkdir(parents=True, exist_ok=True)
    existing_lines: list[str] = []
    if memory_path.is_file():
        existing_lines = memory_path.read_text(encoding="utf-8").splitlines()

    candidate_key = _normalize_rule_key(clean)
    if any(_normalize_rule_key(line) == candidate_key for line in existing_lines):
        return False, memory_path

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    rule_line = f"- {clean} [source={source}, date={stamp}]"
    with memory_path.open("a", encoding="utf-8") as f:
        if existing_lines and existing_lines[-1] != "":
            f.write("\n")
        f.write(f"{rule_line}\n")
    return True, memory_path


def prune_memory_file(memory_path: Path, max_entries: int = 80) -> int:
    """Deduplicate and bound bullet entries in a local memory markdown file.

    Returns:
        Number of duplicate or excess lines removed.
    """
    if not memory_path.is_file():
        return 0
    lines = memory_path.read_text(encoding="utf-8").splitlines()
    if not lines:
        return 0

    headers: list[str] = []
    seen: set[str] = set()
    kept_rules: list[str] = []
    removed = 0

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("- "):
            key = _normalize_rule_key(stripped)
            if not key or key in seen:
                removed += 1
                continue
            seen.add(key)
            kept_rules.append(stripped)
        else:
            headers.append(line)

    if max_entries > 0 and len(kept_rules) > max_entries:
        overflow = len(kept_rules) - max_entries
        removed += overflow
        kept_rules = kept_rules[-max_entries:]

    if removed > 0:
        rebuilt = [*headers, *kept_rules]
        memory_path.write_text("\n".join(rebuilt) + "\n", encoding="utf-8")
    return removed


@dataclass(frozen=True)
class CrystallizedRule:
    """A rule automatically synthesized from recovered execution failures."""

    rule: str
    source_tool: str
    failure_reason: str
    scope: str = "project"


class AutonomousCrystallizer:
    """Detects recovered failures and crystallizes learned rules to memory."""

    def __init__(self, workspace_root: Path | None = None) -> None:
        self._workspace_root = workspace_root or Path.cwd()
        self._pending_failures: dict[str, tuple[dict[str, object], str]] = {}
        self._crystallized_rules: list[CrystallizedRule] = []

    @property
    def crystallized_rules(self) -> list[CrystallizedRule]:
        """Rules crystallized during this session."""
        return list(self._crystallized_rules)

    def record_tool_result(
        self,
        tool_name: str,
        arguments: dict[str, object],
        result: ToolResult,
    ) -> CrystallizedRule | None:
        """Observe a tool execution result and crystallize rules on recovery.

        Args:
            tool_name: Name of tool executed.
            arguments: Arguments passed to the tool.
            result: The resulting ToolResult.

        Returns:
            CrystallizedRule if a recovery pattern was recognized and saved,
            else None.
        """
        key = self._get_tool_target_key(tool_name, arguments)

        if result.is_error:
            # Store failure state for this tool target
            self._pending_failures[key] = (arguments, result.content)
            return None

        if result.is_success and key in self._pending_failures:
            # Recovered from previous failure! Synthesize learned rule.
            failed_args, err_content = self._pending_failures.pop(key)
            rule = self._synthesize_rule(
                tool_name=tool_name,
                failed_args=failed_args,
                success_args=arguments,
                error_message=err_content,
            )
            if rule is not None:
                self._persist_rule(rule)
                self._crystallized_rules.append(rule)
                return rule

        return None

    def _get_tool_target_key(
        self,
        tool_name: str,
        arguments: dict[str, object],
    ) -> str:
        """Create a correlation key to match failed and recovered attempts."""
        if tool_name in ("tool_file_edit", "tool_file_write", "tool_file_read"):
            return f"{tool_name}:{arguments.get('path', '')}"
        if tool_name == "tool_bash":
            cmd = str(arguments.get("command", ""))
            tokens = cmd.strip().split()
            # Correlate commands operating on a specific script/file
            if len(tokens) > 1:
                return f"tool_bash:target:{tokens[1]}"
            base_cmd = tokens[0] if tokens else "bash"
            return f"tool_bash:{base_cmd}"
        return tool_name

    def _synthesize_rule(
        self,
        tool_name: str,
        failed_args: dict[str, object],
        success_args: dict[str, object],
        error_message: str,
    ) -> CrystallizedRule | None:
        """Derive an actionable rule from failure and successful recovery."""
        err_lower = error_message.lower()

        if tool_name == "tool_file_edit":
            path = str(success_args.get("path", ""))
            if "matches" in err_lower and "locations" in err_lower:
                return CrystallizedRule(
                    rule=(
                        f"When editing '{path}', include sufficient surrounding "
                        "context lines to avoid multi-match ambiguity."
                    ),
                    source_tool=tool_name,
                    failure_reason="ambiguous multi-match",
                )
            if "not found" in err_lower:
                return CrystallizedRule(
                    rule=(
                        f"When modifying '{path}', verify target file content "
                        "and exact line formatting first before replacing."
                    ),
                    source_tool=tool_name,
                    failure_reason="target string not found",
                )

        if tool_name == "tool_bash":
            failed_cmd = str(failed_args.get("command", ""))
            success_cmd = str(success_args.get("command", ""))

            if "not found" in err_lower or "is not recognized" in err_lower:
                failed_bin = failed_cmd.strip().split()[0] if failed_cmd.strip() else ""
                success_bin = (
                    success_cmd.strip().split()[0] if success_cmd.strip() else ""
                )
                if failed_bin and success_bin and failed_bin != success_bin:
                    return CrystallizedRule(
                        rule=(
                            f"Command '{failed_bin}' is unavailable on this host; "
                            f"use '{success_bin}' instead."
                        ),
                        source_tool=tool_name,
                        failure_reason=f"command {failed_bin} not found",
                    )

            if "syntax error" in err_lower or "unknown option" in err_lower:
                return CrystallizedRule(
                    rule=(
                        f"Avoid command syntax '{failed_cmd}'; "
                        f"prefer verified command '{success_cmd}'."
                    ),
                    source_tool=tool_name,
                    failure_reason="command syntax or option failure",
                )

        return None

    def _persist_rule(self, rule: CrystallizedRule) -> None:
        """Append the synthesized rule to the local project memory file."""
        try:
            append_memory_rule(
                rule.rule,
                workspace_root=self._workspace_root,
                scope=rule.scope,
                source="rsi",
            )
        except OSError:
            pass
