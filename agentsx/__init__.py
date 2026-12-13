"""AgentsX — Deterministic Replay, Behavioral Testing & Supply-Chain Audit Harness.

Built-in open-standards coding & automation runner (AGENTS.md, SKILL.md, MCP)
paired with first-class VCR record/replay, pytest boundary assertions, and
static/live supply-chain security auditing.
"""

from agentsx.agent import Agent, run_agent_loop
from agentsx.agent.agent import ask
from agentsx.agent.harness import AgentHarness
from agentsx.protocol.messages import Decision
from agentsx.runtime import AgentMode, AgentRuntime, RuntimeConfig
from agentsx.security.auditor import AuditReport, SecurityAuditor
from agentsx.security.policy import ExecutionPolicy
from agentsx.testing import (
    BehaviorContract,
    CassetteProxyServer,
    RecordingProvider,
    ReplayProvider,
    TrajectoryCassette,
    WorkspaceBoundary,
    assert_boundary_contract,
    assert_max_cost_usd,
    assert_max_steps,
    assert_no_external_urls,
    assert_no_files_modified,
    assert_no_secret_leak,
    assert_only_files_modified,
    assert_tool_called,
    assert_tool_never_called,
)
from agentsx.tools import ToolRegistry, tool
from agentsx.tools.builtin import ALL_TOOLS

__version__ = "0.1.0"

__all__ = [
    "ALL_TOOLS",
    "Agent",
    "AgentHarness",
    "AgentMode",
    "AgentRuntime",
    "AuditReport",
    "BehaviorContract",
    "CassetteProxyServer",
    "Decision",
    "ExecutionPolicy",
    "RecordingProvider",
    "ReplayProvider",
    "RuntimeConfig",
    "SecurityAuditor",
    "ToolRegistry",
    "TrajectoryCassette",
    "WorkspaceBoundary",
    "__version__",
    "ask",
    "assert_boundary_contract",
    "assert_max_cost_usd",
    "assert_max_steps",
    "assert_no_external_urls",
    "assert_no_files_modified",
    "assert_no_secret_leak",
    "assert_only_files_modified",
    "assert_tool_called",
    "assert_tool_never_called",
    "run_agent_loop",
    "tool",
]
