"""Security policy and tool-level access control.

Three-tier decision model: ALLOW, PROMPT, FORBIDDEN.
Plus path guards, command guards, resource limits, and persistent rules.
"""

from agentsx.security.auditor import (
    AuditFinding,
    AuditReport,
    AuditSeverity,
    SecurityAuditor,
)
from agentsx.security.command_guard import CommandCheckResult, CommandGuard, ThreatLevel
from agentsx.security.discovery import (
    InstalledAgentTarget,
    discover_installed_agent_configs,
)
from agentsx.security.lockfile import (
    AuditLockfile,
    generate_lockfile,
    verify_lockfile,
)
from agentsx.security.path_guard import PathCheckResult, PathGuard
from agentsx.security.policy import ExecutionPolicy, Rule
from agentsx.security.resource_limits import ResourceLimits, get_limits
from agentsx.security.sandbox import (
    SandboxStatus,
    detect_sandbox_backend,
    wrap_subprocess_command,
)
from agentsx.security.saved_rules import SavedRule, SavedRulesStore

__all__ = [
    "AuditFinding",
    "AuditLockfile",
    "AuditReport",
    "AuditSeverity",
    "CommandCheckResult",
    "CommandGuard",
    "ExecutionPolicy",
    "InstalledAgentTarget",
    "PathCheckResult",
    "PathGuard",
    "ResourceLimits",
    "Rule",
    "SandboxStatus",
    "SavedRule",
    "SavedRulesStore",
    "SecurityAuditor",
    "ThreatLevel",
    "detect_sandbox_backend",
    "discover_installed_agent_configs",
    "generate_lockfile",
    "get_limits",
    "verify_lockfile",
    "wrap_subprocess_command",
]
