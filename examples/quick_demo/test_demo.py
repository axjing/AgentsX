"""Offline $0 quick demo verifying replay, assertions, and audit."""

from pathlib import Path

import pytest

from agentsx import Agent
from agentsx.security.auditor import SecurityAuditor
from agentsx.testing import (
    ReplayProvider,
    TrajectoryCassette,
    assert_max_cost_usd,
    assert_tool_called,
    assert_tool_never_called,
)

DEMO_DIR = Path(__file__).resolve().parent
DEMO_CASSETTE = DEMO_DIR / ".agentsx" / "cassettes" / "demo_fix.json"


@pytest.mark.asyncio
async def test_quick_demo_offline_replay() -> None:
    """Replay recorded cassette without any API keys and assert trace invariants."""
    cassette = TrajectoryCassette.load(DEMO_CASSETTE)
    provider = ReplayProvider(cassette)

    async with Agent(
        model_name=cassette.model_id,
        provider=provider,
        workspace=DEMO_DIR,
        mode="safe",
    ) as agent:
        events = [
            ev async for ev in agent.run("Read SKILL.md and report verification steps.")
        ]

    assert_tool_called(events, "tool_file_read", min_calls=1)
    assert_tool_never_called(events, "tool_bash")
    assert_max_cost_usd(events, cassette.model_id, max_usd=0.01)


def test_quick_demo_audit_clean() -> None:
    """Verify demo SKILL.md passes strict security audit cleanly."""
    report = SecurityAuditor().audit_path(DEMO_DIR)
    assert report.passed(strict=True)
    assert report.scanned_files >= 1
