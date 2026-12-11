"""Pytest plugin exposing cassette record/replay fixtures for agent tests."""

from collections.abc import Callable
from pathlib import Path

import pytest
from pytest import FixtureRequest, Parser

from agentsx.provider.abc import Provider
from agentsx.testing.cassette import (
    RecordingProvider,
    ReplayProvider,
    TrajectoryCassette,
)


def pytest_addoption(parser: Parser) -> None:
    """Register ``--agentsx-record`` mode option for pytest."""
    group = parser.getgroup("agentsx")
    group.addoption(
        "--agentsx-record",
        action="store",
        default="none",
        choices=["none", "once", "rewrite"],
        help=(
            "AgentsX cassette record mode: 'none' (replay only), "
            "'once' (record missing cassettes), or 'rewrite' (re-record all)."
        ),
    )


@pytest.fixture
def agentsx_record_mode(request: FixtureRequest) -> str:
    """Return active ``--agentsx-record`` option value."""
    val = request.config.getoption("--agentsx-record")
    return str(val or "none")


@pytest.fixture
def agent_cassette_path(request: FixtureRequest) -> Path:
    """Default cassette JSON path scoped to the active test name."""
    root = Path(str(request.config.rootpath))
    safe_name = request.node.name.replace("[", "_").replace("]", "_").replace("/", "_")
    return root / ".agentsx" / "cassettes" / f"{safe_name}.json"


@pytest.fixture
def agent_cassette(
    agent_cassette_path: Path,
    agentsx_record_mode: str,
) -> Callable[[Provider | None], Provider]:
    """Return a factory wrapping or replaying providers via TrajectoryCassette."""

    def _build(live_provider: Provider | None = None) -> Provider:
        if agentsx_record_mode == "rewrite":
            if live_provider is None:
                raise ValueError(
                    "--agentsx-record=rewrite requires a live_provider argument."
                )
            return RecordingProvider(live_provider, save_path=agent_cassette_path)

        if agentsx_record_mode == "once" and not agent_cassette_path.is_file():
            if live_provider is None:
                raise ValueError(
                    "--agentsx-record=once requires live_provider "
                    "when cassette missing."
                )
            return RecordingProvider(live_provider, save_path=agent_cassette_path)

        cassette = TrajectoryCassette.load(agent_cassette_path)
        return ReplayProvider(cassette)

    return _build
