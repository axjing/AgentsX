"""Built-in tool implementations.

Tools are organized by risk level:
    - read/: Filesystem read-only tools
    - write/: Filesystem mutation tools
    - exec/: Shell command execution
    - web/: Network fetch/search tools
    - orchestration/: Sub-agent spawning, task planning, and memory
    - mcp/: External MCP server tool calls

All tools are exposed via the ``ALL_TOOLS`` constant for easy registration::

    from agentsx.tools.builtin import ALL_TOOLS
    registry.register_all(*ALL_TOOLS)
"""

from agentsx.tools.builtin.exec.shell import (
    tool_bash,
    tool_bash_background,
    tool_process_status,
    tool_process_stop,
)
from agentsx.tools.builtin.mcp.mcp_client import tool_mcp_call
from agentsx.tools.builtin.orchestration.memory import tool_remember
from agentsx.tools.builtin.orchestration.planner import tool_plan
from agentsx.tools.builtin.orchestration.schedule import tool_schedule
from agentsx.tools.builtin.orchestration.skills import (
    tool_create_skill,
    tool_read_skill_resource,
    tool_use_skill,
)
from agentsx.tools.builtin.orchestration.subagent import spawn_agent
from agentsx.tools.builtin.orchestration.toolsets import tool_request_toolset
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

ALL_TOOLS = [
    tool_file_read,
    tool_file_write,
    tool_file_edit,
    tool_file_delete,
    tool_file_glob,
    tool_file_grep,
    tool_list_dir,
    tool_repo_outline,
    tool_bash,
    tool_bash_background,
    tool_process_status,
    tool_process_stop,
    tool_web_fetch,
    tool_web_search,
    spawn_agent,
    tool_plan,
    tool_remember,
    tool_schedule,
    tool_create_skill,
    tool_use_skill,
    tool_read_skill_resource,
    tool_request_toolset,
    tool_mcp_call,
]

__all__ = [
    "ALL_TOOLS",
    "tool_file_read",
    "tool_file_write",
    "tool_file_edit",
    "tool_file_delete",
    "tool_file_glob",
    "tool_file_grep",
    "tool_list_dir",
    "tool_repo_outline",
    "tool_bash",
    "tool_bash_background",
    "tool_process_status",
    "tool_process_stop",
    "spawn_agent",
    "tool_plan",
    "tool_remember",
    "tool_schedule",
    "tool_create_skill",
    "tool_use_skill",
    "tool_read_skill_resource",
    "tool_request_toolset",
    "tool_web_fetch",
    "tool_web_search",
    "tool_mcp_call",
]
