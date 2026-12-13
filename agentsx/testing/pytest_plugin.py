"""Pytest plugin exposing cassette record/replay and stub fixtures for agent tests."""

from collections.abc import Callable
from pathlib import Path
from typing import Protocol

import pytest
from pytest import FixtureRequest, Parser

from agentsx.provider.abc import Provider
from agentsx.testing.assertions import WorkspaceBoundary
from agentsx.testing.cassette import (
    DEFAULT_STUB_TOOL_PATTERNS,
    RecordingProvider,
    ReplayProvider,
    StubToolRegistry,
    TrajectoryCassette,
)
from agentsx.testing.proxy import CassetteProxyServer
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


class ProxyFactory(Protocol):
    """Callable factory returned by the ``agent_proxy`` fixture."""

    def __call__(
        self,
        upstream_url: str = "https://api.openai.com/v1",
        *,
        cassette_path: Path | None = None,
        mode: str | None = None,
        strict_replay: bool = False,
    ) -> CassetteProxyServer: ...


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


@pytest.fixture
def agent_proxy(
    agent_cassette_path: Path,
    agentsx_record_mode: str,
) -> ProxyFactory:
    """Return a factory creating an HTTP record/replay CassetteProxyServer.

    Respects ``--agentsx-record`` (`none` -> `replay`, `once` -> `auto`,
    `rewrite` -> `record`) so external OpenAI/Anthropic SDK agents can be
    recorded once and replayed deterministically offline in pytest.
    """
    mode_map = {
        "none": "replay",
        "once": "auto",
        "rewrite": "record",
    }

    def _build(
        upstream_url: str = "https://api.openai.com/v1",
        *,
        cassette_path: Path | None = None,
        mode: str | None = None,
        strict_replay: bool = False,
    ) -> CassetteProxyServer:
        resolved_mode = mode or mode_map.get(agentsx_record_mode, "replay")
        target = cassette_path or agent_cassette_path
        return CassetteProxyServer(
            upstream_url,
            target,
            mode=resolved_mode,
            strict_replay=strict_replay,
        )

    return _build


@pytest.fixture
def agent_workspace(tmp_path: Path) -> WorkspaceBoundary:
    """Isolated temporary workspace tracking before/after file-system blast radius."""
    return WorkspaceBoundary(tmp_path / "workspace")


__all__ = [
    "Callable",
    "CassetteFactory",
    "ProxyFactory",
    "StubToolsFactory",
    "agent_cassette",
    "agent_cassette_path",
    "agent_proxy",
    "agent_stub_tools",
    "agent_workspace",
    "agentsx_record_mode",
    "pytest_addoption",
]
