"""Tests for Wave 2 efficiency: lazy toolsets, Repo Map, and ContextVar isolation."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from agentsx.agent.loop import run_agent_loop
from agentsx.agent.subagent import SubAgentConfig, SubAgentRuntime
from agentsx.cli.commands import cmd_cost
from agentsx.context.plan import get_active_plan
from agentsx.protocol.events import (
    ErrorEvent,
    StreamEvent,
    TextStreamEvent,
    UsageStreamEvent,
)
from agentsx.protocol.messages import AgentMessage, Decision, MessageRole
from agentsx.provider import Model, Provider, estimate_cost_usd
from agentsx.provider.transport import AnthropicTransport
from agentsx.runtime import AgentRuntime, RuntimeConfig
from agentsx.tools import tool
from agentsx.tools.builtin.orchestration.skills import (
    get_active_registry,
    get_discovered_skills,
)
from agentsx.tools.builtin.orchestration.subagent import _EXECUTOR_MODEL_VAR
from agentsx.tools.builtin.read.filesystem import tool_repo_outline


class _DummyProvider(Provider):
    def __init__(self, reply: str = "ok") -> None:
        self.model = Model(id="gpt-4o-mini", provider_name="openai", max_tokens=1024)
        self.tools = None
        self._reply = reply

    async def stream(self, messages: list[AgentMessage]) -> AsyncIterator[StreamEvent]:
        yield TextStreamEvent(text=self._reply)

    def format_messages(self, messages: list[AgentMessage]) -> list[dict[str, object]]:
        return []


@pytest.mark.asyncio
async def test_lazy_tools_progressive_activation(tmp_path: Path) -> None:
    """lazy_tools starts with read + tool_request_toolset and unlocks on demand."""
    (tmp_path / "main.py").write_text(
        "def hello():\n    return 'hi'\n", encoding="utf-8"
    )
    cfg = RuntimeConfig(
        workspace=tmp_path,
        lazy_tools=True,
        enable_mcp=False,
        enable_skills=False,
        enable_extensions=False,
        provider=_DummyProvider(),
    )
    async with await AgentRuntime.create(cfg) as runtime:
        reg = runtime.tools
        assert reg is not None
        visible_initial = {
            t["function"]["name"]  # type: ignore[index]
            for t in reg.to_openai_tools()
        }
        assert "tool_file_read" in visible_initial
        assert "tool_repo_outline" in visible_initial
        assert "tool_request_toolset" in visible_initial
        assert "tool_file_write" not in visible_initial
        assert "tool_bash" not in visible_initial

        catalog = reg.format_toolset_catalog()
        assert "**write**" in catalog
        assert "**exec**" in catalog

        res = await reg.call("tool_request_toolset", toolset="write")
        assert not res.is_error
        assert "tool_file_write" in res.content

        visible_after = {
            t["function"]["name"]  # type: ignore[index]
            for t in reg.to_openai_tools()
        }
        assert "tool_file_write" in visible_after
        assert "tool_bash" not in visible_after


def test_tool_repo_outline_python_and_ts(tmp_path: Path) -> None:
    """tool_repo_outline extracts Python AST classes/defs and TypeScript symbols."""
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "engine.py").write_text(
        "class Engine:\n"
        "    def run(self) -> None:\n"
        "        pass\n\n"
        "def boot() -> int:\n"
        "    return 1\n",
        encoding="utf-8",
    )
    (tmp_path / "pkg" / "view.ts").write_text(
        "export interface Props { id: string }\nexport function renderView() {}\n",
        encoding="utf-8",
    )
    outline = tool_repo_outline(str(tmp_path), max_files=10)
    assert "pkg/engine.py:" in outline
    assert "class Engine" in outline
    assert "Engine.run" in outline
    assert "def boot" in outline
    assert "pkg/view.ts:" in outline
    assert "Props" in outline
    assert "renderView" in outline


@pytest.mark.asyncio
async def test_contextvar_isolation_concurrent_runtimes(tmp_path: Path) -> None:
    """Two concurrent AgentRuntimes keep independent TaskPlans and skills."""
    ws_a = tmp_path / "proj_a"
    ws_b = tmp_path / "proj_b"
    for ws, skill_name in ((ws_a, "alpha-skill"), (ws_b, "beta-skill")):
        sdir = ws / ".agentsx" / "skills" / skill_name
        sdir.mkdir(parents=True)
        (sdir / "SKILL.md").write_text(
            f"---\nname: {skill_name}\ndescription: test\n---\nBody\n",
            encoding="utf-8",
        )

    cfg_a = RuntimeConfig(
        workspace=ws_a,
        enable_mcp=False,
        enable_extensions=False,
        provider=_DummyProvider(),
    )
    cfg_b = RuntimeConfig(
        workspace=ws_b,
        enable_mcp=False,
        enable_extensions=False,
        provider=_DummyProvider(),
    )

    observed: dict[str, tuple[list[str], list[str], bool]] = {}

    async def run_one(key: str, rt: AgentRuntime, task_title: str) -> None:
        recorded = False
        async for _ in rt.prompt("hi"):
            if not recorded:
                plan = get_active_plan()
                plan.add_task(task_title)
                skills = [s.name for s in get_discovered_skills()]
                titles = [t.title for t in plan.tasks]
                same_reg = get_active_registry() is rt.tools
                await asyncio.sleep(0.01)
                observed[key] = (skills, titles, same_reg)
                recorded = True

    async with (
        await AgentRuntime.create(cfg_a) as rt_a,
        await AgentRuntime.create(cfg_b) as rt_b,
    ):
        await asyncio.gather(
            run_one("a", rt_a, "task_alpha"),
            run_one("b", rt_b, "task_beta"),
        )

    assert "alpha-skill" in observed["a"][0]
    assert "beta-skill" not in observed["a"][0]
    assert observed["a"][1] == ["task_alpha"]
    assert observed["a"][2] is True

    assert "beta-skill" in observed["b"][0]
    assert "alpha-skill" not in observed["b"][0]
    assert observed["b"][1] == ["task_beta"]
    assert observed["b"][2] is True


def test_subagent_inherits_workspace_policy_and_tools(tmp_path: Path) -> None:
    """SubAgentRuntime supports reversible policy, repo_outline, and list_dir."""
    cfg = SubAgentConfig(
        model_name="gpt-4o-mini",
        workdir=str(tmp_path),
        mode="reversible",
    )
    rt = SubAgentRuntime(cfg, provider=_DummyProvider())
    tool_names = {t.name for t in rt._tools.list_tools()}
    assert "tool_repo_outline" in tool_names
    assert "tool_list_dir" in tool_names
    assert (
        rt.policy.evaluate("tool_file_write", {"path": str(tmp_path / "x.py")})
        == Decision.ALLOW
    )
    assert (
        rt.policy.evaluate("tool_file_write", {"path": str(tmp_path.parent / "x.py")})
        == Decision.FORBIDDEN
    )


def test_catalog_pricing_and_cost_command() -> None:
    """estimate_cost_usd computes cached/uncached costs and cmd_cost formats them."""
    usage = {
        "prompt_tokens": 1_000_000,
        "cached_tokens": 500_000,
        "completion_tokens": 100_000,
        "total_tokens": 1_100_000,
    }
    # gpt-4o: 500k*2.50 + 500k*1.25 + 100k*10.00 = 1.25 + 0.625 + 1.0 = $2.875
    cost = estimate_cost_usd("gpt-4o", usage)
    assert cost == pytest.approx(2.875)
    assert estimate_cost_usd("ollama/llama3", usage) == 0.0
    assert estimate_cost_usd("unknown-custom-model", usage) is None

    rendered = cmd_cost("gpt-4o", usage, max_budget=5.0)
    assert "$2.8750 / $5.0000 limit" in rendered
    assert "Cache Hit" not in rendered
    assert "50.0%" in rendered


@pytest.mark.asyncio
async def test_max_cost_usd_budget_circuit_breaker() -> None:
    """run_agent_loop halts with ErrorEvent once estimated cost exceeds budget."""

    class _PriceyProvider(Provider):
        def __init__(self) -> None:
            self.model = Model(id="gpt-4o", provider_name="openai", max_tokens=1024)
            self.tools = None

        async def stream(
            self,
            messages: list[AgentMessage],
        ) -> AsyncIterator[StreamEvent]:
            yield TextStreamEvent(text="expensive")
            yield UsageStreamEvent(
                prompt_tokens=1_000_000,
                completion_tokens=100_000,
                total_tokens=1_100_000,
            )

        def format_messages(
            self,
            messages: list[AgentMessage],
        ) -> list[dict[str, object]]:
            return []

    events = [
        ev
        async for ev in run_agent_loop(
            _PriceyProvider(),
            [AgentMessage(role=MessageRole.USER, content="go")],
            max_cost_usd=0.05,
        )
    ]
    errors = [ev for ev in events if isinstance(ev, ErrorEvent)]
    assert errors
    assert "Cost budget exceeded" in str(errors[0].error)


def test_anthropic_cache_control_system_and_tools() -> None:
    """AnthropicTransport attaches ephemeral cache_control to system & tail tool."""
    transport = AnthropicTransport()
    kwargs = transport.build_kwargs(
        messages=[{"role": "user", "content": "hi"}],
        system="You are a careful coding assistant.",
        tools=[
            {"name": "t1", "input_schema": {"type": "object"}},
            {"name": "t2", "input_schema": {"type": "object"}},
        ],
    )
    sys_blocks = kwargs["system"]
    assert isinstance(sys_blocks, list)
    assert sys_blocks[0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in kwargs["tools"][0]
    assert kwargs["tools"][-1]["cache_control"] == {"type": "ephemeral"}

    no_cache = transport.build_kwargs(
        messages=[{"role": "user", "content": "hi"}],
        system="",
        cache_control=False,
    )
    assert "system" not in no_cache


@pytest.mark.asyncio
async def test_dual_model_routing_planner_and_executor(tmp_path: Path) -> None:
    """RuntimeConfig planner_model & executor_model bind executor ContextVar."""
    cfg = RuntimeConfig(
        workspace=tmp_path,
        planner_model="gpt-4o",
        executor_model="gpt-4o-mini",
        enable_mcp=False,
        enable_skills=False,
        enable_extensions=False,
        provider=_DummyProvider(),
    )
    seen_exec = ""
    async with await AgentRuntime.create(cfg) as runtime:
        assert runtime.model_name == "gpt-4o"
        async for _ in runtime.prompt("plan"):
            seen_exec = _EXECUTOR_MODEL_VAR.get()
        assert _EXECUTOR_MODEL_VAR.get() == ""
    assert seen_exec == "gpt-4o-mini"


@pytest.mark.asyncio
async def test_tool_schema_argument_self_healing() -> None:
    """ToolSpec.call coerces stringified ints, floats, bools, and JSON lists."""

    @tool(description="Add typed fields")
    def sample_tool(
        count: int,
        ratio: float,
        enabled: bool,
        tags: list[str],
    ) -> str:
        return f"{count}:{ratio}:{enabled}:{','.join(tags)}"

    res = await sample_tool.call(
        count="7",
        ratio="2.5",
        enabled="true",
        tags='["alpha", "beta"]',
    )
    assert not res.is_error
    assert res.content == "7:2.5:True:alpha,beta"
