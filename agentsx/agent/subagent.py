"""Isolated sub-agent runtime for orchestration.

Each ``SubAgentRuntime`` runs an independent ReAct loop with its own
Provider, message state, and tool subset.  Results are returned as plain
text so the parent agent can consume them via a tool result.

Role isolation (inspired by Hermes-Agent's delegate_tool.py):
    - ``LEAF``: focused worker, cannot delegate further.
    - ``ORCHESTRATOR``: can spawn its own child agents.

Tool blocking prevents dangerous operations in child agents.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from uuid import uuid4

from agentsx.agent.loop import run_agent_loop
from agentsx.discovery.models import DiscoveredSkill
from agentsx.protocol.events import (
    AgentEvent,
    ModelResponseEvent,
)
from agentsx.protocol.messages import (
    AgentMessage,
    MessageRole,
)
from agentsx.provider import Provider, create_provider
from agentsx.security.policy import ExecutionPolicy
from agentsx.tools import ToolRegistry
from agentsx.tools.builtin.exec.shell import (
    get_workspace_cwd,
    reset_workspace_cwd,
    set_workspace_cwd,
    tool_bash,
)
from agentsx.tools.builtin.orchestration.planner import tool_plan
from agentsx.tools.builtin.orchestration.skills import (
    bind_skill_context,
    format_skills_catalog,
    reset_skill_context,
    tool_read_skill_resource,
    tool_use_skill,
)
from agentsx.tools.builtin.read.filesystem import (
    tool_file_glob,
    tool_file_grep,
    tool_file_read,
    tool_list_dir,
    tool_repo_outline,
)
from agentsx.tools.builtin.web.web import tool_web_fetch, tool_web_search
from agentsx.tools.builtin.write.filesystem import (
    tool_file_delete,
    tool_file_edit,
    tool_file_write,
)

# Built-in tools available for sub-agent registries.
_ALL_BUILTIN_TOOLS = [
    tool_file_read,
    tool_file_write,
    tool_file_edit,
    tool_file_delete,
    tool_file_glob,
    tool_file_grep,
    tool_list_dir,
    tool_repo_outline,
    tool_bash,
    tool_web_fetch,
    tool_web_search,
    tool_plan,
    tool_use_skill,
    tool_read_skill_resource,
]

# Tools allowed for sub-agents by default (read-only + safe inspection subset).
_SUBAGENT_ALLOWED_TOOLS = {
    "tool_file_read",
    "tool_file_glob",
    "tool_file_grep",
    "tool_list_dir",
    "tool_repo_outline",
    "tool_web_fetch",
    "tool_web_search",
    "tool_use_skill",
    "tool_read_skill_resource",
}

# Tools that child agents must never have access to, regardless of role.
# Inspired by Hermes-Agent's DELEGATE_BLOCKED_TOOLS.
DELEGATE_BLOCKED_TOOLS: frozenset[str] = frozenset(
    {
        "spawn_agent",  # prevent recursive delegation from leaf agents
    }
)


class SubAgentRole(str, Enum):
    """Role determining what a sub-agent can do.

    ``LEAF`` is the default: a focused worker that cannot delegate further.
    ``ORCHESTRATOR`` can spawn its own child agents (bounded by
    ``max_spawn_depth``).
    """

    LEAF = "leaf"
    ORCHESTRATOR = "orchestrator"


@dataclass
class SubAgentConfig:
    """Configuration for a sub-agent runtime."""

    model_name: str
    """Model identifier for the sub-agent (e.g. ``"gpt-4o"``)."""

    system_prompt: str = ""
    """Optional system prompt.  Empty = no system message."""

    workdir: str = ""
    """Optional working directory path to confine sub-agent filesystem access."""

    max_steps: int = 10
    """Maximum tool-calling iterations."""

    allowed_tools: list[str] | None = None
    """Tool names the sub-agent may use.  ``None`` = default read-only set."""

    blocked_tools: frozenset[str] = field(
        default_factory=lambda: DELEGATE_BLOCKED_TOOLS,
    )
    """Tool names to always exclude, on top of role-based restrictions."""

    role: SubAgentRole = SubAgentRole.LEAF
    """Sub-agent role: ``LEAF`` (no delegation) or ``ORCHESTRATOR``."""

    timeout: int = 120
    """Wall-clock timeout in seconds (not yet enforced at runtime)."""

    max_spawn_depth: int = 2
    """Maximum depth for recursive sub-agent spawning."""

    current_depth: int = 0
    """Current recursion depth (used for depth-limit enforcement)."""

    mode: str = "safe"
    """Security policy preset for sub-agent ('safe' or 'reversible')."""

    skills: list[DiscoveredSkill] | None = None
    """Optional inherited AgentSkills catalog (None = inherit current context)."""


class SubAgentRuntime:
    """Isolated ReAct agent runtime.

    Each instance has its own Provider, messages, and ToolRegistry.
    The ``run()`` method executes a full agent loop and returns the
    final response text.

    Role isolation:
        - ``LEAF`` agents cannot call ``spawn_agent`` (tool is excluded).
        - ``ORCHESTRATOR`` agents can spawn children up to ``max_spawn_depth``.

    Usage::

        config = SubAgentConfig(model_name="gpt-4o")
        runtime = SubAgentRuntime(config)
        result = await runtime.run("Read the file README.md")
    """

    def __init__(
        self,
        config: SubAgentConfig,
        spawn_depth: int = 0,
        *,
        provider: Provider | None = None,
    ) -> None:
        self._id: str = uuid4().hex[:12]
        self._config = config
        self._provider: Provider = provider or create_provider(
            model_name=config.model_name
        )
        self._tools: ToolRegistry = _build_subagent_tools(
            config.allowed_tools,
            blocked=config.blocked_tools,
            role=config.role,
        )
        self._resolved_workspace: Path | None = (
            Path(config.workdir).resolve() if config.workdir else get_workspace_cwd()
        )
        allowed_dirs = (
            [self._resolved_workspace] if self._resolved_workspace is not None else None
        )
        if config.mode.strip().lower() == "reversible" and allowed_dirs is not None:
            self._policy: ExecutionPolicy = ExecutionPolicy.reversible(
                allowed_dirs=allowed_dirs,
            )
        else:
            self._policy = ExecutionPolicy.default(allowed_dirs=allowed_dirs)
        self._skills: list[DiscoveredSkill] = (
            list(config.skills) if config.skills is not None else []
        )
        self._messages: list[AgentMessage] = []
        self._spawn_depth = spawn_depth

        system_prompt = config.system_prompt
        if self._resolved_workspace is not None:
            workdir_note = (
                f"Working directory confinement: {self._resolved_workspace}. "
                "All file operations outside this directory are strictly forbidden."
            )
            system_prompt = (
                f"{system_prompt}\n\n{workdir_note}" if system_prompt else workdir_note
            )
        if self._skills:
            skills_note = format_skills_catalog(self._skills)
            system_prompt = (
                f"{system_prompt}\n\n{skills_note}" if system_prompt else skills_note
            )

        if system_prompt:
            self._messages.append(
                AgentMessage(role=MessageRole.SYSTEM, content=system_prompt),
            )

    @property
    def id(self) -> str:
        """Unique identifier for this sub-agent instance."""
        return self._id

    @property
    def messages(self) -> list[AgentMessage]:
        """Read-only access to the sub-agent's message history."""
        return list(self._messages)

    @property
    def model_name(self) -> str:
        """The model identifier for this sub-agent."""
        return self._config.model_name

    @property
    def spawn_depth(self) -> int:
        """Current depth of recursive spawning."""
        return self._spawn_depth

    @property
    def role(self) -> SubAgentRole:
        """The sub-agent's role."""
        return self._config.role

    @property
    def workdir(self) -> str:
        """Confined working directory, or empty if unrestricted."""
        return self._config.workdir

    @property
    def policy(self) -> ExecutionPolicy:
        """The execution policy enforcing sub-agent security constraints."""
        return self._policy

    async def run(self, prompt: str) -> str:
        """Run the sub-agent on *prompt* and return the final response.

        Args:
            prompt: The task description passed as a user message.

        Returns:
            The concatenated assistant response (non-delta content).
        """
        self._messages.append(
            AgentMessage(role=MessageRole.USER, content=prompt),
        )

        result_parts: list[str] = []
        async for event in self._loop():
            if isinstance(event, ModelResponseEvent) and not event.delta:
                result_parts.append(event.content)

        return "\n".join(result_parts)

    async def _loop(self) -> AsyncIterator[AgentEvent]:
        """Run the ReAct loop with this sub-agent's isolated state."""
        ws_token = set_workspace_cwd(self._resolved_workspace)
        sk_tokens = bind_skill_context(
            self._tools,
            self._resolved_workspace,
            self._skills,
        )
        try:
            async for event in run_agent_loop(
                provider=self._provider,
                messages=self._messages,
                max_steps=self._config.max_steps,
                tools=self._tools,
                policy=self._policy,
                workspace_root=self._resolved_workspace,
            ):
                yield event
        finally:
            reset_skill_context(sk_tokens)
            reset_workspace_cwd(ws_token)

    def __repr__(self) -> str:
        return (
            f"SubAgentRuntime(id={self._id!r}, "
            f"model={self._config.model_name!r}, "
            f"role={self._config.role.value!r}, "
            f"depth={self._spawn_depth}, "
            f"steps={self._config.max_steps})"
        )


def _build_subagent_tools(
    allowed_tools: list[str] | None,
    blocked: frozenset[str] | None = None,
    role: SubAgentRole = SubAgentRole.LEAF,
) -> ToolRegistry:
    """Build a ToolRegistry restricted to *allowed_tools* minus *blocked*.

    Args:
        allowed_tools: Explicit allow-list.  ``None`` = default read-only set.
        blocked: Tools to always exclude (on top of role restrictions).
        role: Sub-agent role.  ``LEAF`` excludes ``spawn_agent``.

    When *allowed_tools* is ``None``, uses the default read-only subset
    (excluding write, edit, bash, and other mutation tools).
    """
    names = _SUBAGENT_ALLOWED_TOOLS if allowed_tools is None else set(allowed_tools)

    # Role-based restrictions
    if role == SubAgentRole.LEAF:
        names = names - {"spawn_agent"}

    # Explicit block list (always applied)
    if blocked:
        names = names - blocked

    registry = ToolRegistry()
    for tool_spec in _ALL_BUILTIN_TOOLS:
        if tool_spec.name in names:
            registry.register(tool_spec)
    return registry
