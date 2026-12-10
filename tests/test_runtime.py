"""Tests for unified AgentRuntime, Agent SDK modes, and loop lifecycle hooks."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import agentsx
from agentsx import Agent, AgentMode, AgentRuntime, RuntimeConfig, ask
from agentsx.agent.loop import run_agent_loop
from agentsx.cli.repl import handle_command
from agentsx.extensions.api import (
    EVENT_PRE_COMPACT,
    EVENT_SESSION_END,
    EVENT_SESSION_START,
    ExtensionAPI,
    ExtensionEvent,
    InterceptorEvent,
)
from agentsx.protocol.events import (
    CompactionEvent,
    StreamEvent,
    TextStreamEvent,
    ToolCallStreamEvent,
    ToolExecutionEvent,
)
from agentsx.protocol.messages import AgentMessage, Decision, MessageRole, ToolCall
from agentsx.provider import Model, Provider
from agentsx.tools import ToolRegistry, tool


class _FakeProvider(Provider):
    """Deterministic provider for runtime and SDK tests."""

    def __init__(self, responses: list[str] | None = None) -> None:
        self.model = Model(id="fake-model", provider_name="fake")
        self._responses = responses or ["Hello from runtime"]
        self.calls = 0
        self.tools: ToolRegistry | None = None
        self.seen_messages: list[list[AgentMessage]] = []

    async def stream(
        self,
        messages: list[AgentMessage],
    ) -> AsyncIterator[StreamEvent]:
        self.seen_messages.append(list(messages))
        idx = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        yield TextStreamEvent(text=self._responses[idx])

    def format_messages(self, messages: list[AgentMessage]) -> list[dict[str, Any]]:
        return [{"role": m.role.value, "content": m.content} for m in messages]


class _ParallelToolsProvider(Provider):
    """Provider emitting two tool calls in a single turn."""

    def __init__(self) -> None:
        self.model = Model(id="parallel-model", provider_name="fake")
        self.tools: ToolRegistry | None = None
        self._step = 0

    async def stream(
        self,
        messages: list[AgentMessage],
    ) -> AsyncIterator[StreamEvent]:
        self._step += 1
        if self._step == 1:
            yield ToolCallStreamEvent(
                tool_call=ToolCall(id="c1", name="slow_echo", arguments={"label": "A"})
            )
            yield ToolCallStreamEvent(
                tool_call=ToolCall(id="c2", name="slow_echo", arguments={"label": "B"})
            )
        else:
            yield TextStreamEvent(text="Both done")

    def format_messages(self, messages: list[AgentMessage]) -> list[dict[str, Any]]:
        return []


@pytest.mark.asyncio
async def test_agent_default_wires_tools_and_mode(tmp_path: Path) -> None:
    """Agent enables built-in tools and workspace policy by default."""
    (tmp_path / "AGENTS.md").write_text("Always verify tests.", encoding="utf-8")
    provider = _FakeProvider(["Done"])

    async with Agent(
        provider=provider,
        workspace=tmp_path,
        mode=AgentMode.AUTO,
        enable_extensions=False,
    ) as agent:
        result = await agent.ask("hi")
        assert result == "Done"
        assert agent.runtime is not None
        assert agent.runtime.tools is not None
        assert "tool_file_read" in agent.runtime.tools
        assert (
            agent.runtime.policy.evaluate(
                "tool_file_write",
                {"path": str(tmp_path / "x.py")},
            )
            == Decision.ALLOW
        )
        assert (
            agent.runtime.policy.evaluate(
                "tool_file_write",
                {"path": str(tmp_path.parent / "outside.py")},
            )
            == Decision.FORBIDDEN
        )
        system_msgs = [m for m in agent.messages if m.role == MessageRole.SYSTEM]
        assert len(system_msgs) == 1
        assert "Always verify tests." in system_msgs[0].content


@pytest.mark.asyncio
async def test_agent_safe_mode_prompts_mutations(tmp_path: Path) -> None:
    """Safe mode enforces PROMPT for mutating tools inside workspace."""
    provider = _FakeProvider(["OK"])
    async with Agent(
        provider=provider,
        workspace=tmp_path,
        mode="safe",
        enable_extensions=False,
    ) as agent:
        assert agent.runtime is not None
        assert (
            agent.runtime.policy.evaluate(
                "tool_file_write",
                {"path": str(tmp_path / "a.txt")},
            )
            == Decision.PROMPT
        )


def test_agent_invalid_mode_raises() -> None:
    """Invalid mode raises clear ValueError."""
    with pytest.raises(ValueError, match="Invalid mode"):
        Agent(mode="invalid_mode")


@pytest.mark.asyncio
async def test_top_level_ask_helper() -> None:
    """Top-level agentsx.ask executes one-shot prompt via AgentRuntime."""
    provider = _FakeProvider(["One-shot response"])
    with patch("agentsx.runtime.create_provider", return_value=provider):
        text = await ask("Ping", model_name="fake-model", mode="safe")
    assert text == "One-shot response"
    assert hasattr(agentsx, "AgentRuntime")


@pytest.mark.asyncio
async def test_runtime_emits_session_start_and_end(tmp_path: Path) -> None:
    """AgentRuntime emits SESSION_START on first prompt and SESSION_END on aclose."""
    ext = ExtensionAPI()
    events_seen: list[str] = []

    async def handler(evt: ExtensionEvent) -> None:
        events_seen.append(evt.type)

    ext.on(EVENT_SESSION_START, handler)
    ext.on(EVENT_SESSION_END, handler)

    cfg = RuntimeConfig(
        provider=_FakeProvider(["ok"]),
        workspace=tmp_path,
        extensions=ext,
        enable_tools=False,
        enable_extensions=True,
    )
    async with await AgentRuntime.create(cfg) as rt:
        await rt.ask("hello")

    assert EVENT_SESSION_START in events_seen
    assert EVENT_SESSION_END in events_seen


@pytest.mark.asyncio
async def test_pre_compact_interceptor_can_suppress() -> None:
    """EVENT_PRE_COMPACT interceptor suppresses automatic compaction."""
    ext = ExtensionAPI()
    seen: list[str] = []

    async def suppress_compact(evt: ExtensionEvent) -> None:
        seen.append(evt.type)
        assert isinstance(evt, InterceptorEvent)
        evt.suppress()

    ext.on(EVENT_PRE_COMPACT, suppress_compact)

    provider = _FakeProvider(["ok"])
    msgs = [
        AgentMessage(role=MessageRole.USER, content=f"msg {i} " * 20) for i in range(20)
    ]
    events = [
        e
        async for e in run_agent_loop(
            provider,
            msgs,
            extensions=ext,
            compact=True,
            compact_max_tokens=10,
            compact_max_messages=15,
        )
    ]
    assert EVENT_PRE_COMPACT in seen
    assert not any(isinstance(e, CompactionEvent) for e in events)


@pytest.mark.asyncio
async def test_parallel_tool_execution_preserves_order() -> None:
    """Multiple tool calls in one turn execute concurrently and keep order."""
    active = 0
    max_active = 0

    @tool(description="Slow echo")
    async def slow_echo(label: str) -> str:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.03)
        active -= 1
        return f"echo:{label}"

    registry = ToolRegistry()
    registry.register(slow_echo)
    provider = _ParallelToolsProvider()
    msgs = [AgentMessage(role=MessageRole.USER, content="run both")]

    events = [e async for e in run_agent_loop(provider, msgs, tools=registry)]
    tool_events = [e for e in events if isinstance(e, ToolExecutionEvent)]

    assert [e.result.content for e in tool_events] == ["echo:A", "echo:B"]
    assert max_active == 2


def test_repl_clear_preserves_system_prompt() -> None:
    """REPL /clear preserves SYSTEM prompt while removing conversation turns."""
    msgs = [
        AgentMessage(role=MessageRole.SYSTEM, content="sys"),
        AgentMessage(role=MessageRole.USER, content="hello"),
        AgentMessage(role=MessageRole.ASSISTANT, content="hi"),
    ]
    handle_command("/clear", msgs)
    assert len(msgs) == 1
    assert msgs[0].role == MessageRole.SYSTEM
    assert msgs[0].content == "sys"
