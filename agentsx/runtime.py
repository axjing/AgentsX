"""Unified runtime builder and lifecycle manager for CLI, SDK, and scheduler.

Centralizes assembly of Provider, ToolRegistry, ExecutionPolicy, ExtensionAPI,
workspace awareness, and session storage so CLI and direct Python code share
identical capabilities and cleanup semantics.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from agentsx.agent.distiller import recall_relevant_experiences
from agentsx.agent.harness import AgentHarness
from agentsx.agent.loop import ApprovalCallback
from agentsx.config import get_settings
from agentsx.context.plan import TaskPlan, reset_active_plan, set_active_plan
from agentsx.discovery import (
    DiscoveredCommand,
    DiscoveredSkill,
    discover_commands,
)
from agentsx.discovery import (
    discover_skills as discover_md_skills,
)
from agentsx.extensions.api import ExtensionAPI
from agentsx.extensions.otel import OTelTraceExtension
from agentsx.orchestrator import Orchestrator
from agentsx.protocol.errors import SessionError
from agentsx.protocol.events import AgentEvent, ModelResponseEvent
from agentsx.protocol.messages import AgentMessage, Decision
from agentsx.provider import Provider, create_provider
from agentsx.security.policy import ExecutionPolicy
from agentsx.session import create_session_store
from agentsx.session.protocol import SessionBackend
from agentsx.tools import (
    TOOLSET_READ,
    ToolRegistry,
    bind_tool_registry,
    reset_tool_registry,
)
from agentsx.tools.builtin import ALL_TOOLS
from agentsx.tools.builtin.exec.shell import (
    ProcessManager,
    bind_sandbox_mode,
    reset_process_manager,
    reset_sandbox_mode,
    reset_workspace_cwd,
    set_process_manager,
    set_workspace_cwd,
)
from agentsx.tools.builtin.mcp import MCPManager, load_mcp_configs
from agentsx.tools.builtin.orchestration.skills import (
    bind_skill_context,
    discover_skills,
    format_skills_catalog,
    reset_skill_context,
    set_discovered_skills,
)
from agentsx.tools.builtin.orchestration.subagent import (
    bind_executor_model,
    bind_orchestrator,
    reset_executor_model,
    reset_orchestrator,
)
from agentsx.workspace.context_profile import resolve_runtime_mode
from agentsx.workspace.git import GitWatcher


class AgentMode(str, Enum):
    """Preset security and approval modes for agent execution."""

    SAFE = "safe"
    """Read-only tools allowed; mutating/shell tools require explicit approval."""

    REVERSIBLE = "reversible"
    """Snapshot-protected workspace edits and read-only cmds auto-allowed."""

    AUTO = "auto"
    """Allow tool execution without confirmation (guards still apply)."""

    INTERACTIVE = "interactive"
    """Default policy with interactive approval callback for mutating tools."""


def coerce_agent_mode(mode: "AgentMode | str") -> AgentMode:
    """Validate and convert a string or enum into an AgentMode."""
    if isinstance(mode, AgentMode):
        return mode
    normalized = mode.strip().lower()
    try:
        return AgentMode(normalized)
    except ValueError as exc:
        valid = ", ".join(m.value for m in AgentMode)
        raise ValueError(f"Invalid mode {mode!r}. Expected one of: {valid}") from exc


def build_default_policy(
    mode: AgentMode | str = AgentMode.SAFE,
    workspace: Path | None = None,
) -> ExecutionPolicy:
    """Build an ExecutionPolicy from an AgentMode preset and optional workspace."""
    resolved_mode = coerce_agent_mode(mode)
    allowed_dirs = [workspace.resolve()] if workspace is not None else None
    if resolved_mode == AgentMode.AUTO:
        return ExecutionPolicy(
            default_decision=Decision.ALLOW,
            allowed_dirs=allowed_dirs,
        )
    if resolved_mode == AgentMode.REVERSIBLE:
        return ExecutionPolicy.reversible(allowed_dirs=allowed_dirs)
    return ExecutionPolicy.default(allowed_dirs=allowed_dirs)


def build_workspace_hint(workspace: Path) -> str:
    """Build a concise workspace posture and git status context snippet."""
    profile = resolve_runtime_mode(workspace)
    parts: list[str] = [f"Workspace root: {workspace}"]
    if profile.system_hint:
        parts.append(profile.system_hint)
    git_status = GitWatcher(workspace).get_status()
    if not git_status.error:
        state = "dirty" if git_status.is_dirty else "clean"
        parts.append(f"Git branch: {git_status.branch} ({state})")
    return "\n".join(parts)


@dataclass
class RuntimeConfig:
    """Configuration for building an :class:`AgentRuntime`."""

    model_name: str = ""
    system_prompt: str | None = None
    workspace: Path | None = None
    mode: AgentMode | str = AgentMode.SAFE
    enable_tools: bool = True
    enable_mcp: bool = False
    enable_skills: bool = True
    enable_extensions: bool = True
    enable_otel: bool = False
    otel_trace_dir: Path | None = None
    enable_verifier: bool = True
    enable_crystallizer: bool = True
    auto_verify: bool = False
    verify_command: str = ""
    lazy_tools: bool = False
    planner_model: str = ""
    executor_model: str = ""
    max_cost_usd: float = 0.0
    sandbox_mode: str = ""
    max_steps: int = 0
    session_backend: str = "jsonl"
    session_id: str = ""
    persist_session: bool = False
    inject_workspace_context: bool = True
    provider: Provider | None = None
    tools: ToolRegistry | None = None
    policy: ExecutionPolicy | None = None
    extensions: ExtensionAPI | None = None
    session_store: SessionBackend | None = None
    approval_callback: ApprovalCallback | None = None


class AgentRuntime:
    """Managed runtime facade owning harness, tools, extensions, and cleanup."""

    def __init__(
        self,
        *,
        harness: AgentHarness,
        provider: Provider,
        model_name: str,
        workspace: Path | None,
        tools: ToolRegistry | None,
        policy: ExecutionPolicy,
        extensions: ExtensionAPI | None,
        session_store: SessionBackend | None = None,
        session_id: str = "",
        owns_session_store: bool = False,
        skills: list[DiscoveredSkill] | None = None,
        commands: list[DiscoveredCommand] | None = None,
        mcp_manager: MCPManager | None = None,
        executor_model: str = "",
        max_cost_usd: float = 0.0,
        sandbox_mode: str = "",
    ) -> None:
        self._harness = harness
        self._provider = provider
        self._model_name = model_name
        self._workspace = workspace
        self._tools = tools
        self._policy = policy
        self._extensions = extensions
        self._session_store = session_store
        self._session_id = session_id
        self._owns_session_store = owns_session_store
        self._skills = skills or []
        self._commands = commands or []
        self._mcp_manager = mcp_manager or MCPManager()
        self._process_manager = ProcessManager()
        self._task_plan = TaskPlan()
        self._orchestrator = Orchestrator(max_active=5)
        self._executor_model = executor_model
        self._max_cost_usd = max_cost_usd
        self._sandbox_mode = sandbox_mode
        self._experience_recalled = False
        self._closed = False

    @classmethod
    async def create(cls, config: RuntimeConfig | None = None) -> "AgentRuntime":
        """Create and initialize an AgentRuntime from a RuntimeConfig."""
        cfg = config or RuntimeConfig()
        settings = get_settings()

        resolved_model = cfg.model_name or cfg.planner_model or settings.model_name
        provider = cfg.provider or create_provider(model_name=resolved_model)
        workspace = cfg.workspace.resolve() if cfg.workspace is not None else None

        extensions = cfg.extensions
        if extensions is None and cfg.enable_extensions:
            extensions = ExtensionAPI()
            extensions.load_extensions(project_dir=workspace)

        if cfg.enable_otel or bool(settings.otlp_endpoint):
            if extensions is None:
                extensions = ExtensionAPI()
            default_trace_dir = (
                (workspace / ".agentsx" / "traces") if workspace is not None else None
            )
            OTelTraceExtension(
                trace_dir=cfg.otel_trace_dir or default_trace_dir
            ).attach(extensions)

        attach_extensions_fn = getattr(provider, "attach_extensions", None)
        if callable(attach_extensions_fn):
            if extensions is None:
                extensions = ExtensionAPI()
            attach_extensions_fn(extensions)

        mcp_manager = MCPManager()
        registry = cfg.tools
        if registry is None and cfg.enable_tools:
            registry = ToolRegistry()
            registry.register_all(*ALL_TOOLS)
            if cfg.enable_mcp:
                mcp_configs = load_mcp_configs(workspace)
                if mcp_configs:
                    await mcp_manager.connect_all(registry, mcp_configs)
            if cfg.enable_skills:
                discover_skills(registry, workspace)

        if registry is not None and extensions is not None:
            for ext_tool in extensions.get_registered_tools():
                registry.register(ext_tool)

        if cfg.lazy_tools and registry is not None:
            registry.enable_toolset(TOOLSET_READ)

        md_skills: list[DiscoveredSkill] = []
        if cfg.enable_skills:
            md_skills = discover_md_skills(workspace)
            set_discovered_skills(md_skills)

        md_commands = discover_commands(workspace)

        policy = cfg.policy or build_default_policy(cfg.mode, workspace=workspace)

        store = cfg.session_store
        owns_store = False
        session_id = cfg.session_id
        loaded_messages: list[AgentMessage] = []
        if cfg.persist_session:
            if store is None:
                store = create_session_store(backend=cfg.session_backend)
                owns_store = True
            if session_id:
                try:
                    sess = store.get(session_id)
                    loaded_messages = store.get_messages(session_id)
                    resolved_model = sess.model_name or resolved_model
                except SessionError:
                    sess = store.create(model_name=resolved_model)
                    session_id = sess.id
            else:
                sess = store.create(model_name=resolved_model)
                session_id = sess.id

        prompt_text = (
            settings.system_prompt if cfg.system_prompt is None else cfg.system_prompt
        )
        if cfg.inject_workspace_context and workspace is not None:
            ws_hint = build_workspace_hint(workspace)
            prompt_text = f"{prompt_text}\n\n{ws_hint}" if prompt_text else ws_hint
        if md_skills:
            catalog = format_skills_catalog(md_skills)
            prompt_text = f"{prompt_text}\n\n{catalog}" if prompt_text else catalog
        if cfg.lazy_tools and registry is not None:
            toolset_catalog = registry.format_toolset_catalog()
            if toolset_catalog:
                prompt_text = (
                    f"{prompt_text}\n\n{toolset_catalog}"
                    if prompt_text
                    else toolset_catalog
                )
        if extensions is not None:
            ext_prompts = await extensions.collect_system_prompts()
            if ext_prompts:
                joined = "\n\n".join(ext_prompts)
                prompt_text = f"{prompt_text}\n\n{joined}" if prompt_text else joined

        steps = cfg.max_steps or settings.max_steps
        harness = AgentHarness(
            provider=provider,
            system_prompt=prompt_text or None,
            tools=registry,
            policy=policy,
            extensions=extensions,
            max_steps=steps,
            session_store=store,
            session_id=session_id,
            approval_callback=cfg.approval_callback,
            workspace_root=workspace,
            enable_verifier=cfg.enable_verifier,
            enable_crystallizer=cfg.enable_crystallizer,
            auto_verify=cfg.auto_verify,
            verify_command=cfg.verify_command,
            max_cost_usd=cfg.max_cost_usd,
        )
        if loaded_messages:
            harness.load_messages(loaded_messages)

        return cls(
            harness=harness,
            provider=provider,
            model_name=resolved_model,
            workspace=workspace,
            tools=registry,
            policy=policy,
            extensions=extensions,
            session_store=store,
            session_id=session_id,
            owns_session_store=owns_store,
            skills=md_skills,
            commands=md_commands,
            mcp_manager=mcp_manager,
            executor_model=cfg.executor_model,
            max_cost_usd=cfg.max_cost_usd,
            sandbox_mode=cfg.sandbox_mode,
        )

    @property
    def harness(self) -> AgentHarness:
        """Underlying stateful AgentHarness."""
        return self._harness

    @property
    def provider(self) -> Provider:
        """Active LLM provider."""
        return self._harness.provider

    @property
    def model_name(self) -> str:
        """Resolved model name."""
        return self._model_name

    @property
    def workspace(self) -> Path | None:
        """Resolved workspace directory, if configured."""
        return self._workspace

    @property
    def tools(self) -> ToolRegistry | None:
        """Active tool registry, if tools are enabled."""
        return self._tools

    @property
    def policy(self) -> ExecutionPolicy:
        """Active security execution policy."""
        return self._policy

    @property
    def extensions(self) -> ExtensionAPI | None:
        """Active extension API instance."""
        return self._extensions

    @property
    def session_store(self) -> SessionBackend | None:
        """Attached session backend, if any."""
        return self._session_store

    @property
    def session_id(self) -> str:
        """Active session identifier, if any."""
        return self._session_id

    @property
    def skills(self) -> list[DiscoveredSkill]:
        """Discovered SKILL.md entries for this runtime."""
        return list(self._skills)

    @property
    def commands(self) -> list[DiscoveredCommand]:
        """Discovered markdown slash commands for this runtime."""
        return list(self._commands)

    @property
    def mcp_manager(self) -> MCPManager:
        """Managed MCP server connections for this runtime."""
        return self._mcp_manager

    async def prompt(
        self,
        user_input: str | AgentMessage,
        *,
        timeout: float = 0,
    ) -> AsyncIterator[AgentEvent]:
        """Stream events for a single prompt turn."""
        ws_token = set_workspace_cwd(self._workspace)
        pm_token = set_process_manager(self._process_manager)
        plan_token = set_active_plan(self._task_plan)
        reg_token = bind_tool_registry(self._tools)
        sk_tokens = bind_skill_context(self._tools, self._workspace, self._skills)
        orc_token = bind_orchestrator(self._orchestrator)
        exec_token = bind_executor_model(self._executor_model)
        sb_token = bind_sandbox_mode(self._sandbox_mode)
        if not self._experience_recalled and self._session_store is not None:
            self._experience_recalled = True
            query_text = (
                user_input if isinstance(user_input, str) else user_input.content
            )
            recalled = recall_relevant_experiences(
                query_text,
                self._session_store,
                current_session_id=self._session_id,
            )
            if recalled:
                self._harness.queue_steering(recalled)
        try:
            async for event in self._harness.prompt(user_input, timeout=timeout):
                yield event
        finally:
            reset_sandbox_mode(sb_token)
            reset_executor_model(exec_token)
            reset_orchestrator(orc_token)
            reset_skill_context(sk_tokens)
            reset_tool_registry(reg_token)
            reset_active_plan(plan_token)
            reset_process_manager(pm_token)
            reset_workspace_cwd(ws_token)

    async def ask(
        self,
        user_input: str | AgentMessage,
        *,
        timeout: float = 0,
    ) -> str:
        """Execute a prompt turn and return the concatenated final text."""
        parts: list[str] = []
        async for event in self.prompt(user_input, timeout=timeout):
            if isinstance(event, ModelResponseEvent) and not event.delta:
                if event.content:
                    parts.append(event.content)
        return "\n".join(parts)

    async def aclose(self) -> None:
        """Release runtime resources and emit session-end hooks."""
        if self._closed:
            return
        self._closed = True
        await self._mcp_manager.disconnect_all()
        await self._process_manager.cleanup_all()
        await self._harness.aclose()
        if self._owns_session_store and self._session_store is not None:
            close_fn = getattr(self._session_store, "close", None)
            if callable(close_fn):
                close_fn()

    async def __aenter__(self) -> "AgentRuntime":
        """Enter async context manager."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        """Exit async context manager and release resources."""
        await self.aclose()
