"""Memory tool for saving persistent project rules and lessons.

Inspired by Claude Code CLAUDE.md / Memory crystallization.
"""

from pathlib import Path

from agentsx.agent.crystallizer import append_memory_rule
from agentsx.tools import TOOLSET_ORCHESTRATION, tool
from agentsx.tools.builtin.exec.shell import get_workspace_cwd


def _get_memory_path(scope: str) -> Path:
    """Resolve the memory markdown file path according to scope."""
    if scope.strip().lower() == "global":
        return Path.home() / ".agentsx" / "memory.md"
    base = get_workspace_cwd() or Path.cwd()
    return base / ".agentsx" / "memory.md"


@tool(
    description="Save a key project convention, rule, or learned lesson to memory.",
    toolset=TOOLSET_ORCHESTRATION,
)
def tool_remember(fact: str, scope: str = "project") -> str:
    """Save a persistent rule or lesson to memory.

    Args:
        fact: The validated rule, fact, or guideline to remember.
        scope: Storage scope, either ``"project"`` (default) or ``"global"``.

    Returns:
        Operation confirmation message.
    """
    clean_fact = fact.strip()
    if not clean_fact:
        return "Error: Empty fact cannot be recorded."

    norm_scope = scope.strip().lower()
    if norm_scope not in ("project", "global"):
        return f"Error: Unknown scope '{scope}'. Use 'project' or 'global'."

    try:
        target_path = _get_memory_path(norm_scope)
        workspace_root = get_workspace_cwd() if norm_scope == "project" else None
        written, target_path = append_memory_rule(
            clean_fact,
            workspace_root=workspace_root,
            scope=norm_scope,
            source="tool_remember",
        )
    except OSError as exc:
        return f"Error writing to memory file: {exc}"

    if not written:
        return f"Already remembered in {target_path}: '{clean_fact}'"
    return f"Remembered in {target_path}: '{clean_fact}'"
