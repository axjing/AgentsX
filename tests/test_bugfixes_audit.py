"""Regression tests for bugs identified in the deep code audit."""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agentsx.agent.loop import run_agent_loop
from agentsx.agent.watchdog import Watchdog
from agentsx.cli.main import _async_run
from agentsx.protocol.events import (
    ModelResponseEvent,
    StreamEvent,
    TextStreamEvent,
    ToolCallStreamEvent,
)
from agentsx.protocol.messages import (
    AgentMessage,
    ContentPart,
    Decision,
    MessageRole,
    ToolCall,
)
from agentsx.provider import Model, Provider
from agentsx.provider.anthropic import AnthropicProvider
from agentsx.provider.converters import message_to_anthropic, message_to_openai
from agentsx.provider.transport import OpenAITransport
from agentsx.runtime import AgentMode, AgentRuntime, RuntimeConfig
from agentsx.security.path_guard import reset_workspace_cwd, set_workspace_cwd
from agentsx.security.policy import ExecutionPolicy
from agentsx.session.store import SessionStore
from agentsx.tools import ToolRegistry, tool
from agentsx.tools.builtin import tool_file_read, tool_file_write
from agentsx.tools.builtin.exec.shell import get_process_manager


class _MockSSE:
    def __init__(self, lines: list[str], status_code: int = 200) -> None:
        self._lines = lines
        self.status_code = status_code

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in self._lines:
            yield line

    async def aread(self) -> bytes:
        return b""


@pytest.mark.asyncio
async def test_anthropic_provider_sends_headers_as_http_headers() -> None:
    """AnthropicProvider passes x-api-key in HTTP headers, not in JSON body."""
    captured: dict[str, Any] = {}
    sse_resp = _MockSSE(
        [
            "event: content_block_delta",
            'data: {"delta":{"type":"text_delta","text":"hi"}}',
        ]
    )

    class _StreamCtx:
        async def __aenter__(self) -> _MockSSE:
            return sse_resp

        async def __aexit__(self, *args: object) -> None:
            return None

    class _Client:
        async def __aenter__(self) -> "_Client":
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        def stream(
            self,
            method: str,
            url: str,
            *,
            json: dict[str, Any],
            headers: dict[str, str],
        ) -> _StreamCtx:
            captured["json"] = json
            captured["headers"] = headers
            return _StreamCtx()

    prov = AnthropicProvider(
        model=Model(id="claude-sonnet-4-20250514", provider_name="anthropic"),
        api_key="sk-ant-test",
    )
    msgs = [AgentMessage(role=MessageRole.USER, content="Hello")]
    with patch("httpx.AsyncClient", return_value=_Client()):
        events = [e async for e in prov.stream(msgs)]

    assert len(events) == 1
    assert "headers" not in captured["json"]
    assert captured["headers"]["x-api-key"] == "sk-ant-test"


def test_anthropic_message_omits_empty_text_block_with_tool_calls() -> None:
    """message_to_anthropic omits empty text block when tool_calls are present."""
    msg = AgentMessage(
        role=MessageRole.ASSISTANT,
        content="",
        tool_calls=[ToolCall(id="tc1", name="tool_file_read", arguments={"path": "a"})],
    )
    converted = message_to_anthropic(msg)
    blocks = converted["content"]
    assert isinstance(blocks, list)
    assert len(blocks) == 1
    assert blocks[0]["type"] == "tool_use"


def test_multimodal_no_duplicate_text_and_audio_supported(tmp_path: Path) -> None:
    """Multimodal conversion avoids duplicate leading text and handles audio."""
    audio_file = tmp_path / "clip.mp3"
    audio_file.write_bytes(b"ID3")
    parts = [
        ContentPart.make_text("Listen"),
        ContentPart.make_audio_file(str(audio_file)),
    ]
    msg = AgentMessage(
        role=MessageRole.USER,
        content="Listen",
        content_parts=parts,
    )
    converted = message_to_openai(msg)
    content = converted["content"]
    assert isinstance(content, list)
    text_blocks = [b for b in content if b["type"] == "text"]
    assert len(text_blocks) == 1
    audio_blocks = [b for b in content if b["type"] == "input_audio"]
    assert len(audio_blocks) == 1
    assert audio_blocks[0]["input_audio"]["format"] == "mp3"


@pytest.mark.asyncio
async def test_openai_transport_flushes_tool_calls_on_stop_and_eof() -> None:
    """OpenAITransport flushes buffered tool calls even if finish_reason is stop."""
    transport = OpenAITransport()
    chunks = [
        json.dumps(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_1",
                                    "function": {
                                        "name": "tool_file_read",
                                        "arguments": '{"path":"README.md"}',
                                    },
                                }
                            ]
                        },
                        "finish_reason": "stop",
                    }
                ]
            }
        )
    ]
    resp = _MockSSE([f"data: {c}" for c in chunks])
    events = [e async for e in transport.parse_stream(resp)]
    assert len(events) == 1
    assert isinstance(events[0], ToolCallStreamEvent)
    assert events[0].tool_call.name == "tool_file_read"


