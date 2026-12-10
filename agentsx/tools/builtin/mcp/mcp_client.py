"""MCP (Model Context Protocol) client supporting stdio and HTTP/SSE transports."""

import asyncio
import json
import shutil
from dataclasses import dataclass
from typing import Any

import httpx

from agentsx.tools import TOOLSET_MCP, tool


@dataclass
class MCPServerConfig:
    """Configuration for an MCP server connection."""

    command: str = ""
    args: list[str] | None = None
    env: dict[str, str] | None = None
    timeout: float = 30.0
    transport: str = "stdio"
    url: str = ""
    headers: dict[str, str] | None = None


class MCPClient:
    """Lightweight asynchronous MCP client for stdio and HTTP/SSE transports."""

    def __init__(self, config: MCPServerConfig) -> None:
        self._config = config
        self._process: asyncio.subprocess.Process | None = None
        self._http_client: httpx.AsyncClient | None = None
        self._http_session_id: str = ""
        self._message_id = 0

    @property
    def is_http(self) -> bool:
        """Whether this client uses HTTP/SSE transport."""
        return self._config.transport.lower() in ("http", "sse") or (
            not self._config.command and bool(self._config.url)
        )

    async def connect(self) -> None:
        """Connect to the MCP server and perform the initialize handshake.

        Raises:
            ConnectionError: If subprocess fails to start or stream is unavailable.
        """
        if self.is_http:
            if not self._config.url:
                raise ConnectionError("MCP HTTP/SSE server URL is empty")
            self._http_client = httpx.AsyncClient(
                timeout=self._config.timeout,
                headers=self._config.headers or {},
                follow_redirects=True,
            )
        else:
            cmd = shutil.which(self._config.command) or self._config.command
            args = [cmd] + (self._config.args or [])
            self._process = await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=self._config.env,
            )

        await self._send_request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {
                    "name": "agentsx",
                    "version": "0.1.0",
                },
            },
        )
        await self._send_notification("notifications/initialized")

    async def disconnect(self) -> None:
        """Close the MCP transport (subprocess or HTTP client)."""
        if self._http_client is not None:
            try:
                await self._http_client.aclose()
            finally:
                self._http_client = None
                self._http_session_id = ""

        if self._process is not None:
            try:
                if self._process.returncode is None:
                    self._process.terminate()
                    try:
                        await asyncio.wait_for(self._process.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        self._process.kill()
                        await self._process.wait()
            except ProcessLookupError:
                pass
            finally:
                self._process = None

    async def __aenter__(self) -> "MCPClient":
        """Async context manager entry."""
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        """Async context manager exit."""
        await self.disconnect()

    async def list_tools(self) -> list[dict[str, Any]]:
        """List available tools on the MCP server."""
        result = await self._send_request("tools/list", {})
        tools = result.get("tools", [])
        if isinstance(tools, list):
            return [t for t in tools if isinstance(t, dict)]
        return []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        """Call a tool on the MCP server."""
        result = await self._send_request(
            "tools/call",
            {
                "name": name,
                "arguments": arguments,
            },
        )
        content = result.get("content", [])
        if not content:
            if "text" in result:
                return str(result["text"])
            return "(no output)"
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "\n".join(parts) if parts else "(no output)"

    async def list_resources(self) -> list[dict[str, Any]]:
        """List resources exposed by the MCP server."""
        result = await self._send_request("resources/list", {})
        resources = result.get("resources", [])
        if isinstance(resources, list):
            return [r for r in resources if isinstance(r, dict)]
        return []

    async def read_resource(self, uri: str) -> str:
        """Read a resource by URI from the MCP server."""
        result = await self._send_request("resources/read", {"uri": uri})
        contents = result.get("contents", [])
        if not isinstance(contents, list) or not contents:
            return "(empty resource)"
        parts: list[str] = []
        for item in contents:
            if isinstance(item, dict):
                if "text" in item:
                    parts.append(str(item["text"]))
                elif "blob" in item:
                    parts.append(f"[binary blob: {len(str(item['blob']))} chars]")
        return "\n".join(parts) if parts else "(empty resource)"

    async def list_prompts(self) -> list[dict[str, Any]]:
        """List prompt templates exposed by the MCP server."""
        result = await self._send_request("prompts/list", {})
        prompts = result.get("prompts", [])
        if isinstance(prompts, list):
            return [p for p in prompts if isinstance(p, dict)]
        return []

    async def get_prompt(
        self,
        name: str,
        arguments: dict[str, str] | None = None,
    ) -> str:
        """Retrieve a rendered prompt template from the MCP server."""
        params: dict[str, Any] = {"name": name}
        if arguments:
            params["arguments"] = arguments
        result = await self._send_request("prompts/get", params)
        messages = result.get("messages", [])
        if not isinstance(messages, list) or not messages:
            return str(result.get("description", "(empty prompt)"))
        parts: list[str] = []
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            role = str(msg.get("role", "user"))
            content = msg.get("content", "")
            if isinstance(content, dict):
                content = str(content.get("text", ""))
            parts.append(f"[{role}] {content}")
        return "\n".join(parts) if parts else "(empty prompt)"

    async def _send_notification(
        self,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> None:
        """Send a JSON-RPC notification (no response expected)."""
        notification: dict[str, Any] = {
            "jsonrpc": "2.0",
            "method": method,
        }
        if params is not None:
            notification["params"] = params

        if self.is_http:
            if self._http_client is None:
                return
            headers = {"Content-Type": "application/json"}
            if self._http_session_id:
                headers["Mcp-Session-Id"] = self._http_session_id
            try:
                await self._http_client.post(
                    self._config.url,
                    json=notification,
                    headers=headers,
                )
            except httpx.HTTPError:
                pass
            return

        if not self._process or not self._process.stdin:
            return
        payload = json.dumps(notification) + "\n"
        self._process.stdin.write(payload.encode())
        await self._process.stdin.drain()

    async def _send_request(
        self,
        method: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """Send a JSON-RPC request and await the response."""
        self._message_id += 1
        req_id = self._message_id
        request: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params,
        }

        if self.is_http:
            return await self._send_http_request(request, req_id)

        if not self._process or not self._process.stdin or not self._process.stdout:
            raise ConnectionError("MCP server not connected")

        payload = json.dumps(request) + "\n"
        self._process.stdin.write(payload.encode())
        await self._process.stdin.drain()

        while True:
            line = await asyncio.wait_for(
                self._process.stdout.readline(),
                timeout=self._config.timeout,
            )
            if not line:
                raise ConnectionError(
                    "MCP server process closed connection unexpectedly"
                )
            line_str = line.decode().strip()
            if not line_str:
                continue
            try:
                data = json.loads(line_str)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict) and data.get("id") == req_id:
                return _extract_rpc_result(data)

    async def _send_http_request(
        self,
        request: dict[str, Any],
        req_id: int,
    ) -> dict[str, Any]:
        """Send a JSON-RPC request over HTTP or SSE and parse the response."""
        if self._http_client is None:
            raise ConnectionError("MCP HTTP client not connected")

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self._http_session_id:
            headers["Mcp-Session-Id"] = self._http_session_id

        try:
            response = await self._http_client.post(
                self._config.url,
                json=request,
                headers=headers,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise ConnectionError(f"MCP HTTP request failed: {exc}") from exc

        session_hdr = response.headers.get("Mcp-Session-Id")
        if session_hdr:
            self._http_session_id = session_hdr

        content_type = response.headers.get("content-type", "").lower()
        if "text/event-stream" in content_type:
            for raw_line in response.text.splitlines():
                stripped = raw_line.strip()
                if not stripped.startswith("data:"):
                    continue
                payload_text = stripped[5:].strip()
                if not payload_text or payload_text == "[DONE]":
                    continue
                try:
                    data = json.loads(payload_text)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict) and data.get("id") == req_id:
                    return _extract_rpc_result(data)
            raise ConnectionError("MCP SSE response ended without matching message ID")

        data = response.json()
        if not isinstance(data, dict):
            raise RuntimeError("Invalid MCP HTTP JSON-RPC response")
        return _extract_rpc_result(data)


def _extract_rpc_result(data: dict[str, Any]) -> dict[str, Any]:
    """Extract JSON-RPC result or raise RuntimeError on JSON-RPC error."""
    if "error" in data:
        err = data["error"]
        err_msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
        raise RuntimeError(f"MCP server error: {err_msg}")
    result_val = data.get("result", {})
    if isinstance(result_val, dict):
        return result_val
    return {}


@tool(
    description="Call a tool on an external MCP server (stdio transport).",
    toolset=TOOLSET_MCP,
)
async def tool_mcp_call(
    server_command: str,
    tool_name: str,
    arguments: str = "{}",
    server_args: str = "",
    timeout: float = 30.0,
) -> str:
    """Call a tool on an external MCP server.

    Args:
        server_command: Command to start the MCP server.
        tool_name: Name of the tool to call.
        arguments: JSON string of tool arguments.
        server_args: Space-separated arguments for the server command.
        timeout: Timeout in seconds for the MCP server call.

    Returns:
        The tool result as text.
    """
    try:
        args = json.loads(arguments)
    except json.JSONDecodeError:
        return f"Error: invalid arguments JSON: {arguments}"
    if not isinstance(args, dict):
        return f"Error: arguments must be a JSON object, got {type(args).__name__}"

    server_arg_list = server_args.split() if server_args else []
    config = MCPServerConfig(
        command=server_command,
        args=server_arg_list,
        timeout=timeout,
    )
    client = MCPClient(config)
    try:
        await client.connect()
        return await client.call_tool(tool_name, args)
    except (ConnectionError, OSError, RuntimeError, json.JSONDecodeError) as exc:
        return f"MCP error: {exc}"
    except asyncio.TimeoutError:
        return f"MCP error: operation timed out after {timeout}s"
    finally:
        await client.disconnect()
