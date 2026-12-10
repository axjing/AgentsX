"""High-level `Agent` class and one-shot `ask()` helper wrapping `AgentRuntime`."""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TypeVar, overload

from pydantic import BaseModel, ValidationError

from agentsx.agent.harness import AgentHarness
from agentsx.agent.loop import ApprovalCallback
from agentsx.config import get_settings
from agentsx.extensions.api import ExtensionAPI
from agentsx.protocol.events import AgentEvent, ErrorEvent, ModelResponseEvent
from agentsx.protocol.messages import AgentMessage, MessageRole
from agentsx.provider import Provider
from agentsx.runtime import AgentMode, AgentRuntime, RuntimeConfig, coerce_agent_mode
from agentsx.security.policy import ExecutionPolicy
from agentsx.tools import ToolRegistry

_TModel = TypeVar("_TModel", bound=BaseModel)


def _extract_json_block(text: str) -> str:
    """Strip markdown fences or isolate outer JSON payload from text."""
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        start = stripped.find(open_ch)
        end = stripped.rfind(close_ch)
        if start != -1 and end > start:
            return stripped[start : end + 1]
    return stripped


class Agent:
    """High-level stateful agent facade for direct Python invocation.

    Maintains conversation history across multiple ``run()`` / ``ask()``
    calls and manages runtime resources (tools, skills, MCP, extensions).

    Usage::

        async with Agent(model_name="gpt-4o", workspace=".", mode="safe") as agent:
            answer = await agent.ask("Summarize README.md")
            print(answer)
    """

    def __init__(
        self,
        provider: Provider | None = None,
        model_name: str | None = None,
        system_prompt: str | None = None,
        tools: ToolRegistry | None = None,
        policy: ExecutionPolicy | None = None,
        extensions: ExtensionAPI | None = None,
        *,
        mode: AgentMode | str = AgentMode.SAFE,
        workspace: str | Path | None = None,
        enable_tools: bool = True,
        enable_mcp: bool = False,
        enable_skills: bool = True,
        enable_extensions: bool = True,
        enable_verifier: bool = True,
        enable_crystallizer: bool = True,
        approval_callback: ApprovalCallback | None = None,
    ) -> None:
        self._provider = provider
        self._model_name = model_name
        self._system_prompt = system_prompt
        self._tools = tools
        self._policy = policy
        self._extensions = extensions
        self._mode = coerce_agent_mode(mode)
        self._workspace = Path(workspace).resolve() if workspace is not None else None
        self._enable_tools = enable_tools
        self._enable_mcp = enable_mcp
        self._enable_skills = enable_skills
        self._enable_extensions = enable_extensions
        self._enable_verifier = enable_verifier
        self._enable_crystallizer = enable_crystallizer
        self._approval_callback = approval_callback
        self._runtime: AgentRuntime | None = None
        self._harness: AgentHarness | None = None

    # ── Public API ──────────────────────────────────────────────────

    @property
    def messages(self) -> list[AgentMessage]:
        """Read-only access to the current conversation history."""
        if self._harness is not None:
            return self._harness.messages
        return list(self._messages) if hasattr(self, "_messages") else []

    @property
    def runtime(self) -> AgentRuntime | None:
        """Underlying ``AgentRuntime`` once initialized."""
        return self._runtime

    def clear_history(self) -> None:
        """Clear the conversation history, keeping the system prompt."""
        if self._harness is not None:
            self._harness.clear_history()
        else:
            self._ensure_messages()
            has_system = bool(
                self._messages and self._messages[0].role == MessageRole.SYSTEM,
            )
            system = self._messages[0] if has_system else None
            self._messages.clear()
            if system:
                self._messages.append(system)

    async def run(
        self,
        user_input: str | AgentMessage,
        max_steps: int | None = None,
        timeout: float = 0,
    ) -> AsyncIterator[AgentEvent]:
        """Process a user message through the agent loop.

        Args:
            user_input: The user's message text or AgentMessage.
            max_steps: Optional override for max tool-calling steps.
            timeout: Wall-clock timeout in seconds (0 = disabled).

        Yields:
            ``AgentEvent`` items from the agent loop.
        """
        runtime = await self._ensure_runtime(max_steps=max_steps)
        async for event in runtime.prompt(user_input, timeout=timeout):
            yield event

    @overload
    async def ask(
        self,
        user_input: str | AgentMessage,
        max_steps: int | None = None,
        timeout: float = 0,
        *,
        response_model: None = None,
        validation_retries: int = 2,
    ) -> str: ...

    @overload
    async def ask(
        self,
        user_input: str | AgentMessage,
        max_steps: int | None = None,
        timeout: float = 0,
        *,
        response_model: type[_TModel],
        validation_retries: int = 2,
    ) -> _TModel: ...

    async def ask(
        self,
        user_input: str | AgentMessage,
        max_steps: int | None = None,
        timeout: float = 0,
        *,
        response_model: type[_TModel] | None = None,
        validation_retries: int = 2,
    ) -> str | _TModel:
        """Run a prompt to completion, optionally validating Pydantic output.

        Args:
            user_input: The user's message text or AgentMessage.
            max_steps: Optional override for max tool-calling steps.
            timeout: Wall-clock timeout in seconds (0 = disabled).
            response_model: Optional Pydantic BaseModel subclass to enforce
                structured JSON output with automatic validation retries.
            validation_retries: Max retry turns if JSON validation fails.

        Returns:
            Raw assistant text, or an instance of *response_model*.

        Raises:
            Exception: Re-raises runtime loop errors or ``ValueError`` when
                structured output validation exhausts all retries.
        """
        if response_model is None:
            return await self._ask_text(
                user_input, max_steps=max_steps, timeout=timeout
            )

        schema_json = json.dumps(
            response_model.model_json_schema(),
            ensure_ascii=False,
        )
        instruction = (
            "\n\nRespond with ONLY valid JSON matching this JSON Schema "
            f"(no markdown prose outside the JSON):\n{schema_json}"
        )
        if isinstance(user_input, AgentMessage):
            initial_prompt: str | AgentMessage = AgentMessage(
                role=user_input.role,
                content=f"{user_input.content}{instruction}",
                content_parts=user_input.content_parts,
            )
        else:
            initial_prompt = f"{user_input}{instruction}"

        raw = await self._ask_text(initial_prompt, max_steps=max_steps, timeout=timeout)
        last_err: Exception | None = None
        for attempt in range(max(0, validation_retries) + 1):
            candidate = _extract_json_block(raw)
            try:
                return response_model.model_validate_json(candidate)
            except (ValidationError, ValueError) as exc:
                last_err = exc
                if attempt >= max(0, validation_retries):
                    break
                retry_msg = (
                    f"Your previous JSON failed validation: {exc}\n"
                    f"Return ONLY valid JSON matching:\n{schema_json}"
                )
                raw = await self._ask_text(
                    retry_msg,
                    max_steps=max_steps,
                    timeout=timeout,
                )

        raise ValueError(
            f"Structured output validation failed for "
            f"{response_model.__name__}: {last_err}"
        ) from last_err

    async def _ask_text(
        self,
        user_input: str | AgentMessage,
        max_steps: int | None = None,
        timeout: float = 0,
    ) -> str:
        """Execute prompt loop and return concatenated final assistant text."""
        parts: list[str] = []
        last_error: Exception | None = None
        async for event in self.run(
            user_input,
            max_steps=max_steps,
            timeout=timeout,
        ):
            if isinstance(event, ModelResponseEvent) and not event.delta:
                if event.content:
                    parts.append(event.content)
            elif isinstance(event, ErrorEvent):
                last_error = event.error

        if not parts and last_error is not None:
            raise last_error
        return "\n".join(parts)

    async def aclose(self) -> None:
        """Close the runtime and release attached resources (MCP, extensions)."""
        if self._runtime is not None:
            await self._runtime.aclose()
            self._runtime = None
            self._harness = None

    async def __aenter__(self) -> "Agent":
        """Initialize the runtime upon entering an async context manager."""
        await self._ensure_runtime(max_steps=None)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        """Release runtime resources when leaving an async context manager."""
        await self.aclose()

    # ── Internals ───────────────────────────────────────────────────

    async def _ensure_runtime(self, max_steps: int | None) -> AgentRuntime:
        """Lazily initialize the AgentRuntime on first use."""
        if self._runtime is None:
            config = RuntimeConfig(
                model_name=self._model_name or "",
                system_prompt=self._system_prompt,
                workspace=self._workspace,
                mode=self._mode,
                enable_tools=self._enable_tools,
                enable_mcp=self._enable_mcp,
                enable_skills=self._enable_skills,
                enable_extensions=self._enable_extensions,
                enable_verifier=self._enable_verifier,
                enable_crystallizer=self._enable_crystallizer,
                max_steps=max_steps or 0,
                persist_session=False,
                inject_workspace_context=self._workspace is not None,
                provider=self._provider,
                tools=self._tools,
                policy=self._policy,
                extensions=self._extensions,
                approval_callback=self._approval_callback,
            )
            self._runtime = await AgentRuntime.create(config)
            self._harness = self._runtime.harness
        return self._runtime

    def _ensure_messages(self) -> list[AgentMessage]:
        """Fallback for message access before runtime creation."""
        if not hasattr(self, "_messages"):
            system = (
                get_settings().system_prompt
                if self._system_prompt is None
                else self._system_prompt
            )
            msgs: list[AgentMessage] = []
            if system:
                msgs.append(
                    AgentMessage(role=MessageRole.SYSTEM, content=system),
                )
            self._messages = msgs
        return self._messages


