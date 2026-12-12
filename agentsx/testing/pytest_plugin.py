"""Pytest plugin exposing cassette record/replay and stub fixtures for agent tests."""

from collections.abc import Callable
from pathlib import Path
from typing import Protocol

import pytest
from pytest import FixtureRequest, Parser

from agentsx.provider.abc import Provider
from agentsx.testing.cassette import (
    DEFAULT_STUB_TOOL_PATTERNS,
    RecordingProvider,
    ReplayProvider,
    StubToolRegistry,
    TrajectoryCassette,
)
from agentsx.tools import ToolRegistry
from agentsx.tools.builtin import ALL_TOOLS


class CassetteFactory(Protocol):
    """Callable factory returned by the ``agent_cassette`` fixture."""

    def __call__(
        self,
        live_provider: Provider | None = None,
        *,
        strict: bool = False,
        fork_at_step: int = 0,
        fork_provider: Provider | None = None,
    ) -> Provider: ...


class StubToolsFactory(Protocol):
    """Callable factory returned by the ``agent_stub_tools`` fixture."""

    def __call__(
        self,
        inner: ToolRegistry | None = None,
        *,
        stub_patterns: tuple[str, ...] = DEFAULT_STUB_TOOL_PATTERNS,
        cassette_path: Path | None = None,
    ) -> StubToolRegistry: ...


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
) -> CassetteFactory:
    """Return a factory wrapping or replaying providers via TrajectoryCassette."""

    def _build(
        live_provider: Provider | None = None,
        *,
        strict: bool = False,
        fork_at_step: int = 0,
        fork_provider: Provider | None = None,
    ) -> Provider:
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
        return ReplayProvider(
            cassette,
            strict=strict,
            fork_at_step=fork_at_step,
            fork_provider=fork_provider,
        )

    return _build


@pytest.fixture
def agent_stub_tools(agent_cassette_path: Path) -> StubToolsFactory:
    """Return a factory wrapping ToolRegistry in StubToolRegistry from cassette."""

    def _build(
        inner: ToolRegistry | None = None,
        *,
        stub_patterns: tuple[str, ...] = DEFAULT_STUB_TOOL_PATTERNS,
        cassette_path: Path | None = None,
    ) -> StubToolRegistry:
        target_path = cassette_path or agent_cassette_path
        cassette = TrajectoryCassette.load(target_path)
        registry = inner
        if registry is None:
            registry = ToolRegistry()
            registry.register_all(*ALL_TOOLS)
        return StubToolRegistry(registry, cassette, stub_patterns=stub_patterns)

    return _build


__all__ = [
    "Callable",
    "CassetteFactory",
    "StubToolsFactory",
    "agent_cassette",
    "agent_cassette_path",
    "agent_stub_tools",
    "agentsx_record_mode",
    "pytest_addoption",
]
