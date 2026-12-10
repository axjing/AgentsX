"""Tests for Phase 4 MCPManager lifecycle, HTTP/SSE transport, and resources/prompts."""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agentsx.protocol.events import StreamEvent, TextStreamEvent
from agentsx.protocol.messages import AgentMessage
from agentsx.provider import Model, Provider
from agentsx.runtime import AgentRuntime, RuntimeConfig
from agentsx.tools import ToolRegistry
from agentsx.tools.builtin.mcp import (
    MCPClient,
    MCPManager,
    MCPServerConfig,
    load_mcp_configs,
)


class _FakeProvider(Provider):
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


def test_load_mcp_configs_http_and_stdio(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """load_mcp_configs loads both stdio and HTTP/SSE MCP server definitions."""
    home = tmp_path / "home"
    proj = tmp_path / "proj"
    (proj / ".agentsx").mkdir(parents=True)
    home.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: home)

    (proj / ".agentsx" / "mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "remote": {
                        "url": "https://mcp.example.com/rpc",
                        "headers": {"Authorization": "Bearer tok"},
                        "timeout": 15.0,
                    },
                    "local": {
                        "command": "uvx",
                        "args": ["mcp-server-git"],
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    configs = load_mcp_configs(project_dir=proj)
    assert configs["remote"].transport == "http"
    assert configs["remote"].url == "https://mcp.example.com/rpc"
    assert configs["remote"].headers == {"Authorization": "Bearer tok"}
    assert configs["local"].transport == "stdio"
    assert configs["local"].command == "uvx"


@pytest.mark.asyncio
async def test_mcp_http_and_sse_resources_and_prompts() -> None:
    """MCPClient supports HTTP JSON, SSE streams, resources, and prompts."""
    responses = [
        MagicMock(
            headers={"content-type": "application/json", "Mcp-Session-Id": "sid-1"},
            json=lambda: {"jsonrpc": "2.0", "id": 1, "result": {}},
            raise_for_status=MagicMock(),
        ),
        MagicMock(
            headers={"content-type": "application/json"},
            json=lambda: {},
            raise_for_status=MagicMock(),
        ),
        MagicMock(
            headers={"content-type": "text/event-stream"},
            text=(
                'data: {"jsonrpc":"2.0","id":2,"result":{"resources":'
                '[{"uri":"file:///a.txt","name":"a"}]}}\n\n'
            ),
            raise_for_status=MagicMock(),
        ),
        MagicMock(
            headers={"content-type": "application/json"},
            json=lambda: {
                "jsonrpc": "2.0",
                "id": 3,
                "result": {"contents": [{"text": "resource body"}]},
            },
            raise_for_status=MagicMock(),
        ),
        MagicMock(
            headers={"content-type": "application/json"},
            json=lambda: {
                "jsonrpc": "2.0",
                "id": 4,
                "result": {
                    "messages": [{"role": "user", "content": {"text": "prompt body"}}]
                },
            },
            raise_for_status=MagicMock(),
        ),
    ]

    mock_http = MagicMock()
    mock_http.post = AsyncMock(side_effect=responses)
    mock_http.aclose = AsyncMock()

    cfg = MCPServerConfig(transport="http", url="https://mcp.example.com/rpc")
    with patch("httpx.AsyncClient", return_value=mock_http):
        async with MCPClient(cfg) as client:
            res_list = await client.list_resources()
            assert res_list[0]["uri"] == "file:///a.txt"
            res_body = await client.read_resource("file:///a.txt")
            assert res_body == "resource body"
            prompt_text = await client.get_prompt("summarize", {"lang": "en"})
            assert prompt_text == "[user] prompt body"

    mock_http.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_mcp_manager_connect_helpers_and_disconnect() -> None:
    """MCPManager tracks clients, registers resource/prompt tools, and disconnects."""
    mock_client = MagicMock()
    mock_client.connect = AsyncMock()
    mock_client.disconnect = AsyncMock()
    mock_client.list_tools = AsyncMock(
        return_value=[{"name": "ping", "description": "Ping tool", "inputSchema": {}}]
    )
    mock_client.call_tool = AsyncMock(return_value="pong")
    mock_client.list_resources = AsyncMock(
        return_value=[{"uri": "doc://1", "name": "Doc 1"}]
    )
    mock_client.read_resource = AsyncMock(return_value="doc text")
    mock_client.get_prompt = AsyncMock(return_value="[user] hello")

    manager = MCPManager()
    registry = ToolRegistry()

    with patch("agentsx.tools.builtin.mcp.manager.MCPClient", return_value=mock_client):
        connected = await manager.connect_all(
            registry,
            {"srv": MCPServerConfig(command="fake-mcp")},
        )

    assert connected == ["srv"]
    assert "mcp_srv_ping" in registry
    assert "mcp_list_resources" in registry
    assert "mcp_read_resource" in registry
    assert "mcp_get_prompt" in registry

    list_res = await registry.call("mcp_list_resources", server="srv")
    assert "doc://1" in list_res.content
    read_res = await registry.call("mcp_read_resource", server="srv", uri="doc://1")
    assert read_res.content == "doc text"
    prompt_res = await registry.call("mcp_get_prompt", server="srv", name="greet")
    assert prompt_res.content == "[user] hello"

    await manager.disconnect_all()
    mock_client.disconnect.assert_awaited_once()
    assert manager.connected_servers == []


@pytest.mark.asyncio
async def test_runtime_aclose_disconnects_mcp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AgentRuntime.aclose disconnects all MCP clients connected at startup."""
    home = tmp_path / "home"
    home.mkdir()
    (tmp_path / ".agentsx").mkdir()
    (tmp_path / ".agentsx" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"demo": {"command": "demo-mcp"}}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(Path, "home", lambda: home)

    mock_client = MagicMock()
    mock_client.connect = AsyncMock()
    mock_client.disconnect = AsyncMock()
    mock_client.list_tools = AsyncMock(return_value=[])

    with patch("agentsx.tools.builtin.mcp.manager.MCPClient", return_value=mock_client):
        cfg = RuntimeConfig(
            provider=_FakeProvider(),
            workspace=tmp_path,
            enable_mcp=True,
            enable_skills=False,
            enable_extensions=False,
        )
        async with await AgentRuntime.create(cfg) as rt:
            assert rt.mcp_manager.connected_servers == ["demo"]

    mock_client.disconnect.assert_awaited_once()