@pytest.mark.asyncio
async def test_session_resume_persists_empty_text_tool_calls(tmp_path: Path) -> None:
    """ModelResponseEvent carries tool_calls so CLI persists full tool-call turns."""

    class _ToolProvider(Provider):
        def __init__(self) -> None:
            self.model = Model(id="test", provider_name="fake")
            self.tools: ToolRegistry | None = None
            self._step = 0

        async def stream(
            self,
            messages: list[AgentMessage],
        ) -> AsyncIterator[StreamEvent]:
            self._step += 1
            if self._step == 1:
                yield ToolCallStreamEvent(
                    tool_call=ToolCall(
                        id="c1",
                        name="echo_tool",
                        arguments={"msg": "hi"},
                    )
                )
            else:
                yield TextStreamEvent(text="Done")

        def format_messages(self, messages: list[AgentMessage]) -> list[dict[str, Any]]:
            return []

    @tool(description="Echo")
    def echo_tool(msg: str) -> str:
        return msg

    reg = ToolRegistry()
    reg.register(echo_tool)
    msgs = [AgentMessage(role=MessageRole.USER, content="run")]
    events = [
        e async for e in run_agent_loop(_ToolProvider(), msgs, tools=reg, max_steps=3)
    ]
    resp_with_tools = [
        e
        for e in events
        if isinstance(e, ModelResponseEvent) and not e.delta and e.tool_calls
    ]
    assert len(resp_with_tools) == 1
    assert resp_with_tools[0].tool_calls is not None
    assert resp_with_tools[0].tool_calls[0].id == "c1"

    store = SessionStore(base_dir=tmp_path / "sessions")
    sess = store.create(model_name="fake")

    async def fake_prompt(*args: object, **kwargs: object) -> AsyncIterator[Any]:
        for evt in events:
            yield evt

    with (
        patch("agentsx.cli.main.create_provider", return_value=_ToolProvider()),
        patch("agentsx.runtime.create_session_store", return_value=store),
        patch("agentsx.agent.harness.AgentHarness.prompt", side_effect=fake_prompt),
    ):
        await _async_run(
            prompt="run",
            model_name="fake",
            no_tools=True,
            max_steps=3,
            session_id=sess.id,
            quiet=True,
        )

    loaded = store.get_messages(sess.id)
    roles = [m.role for m in loaded]
    assert MessageRole.ASSISTANT in roles
    assistant_with_tc = [
        m for m in loaded if m.role == MessageRole.ASSISTANT and m.tool_calls
    ]
    assert len(assistant_with_tc) == 1
    assert assistant_with_tc[0].tool_calls is not None
    assert assistant_with_tc[0].tool_calls[0].name == "echo_tool"


@pytest.mark.asyncio
async def test_workspace_relative_file_tools_and_safe_orchestration_policy(
    tmp_path: Path,
) -> None:
    """Relative file paths resolve against bound workspace; plan/remember allowed."""
    policy = ExecutionPolicy.default(allowed_dirs=[tmp_path], use_saved_rules=False)
    assert policy.evaluate("tool_plan", {"action": "view"}) == Decision.ALLOW
    assert policy.evaluate("tool_remember", {"fact": "use ruff"}) == Decision.ALLOW

    token = set_workspace_cwd(tmp_path)
    try:
        assert policy.evaluate("tool_file_read", {"path": "rel.txt"}) == Decision.ALLOW
        wr = await tool_file_write.call(path="rel.txt", content="hello ws")
        assert not wr.is_error
        rd = await tool_file_read.call(path="rel.txt")
        assert "hello ws" in rd.content
        assert (tmp_path / "rel.txt").read_text(encoding="utf-8") == "hello ws"
    finally:
        reset_workspace_cwd(token)


def test_watchdog_detects_alternating_loop() -> None:
    """Watchdog catches A-B-A-B alternating tool loops and trips circuit breaker."""
    wd = Watchdog()
    assert wd.record_tool_call("tool_a", {"x": 1}) is None
    assert wd.record_tool_call("tool_b", {"y": 2}) is None
    assert wd.record_tool_call("tool_a", {"x": 1}) is None
    warn = wd.record_tool_call("tool_b", {"y": 2})
    assert warn is not None
    assert warn.kind == "alternating_loop"
    assert not warn.circuit_broken

    for _ in range(2):
        wd.record_tool_call("tool_a", {"x": 1})
        last = wd.record_tool_call("tool_b", {"y": 2})
    assert last is not None
    assert last.kind == "circuit_breaker_alternating"
    assert last.circuit_broken is True


@pytest.mark.asyncio
async def test_runtime_isolates_process_manager(tmp_path: Path) -> None:
    """Each AgentRuntime binds its own ProcessManager during prompt execution."""

    class _ProcProvider(Provider):
        def __init__(self) -> None:
            self.model = Model(id="test", provider_name="fake")
            self.tools: ToolRegistry | None = None

        async def stream(
            self,
            messages: list[AgentMessage],
        ) -> AsyncIterator[StreamEvent]:
            yield TextStreamEvent(text="ok")

        def format_messages(self, messages: list[AgentMessage]) -> list[dict[str, Any]]:
            return []

    cfg1 = RuntimeConfig(
        provider=_ProcProvider(),
        workspace=tmp_path,
        mode=AgentMode.SAFE,
        enable_extensions=False,
        enable_skills=False,
    )
    cfg2 = RuntimeConfig(
        provider=_ProcProvider(),
        workspace=tmp_path,
        mode=AgentMode.SAFE,
        enable_extensions=False,
        enable_skills=False,
    )
    async with (
        await AgentRuntime.create(cfg1) as rt1,
        await AgentRuntime.create(cfg2) as rt2,
    ):
        assert rt1._process_manager is not rt2._process_manager
        global_pm = get_process_manager()
        assert global_pm is not rt1._process_manager
        # Mock sanity
        _ = AsyncMock()
        _ = MagicMock()
