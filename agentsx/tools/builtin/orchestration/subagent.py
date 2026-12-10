"""Sub-agent orchestration tool — ``spawn_agent``.

Allows the parent agent to delegate tasks to an isolated child agent
with its own model, message context, and tool subset.

Role isolation (inspired by Hermes-Agent):
    - ``LEAF`` (default): focused worker, cannot call ``spawn_agent`` again.
    - ``ORCHESTRATOR``: can spawn its own children (bounded by ``max_spawn_depth``).

Note: imports from ``agentsx.agent.subagent`` and ``agentsx.orchestrator``
are lazy (inside the function body) to avoid a circular import chain.
"""

from contextvars import ContextVar, Token
from typing import TYPE_CHECKING

from agentsx.config import get_settings
from agentsx.tools import tool
from agentsx.tools.builtin.exec.shell import get_workspace_cwd
from agentsx.tools.builtin.orchestration.skills import get_discovered_skills

if TYPE_CHECKING:
    from agentsx.orchestrator import Orchestrator

# Module-level orchestrator fallback plus ContextVar for multi-session isolation.
_orchestra: object = None
_ORCHESTRA_VAR: ContextVar[object | None] = ContextVar(
    "agentsx_orchestrator",
    default=None,
)
_EXECUTOR_MODEL_VAR: ContextVar[str] = ContextVar(
    "agentsx_executor_model",
    default="",
)


def bind_orchestrator(orchestrator: object | None) -> Token[object | None]:
    """Bind an Orchestrator instance to the current async context."""
    return _ORCHESTRA_VAR.set(orchestrator)


def reset_orchestrator(token: Token[object | None]) -> None:
    """Restore previous Orchestrator context binding."""
    _ORCHESTRA_VAR.reset(token)


def bind_executor_model(model_name: str) -> Token[str]:
    """Bind a default executor model for leaf sub-agents in async context."""
    return _EXECUTOR_MODEL_VAR.set(model_name)


def reset_executor_model(token: Token[str]) -> None:
    """Restore previous executor model ContextVar binding."""
    _EXECUTOR_MODEL_VAR.reset(token)


def _get_orchestra() -> "Orchestrator":
    """Get context-local orchestrator or fall back to module singleton."""
    bound = _ORCHESTRA_VAR.get()
    if bound is not None:
        return bound  # type: ignore[return-value]

    from agentsx.orchestrator import Orchestrator as _Orc  # noqa: PLC0415

    global _orchestra  # noqa: PLW0603
    if _orchestra is None:
        _orchestra = _Orc(max_active=5)
    return _orchestra  # type: ignore[return-value]


@tool(
    description=(
        "Spawn an isolated sub-agent to perform a task, then return its response."
    ),
    toolset="orchestration",
)
async def spawn_agent(
    model_name: str = "",
    prompt: str = "",
    system_prompt: str = "",
    role: str = "leaf",
    workdir: str = "",
    max_steps: int = 10,
    timeout: int = 120,
    max_spawn_depth: int = 2,
    current_depth: int = 0,
) -> str:
    """Spawn a sub-agent with its own context and tool set.

    The sub-agent runs independently with its own Provider, message
    history, and restricted tool subset (read-only by default).

    Roles:
        - ``leaf`` (default): focused worker, cannot delegate further.
        - ``orchestrator``: can spawn its own children (bounded depth).

    Args:
        model_name: Model to use (empty = parent's default model).
        prompt: The detailed task prompt for the sub-agent.
        system_prompt: Optional system prompt for the sub-agent.
        role: Sub-agent role: ``leaf`` or ``orchestrator``.
        workdir: Confined working directory path (empty = unrestricted).
        max_steps: Max tool-calling iterations (default 10).
        timeout: Max wall-clock seconds (default 120).
        max_spawn_depth: Maximum depth for recursive spawning (default 2).
        current_depth: Current recursion depth (default 0, auto-incremented).

    Returns:
        The sub-agent's final response as text.
    """
    from agentsx.agent.subagent import (  # noqa: PLC0415
        SubAgentConfig,
        SubAgentRole,
    )

    bound_exec = (
        _EXECUTOR_MODEL_VAR.get()
        if role.strip().lower() == SubAgentRole.LEAF.value
        else ""
    )
    resolved_model = model_name or bound_exec or get_settings().model_name
    bound_ws = get_workspace_cwd()
    resolved_workdir = workdir or (str(bound_ws) if bound_ws is not None else "")
    next_depth = current_depth + 1

    # Enforce depth limit
    if next_depth > max_spawn_depth:
        return (
            f"Sub-agent error: maximum spawn depth ({max_spawn_depth}) "
            f"exceeded (current depth: {next_depth}). "
            "Use a shallower delegation chain."
        )

    # Resolve role
    try:
        resolved_role = SubAgentRole(role)
    except ValueError:
        resolved_role = SubAgentRole.LEAF

    config = SubAgentConfig(
        model_name=resolved_model,
        system_prompt=system_prompt,
        workdir=resolved_workdir,
        max_steps=max_steps,
        timeout=timeout,
        role=resolved_role,
        max_spawn_depth=max_spawn_depth,
        current_depth=next_depth,
        skills=get_discovered_skills(),
    )

    orchestra = _get_orchestra()
    try:
        result: str = await orchestra.spawn(config, prompt)
        return result
    except (RuntimeError, TimeoutError) as exc:
        return f"Sub-agent error: {exc}"
