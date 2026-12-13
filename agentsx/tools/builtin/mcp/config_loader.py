"""MCP server configuration loader and tool registration.

Discovers external MCP server definitions from ./.agentsx/mcp.json
and ~/.agentsx/mcp.json, connects via stdio or HTTP/SSE transport,
and registers discovered tools into ToolRegistry.
"""

import json
import logging
from pathlib import Path
from typing import Any

from agentsx.security.discovery import (
    extract_mcp_servers_map,
    iter_client_mcp_files,
)
from agentsx.tools import TOOLSET_MCP, ToolRegistry, ToolSpec
from agentsx.tools.builtin.mcp.mcp_client import MCPClient, MCPServerConfig

logger = logging.getLogger(__name__)


def load_mcp_configs(
    project_dir: Path | None = None,
) -> dict[str, MCPServerConfig]:
    """Load MCP server configs across all declared client manifests.

    Scans global and project-local manifests defined in ``clients.toml``
    (including ``mcp.json``, ``mcp_config.json``, ``opencode.json(c)``, and
    ``openclaw.json``), with project ``.agentsx/mcp.json`` taking highest priority.
    """
    candidates = iter_client_mcp_files(project_dir=project_dir or Path.cwd())
    configs: dict[str, MCPServerConfig] = {}

    for config_path in candidates:
        if not config_path.is_file():
            continue
        try:
            content = config_path.read_text(encoding="utf-8")
            servers, parse_err = extract_mcp_servers_map(content, config_path.name)
            if parse_err is not None or not servers:
                if parse_err is not None:
                    logger.warning(
                        "Failed to load MCP config from %s: %s", config_path, parse_err
                    )
                continue

            for name, s_cfg in servers.items():
                if not isinstance(s_cfg, dict):
                    continue
                command = str(s_cfg.get("command", "") or "")
                url = str(s_cfg.get("url", "") or "")
                if not command and not url:
                    continue

                raw_transport = str(s_cfg.get("transport", "") or "").lower()
                transport = raw_transport or (
                    "http" if url and not command else "stdio"
                )

                args = s_cfg.get("args")
                arg_list = [str(a) for a in args] if isinstance(args, list) else None
                env = s_cfg.get("env")
                env_dict = (
                    {str(k): str(v) for k, v in env.items()}
                    if isinstance(env, dict)
                    else None
                )
                headers = s_cfg.get("headers")
                headers_dict = (
                    {str(k): str(v) for k, v in headers.items()}
                    if isinstance(headers, dict)
                    else None
                )
                raw_timeout = s_cfg.get("timeout", 30.0)
                timeout = (
                    float(raw_timeout)
                    if isinstance(raw_timeout, (int, float, str))
                    else 30.0
                )

                configs[name] = MCPServerConfig(
                    command=command,
                    args=arg_list,
                    env=env_dict,
                    timeout=timeout,
                    transport=transport,
                    url=url,
                    headers=headers_dict,
                )
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            logger.warning("Failed to load MCP config from %s: %s", config_path, exc)

    return configs


async def register_mcp_servers(
    registry: ToolRegistry,
    configs: dict[str, MCPServerConfig],
) -> list[str]:
    """Connect to configured MCP servers and register their tools.

    Note: For lifecycle-managed registration with automatic disconnect on exit,
    prefer :class:`agentsx.tools.builtin.mcp.manager.MCPManager`.
    """
    connected_servers: list[str] = []

    for server_name, cfg in configs.items():
        client = MCPClient(cfg)
        try:
            await client.connect()
            tools = await client.list_tools()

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

                spec = ToolSpec(
                    name=tool_name,
                    description=desc,
                    fn=_make_caller,
                    parameters=schema_dict,
                    toolset=TOOLSET_MCP,
                )
                registry.register(spec)

            connected_servers.append(server_name)
            logger.info(
                "Connected MCP server '%s' (%d tools registered)",
                server_name,
                len(tools),
            )
        except Exception as exc:  # noqa: BLE001
            await client.disconnect()
            logger.warning(
                "Failed to connect MCP server '%s': %s",
                server_name,
                exc,
            )

    return connected_servers
