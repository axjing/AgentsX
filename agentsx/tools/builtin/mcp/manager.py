"""MCP server lifecycle manager and resource/prompt tools."""

import json
import logging
from dataclasses import dataclass, field
from typing import Any

from agentsx.tools import TOOLSET_MCP, ToolRegistry, ToolSpec, tool
from agentsx.tools.builtin.mcp.mcp_client import MCPClient, MCPServerConfig

logger = logging.getLogger(__name__)


@dataclass
class MCPServerStatus:
    """Status snapshot for a configured MCP server."""

    name: str
    transport: str
    connected: bool
    tool_names: list[str] = field(default_factory=list)
    error: str = ""


class MCPManager:
    """Manages active MCPClient connections and ensures clean teardown."""

    def __init__(self) -> None:
        self._clients: dict[str, MCPClient] = {}
        self._statuses: dict[str, MCPServerStatus] = {}

    @property
    def connected_servers(self) -> list[str]:
        """Names of currently connected MCP servers."""
        return list(self._clients.keys())

    def get_statuses(self) -> list[MCPServerStatus]:
        """Return connection status snapshots for all attempted servers."""
        return list(self._statuses.values())

    def get_client(self, server_name: str) -> MCPClient | None:
        """Return active MCPClient for *server_name*, if connected."""
        return self._clients.get(server_name)

    async def connect_all(
        self,
        registry: ToolRegistry,
        configs: dict[str, MCPServerConfig],
    ) -> list[str]:
        """Connect to configured MCP servers, register tools, and track clients."""
        connected: list[str] = []
        for server_name, cfg in configs.items():
            client = MCPClient(cfg)
            transport = (
                cfg.transport if cfg.transport != "stdio" or not cfg.url else "http"
            )
            try:
                await client.connect()
                tools = await client.list_tools()
                registered_names: list[str] = []

                for t in tools:
                    raw_name = str(t.get("name", ""))
                    if not raw_name:
                        continue
                    desc = str(t.get("description", f"MCP tool from {server_name}"))
                    schema = t.get("inputSchema")
                    schema_dict = schema if isinstance(schema, dict) else {}

                    tool_name = (
                        raw_name
                        if raw_name.startswith("mcp_")
                        else f"mcp_{server_name}_{raw_name}"
                    )

                    async def _make_caller(
                        _client: MCPClient = client,
                        _name: str = raw_name,
                        **kwargs: Any,
                    ) -> str:
                        return await _client.call_tool(_name, kwargs)

                    registry.register(
                        ToolSpec(
                            name=tool_name,
                            description=desc,
                            fn=_make_caller,
                            parameters=schema_dict,
                            toolset=TOOLSET_MCP,
                        )
                    )
                    registered_names.append(tool_name)

                self._clients[server_name] = client
                self._statuses[server_name] = MCPServerStatus(
                    name=server_name,
                    transport=transport,
                    connected=True,
                    tool_names=registered_names,
                )
                connected.append(server_name)
                logger.info(
                    "Connected MCP server '%s' (%d tools registered)",
                    server_name,
                    len(registered_names),
                )
            except Exception as exc:  # noqa: BLE001
                await client.disconnect()
                self._statuses[server_name] = MCPServerStatus(
                    name=server_name,
                    transport=transport,
                    connected=False,
                    error=str(exc),
                )
                logger.warning(
                    "Failed to connect MCP server '%s': %s",
                    server_name,
                    exc,
                )

        if connected:
            self.register_helper_tools(registry)
        return connected

    def register_helper_tools(self, registry: ToolRegistry) -> None:
        """Register MCP resource and prompt inspection tools bound to this manager."""
        mgr = self

        @tool(
            name="mcp_list_resources",
            description="List resources exposed by a connected MCP server.",
            toolset=TOOLSET_MCP,
        )
        async def _list_resources(server: str) -> str:
            client = mgr.get_client(server)
            if client is None:
                return f"Error: MCP server '{server}' is not connected."
            items = await client.list_resources()
            if not items:
                return f"No resources exposed by '{server}'."
            return "\n".join(
                f"- {r.get('uri', '')}: {r.get('name', '')}" for r in items
            )

        @tool(
            name="mcp_read_resource",
            description="Read a resource URI from a connected MCP server.",
            toolset=TOOLSET_MCP,
        )
        async def _read_resource(server: str, uri: str) -> str:
            client = mgr.get_client(server)
            if client is None:
                return f"Error: MCP server '{server}' is not connected."
            return await client.read_resource(uri)

        @tool(
            name="mcp_get_prompt",
            description="Retrieve a prompt template from a connected MCP server.",
            toolset=TOOLSET_MCP,
        )
        async def _get_prompt(server: str, name: str, arguments: str = "{}") -> str:
            client = mgr.get_client(server)
            if client is None:
                return f"Error: MCP server '{server}' is not connected."
            try:
                parsed = json.loads(arguments)
            except json.JSONDecodeError:
                return f"Error: invalid arguments JSON: {arguments}"
            if not isinstance(parsed, dict):
                return "Error: arguments must be a JSON object."
            str_args = {str(k): str(v) for k, v in parsed.items()}
            return await client.get_prompt(name, str_args)

        registry.register_all(_list_resources, _read_resource, _get_prompt)

    async def disconnect_all(self) -> None:
        """Disconnect all tracked MCP servers and clear state."""
        for name, client in list(self._clients.items()):
            try:
                await client.disconnect()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Error disconnecting MCP server '%s': %s", name, exc)
        self._clients.clear()
