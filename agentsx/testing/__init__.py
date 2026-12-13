"""Testing utilities: VCR recording/replay, counterfactual fork, and assertions."""

from agentsx.testing.assertions import (
    AgentTraceAssertionError,
    BehaviorContract,
    WorkspaceBoundary,
    WorkspaceDiff,
    assert_boundary_contract,
    assert_max_cost_usd,
    assert_max_steps,
    assert_no_external_urls,
    assert_no_files_modified,
    assert_no_secret_leak,
    assert_no_watchdog_loops,
    assert_only_files_modified,
    assert_output_matches_schema,
    assert_tool_called,
    assert_tool_never_called,
    assert_tool_sequence,
)
from agentsx.testing.cassette import (
    CassetteStep,
    ForkDiffSummary,
    RecordingProvider,
    ReplayProvider,
    StubToolRegistry,
    TrajectoryCassette,
    build_fork_diff,
    compute_request_digest,
    redact_secrets,
)
from agentsx.testing.html_report import (
    render_cassette_html,
    render_fork_diff_html,
    render_gate_html,
)
from agentsx.testing.importers import import_trajectory
from agentsx.testing.proxy import CassetteProxyServer
from agentsx.testing.viewer import discover_workspace_artifacts, load_view_html

__all__ = [
    "AgentTraceAssertionError",
    "BehaviorContract",
    "CassetteProxyServer",
    "CassetteStep",
    "ForkDiffSummary",
    "RecordingProvider",
    "ReplayProvider",
    "StubToolRegistry",
    "TrajectoryCassette",
    "WorkspaceBoundary",
    "WorkspaceDiff",
    "assert_boundary_contract",
    "assert_max_cost_usd",
    "assert_max_steps",
    "assert_no_external_urls",
    "assert_no_files_modified",
    "assert_no_secret_leak",
    "assert_no_watchdog_loops",
    "assert_only_files_modified",
    "assert_output_matches_schema",
    "assert_tool_called",
    "assert_tool_never_called",
    "assert_tool_sequence",
    "build_fork_diff",
    "compute_request_digest",
    "discover_workspace_artifacts",
    "import_trajectory",
    "load_view_html",
    "redact_secrets",
    "render_cassette_html",
    "render_fork_diff_html",
    "render_gate_html",
]
