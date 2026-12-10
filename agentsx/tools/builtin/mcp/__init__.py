"""Built-in MCP client, manager, and configuration loader."""

from agentsx.tools.builtin.mcp.config_loader import (
    load_mcp_configs,
    register_mcp_servers,
)
from agentsx.tools.builtin.mcp.manager import MCPManager, MCPServerStatus
from agentsx.tools.builtin.mcp.mcp_client import (
    MCPClient,
    MCPServerConfig,
    tool_mcp_call,
)

__all__ = [
    "MCPClient",
    "MCPManager",
    "MCPServerConfig",
    "MCPServerStatus",
    "load_mcp_configs",
    "register_mcp_servers",
    "tool_mcp_call",
]
