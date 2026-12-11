"""Testing utilities: VCR recording/replay, counterfactual fork, and assertions."""

from agentsx.testing.assertions import (
    AgentTraceAssertionError,
    assert_max_cost_usd,
    assert_max_steps,
    assert_no_watchdog_loops,
    assert_only_files_modified,
    assert_tool_called,
    assert_tool_never_called,
)
from agentsx.testing.cassette import (
    CassetteStep,
    RecordingProvider,
    ReplayProvider,
    TrajectoryCassette,
    compute_request_digest,
    redact_secrets,
)

__all__ = [
    "AgentTraceAssertionError",
    "CassetteStep",
    "RecordingProvider",
    "ReplayProvider",
    "TrajectoryCassette",
    "assert_max_cost_usd",
    "assert_max_steps",
    "assert_no_watchdog_loops",
    "assert_only_files_modified",
    "assert_tool_called",
    "assert_tool_never_called",
    "compute_request_digest",
    "redact_secrets",
]