@overload
async def ask(
    prompt: str,
    *,
    model_name: str = "",
    system_prompt: str | None = None,
    workspace: str | Path | None = None,
    mode: AgentMode | str = AgentMode.SAFE,
    max_steps: int | None = None,
    timeout: float = 0,
    enable_tools: bool = True,
    enable_mcp: bool = False,
    provider: Provider | None = None,
    response_model: None = None,
    validation_retries: int = 2,
) -> str: ...


@overload
async def ask(
    prompt: str,
    *,
    model_name: str = "",
    system_prompt: str | None = None,
    workspace: str | Path | None = None,
    mode: AgentMode | str = AgentMode.SAFE,
    max_steps: int | None = None,
    timeout: float = 0,
    enable_tools: bool = True,
    enable_mcp: bool = False,
    provider: Provider | None = None,
    response_model: type[_TModel],
    validation_retries: int = 2,
) -> _TModel: ...


async def ask(
    prompt: str,
    *,
    model_name: str = "",
    system_prompt: str | None = None,
    workspace: str | Path | None = None,
    mode: AgentMode | str = AgentMode.SAFE,
    max_steps: int | None = None,
    timeout: float = 0,
    enable_tools: bool = True,
    enable_mcp: bool = False,
    provider: Provider | None = None,
    response_model: type[_TModel] | None = None,
    validation_retries: int = 2,
) -> str | _TModel:
    """One-shot convenience helper for running a single prompt and returning output."""
    async with Agent(
        provider=provider,
        model_name=model_name or None,
        system_prompt=system_prompt,
        workspace=workspace,
        mode=mode,
        enable_tools=enable_tools,
        enable_mcp=enable_mcp,
    ) as agent:
        if response_model is None:
            return await agent.ask(
                prompt,
                max_steps=max_steps,
                timeout=timeout,
            )
        return await agent.ask(
            prompt,
            max_steps=max_steps,
            timeout=timeout,
            response_model=response_model,
            validation_retries=validation_retries,
        )
