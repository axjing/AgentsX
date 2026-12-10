"""Progressive toolset activation tool for lazy tool loading."""

from agentsx.tools import get_current_tool_registry, tool


@tool(
    description=(
        "Activate a deferred toolset (e.g. 'write', 'exec', 'web', "
        "'orchestration', 'mcp', or 'all') so its tools become available."
    ),
    toolset="",
)
def tool_request_toolset(toolset: str) -> str:
    """Enable a named toolset in the currently active ToolRegistry.

    Args:
        toolset: Name of the toolset to enable, or ``"all"`` to enable all.

    Returns:
        Activation summary listing unlocked tools or an error message.
    """
    registry = get_current_tool_registry()
    if registry is None:
        return "Error: no active ToolRegistry is bound to the current context."

    target = toolset.strip().lower()
    groups = registry.list_toolsets()
    valid_names = sorted(k for k in groups if k != "_ungrouped")

    if target == "all":
        registry.enable_all_toolsets()
        return f"Enabled all toolsets ({', '.join(valid_names)})."

    if target not in groups or target == "_ungrouped":
        avail = ", ".join(valid_names) or "(none)"
        return f"Error: unknown toolset '{toolset}'. Available toolsets: {avail}"

    registry.enable_toolset(target)
    unlocked = ", ".join(spec.name for spec in groups[target] if spec.check_fn())
    return f"Enabled toolset '{target}': {unlocked}"
