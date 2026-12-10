"""Tests for Phase 3 unified AgentSkill progressive disclosure and Plugin API."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from agentsx.cli.repl import resolve_custom_command, try_plugin_command
from agentsx.discovery.loader import discover_skills as discover_md_skills
from agentsx.discovery.loader import parse_frontmatter, scan_commands
from agentsx.extensions.api import ExtensionAPI
from agentsx.protocol.events import StreamEvent, TextStreamEvent
from agentsx.protocol.messages import AgentMessage, MessageRole
from agentsx.provider import Model, Provider
from agentsx.runtime import AgentRuntime, RuntimeConfig
from agentsx.tools import ToolRegistry, tool
from agentsx.tools.builtin import tool_read_skill_resource, tool_use_skill
from agentsx.tools.builtin.orchestration.skills import (
    set_active_registry,
    set_active_skill_workspace,
    tool_create_skill,
)


class _DummyProvider(Provider):
    """Minimal provider returning a fixed response."""

    def __init__(self) -> None:
        self.model = Model(id="dummy", provider_name="fake")
        self.tools: ToolRegistry | None = None

    async def stream(
        self,
        messages: list[AgentMessage],
    ) -> AsyncIterator[StreamEvent]:
        yield TextStreamEvent(text="ok")

    def format_messages(self, messages: list[AgentMessage]) -> list[dict[str, Any]]:
        return []


def test_parse_frontmatter_nested_arguments_and_allowed_tools() -> None:
    """Frontmatter parser handles nested dict items and allowed-tools alias."""
    raw = """---
name: review
description: Review PR
allowed-tools:
  - tool_file_read
arguments:
  - name: pr
    type: string
    required: true
---
Review $ARGUMENTS
"""
    front, body = parse_frontmatter(raw)
    assert front["allowed_tools"] == ["tool_file_read"]
    assert isinstance(front["arguments"], list)
    assert front["arguments"][0]["name"] == "pr"
    assert front["arguments"][0]["required"] is True
    assert body == "Review $ARGUMENTS"


def test_compat_skill_directories_precedence(tmp_path: Path) -> None:
    """Discovers skills across .agents, .claude, and .agentsx with override order."""
    fake_home = tmp_path / "home"
    proj = tmp_path / "proj"

    for base_dir, skill_name, desc in [
        (fake_home / ".agents" / "skills", "shared-skill", "home agents"),
        (fake_home / ".claude" / "skills", "claude-only", "home claude"),
        (proj / ".claude" / "skills", "shared-skill", "proj claude"),
        (proj / ".agentsx" / "skills", "agentsx-only", "proj agentsx"),
    ]:
        sdir = base_dir / skill_name
        sdir.mkdir(parents=True)
        (sdir / "SKILL.md").write_text(
            f"---\nname: {skill_name}\ndescription: {desc}\n---\n"
            f"Body for {skill_name}\n",
            encoding="utf-8",
        )

    with (
        patch("agentsx.discovery.loader.get_settings") as mock_settings,
        patch("agentsx.discovery.loader.Path.home", return_value=fake_home),
    ):
        mock_settings.return_value.discovery_dir = ""
        skills = discover_md_skills(project_dir=proj)

    by_name = {s.name: s for s in skills}
    assert set(by_name) == {"shared-skill", "claude-only", "agentsx-only"}
    assert by_name["shared-skill"].description == "proj claude"


@pytest.mark.asyncio
async def test_progressive_skill_loading_and_resource_confinement(
    tmp_path: Path,
) -> None:
    """Runtime injects Level-1 catalog; tools load Level-2 and confined Level-3."""
    skill_dir = tmp_path / ".claude" / "skills" / "refactor-helper"
    refs_dir = skill_dir / "references"
    refs_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: refactor-helper\ndescription: Refactor safely\n---\n"
        "Step 1: Read tests.\nStep 2: Refactor cleanly.",
        encoding="utf-8",
    )
    (refs_dir / "checklist.md").write_text("Verify mypy --strict", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("do not leak", encoding="utf-8")

    cfg = RuntimeConfig(
        provider=_DummyProvider(),
        workspace=tmp_path,
        enable_extensions=False,
    )
    async with await AgentRuntime.create(cfg) as rt:
        sys_msg = [m for m in rt.harness.messages if m.role == MessageRole.SYSTEM][0]
        assert "refactor-helper" in sys_msg.content

        l2 = await tool_use_skill.call(name="refactor-helper")
        assert "Step 1: Read tests." in l2.content
        assert "references/checklist.md" in l2.content

        l3 = await tool_read_skill_resource.call(
            skill_name="refactor-helper",
            resource_path="references/checklist.md",
        )
        assert "Verify mypy --strict" in l3.content

        escaped = await tool_read_skill_resource.call(
            skill_name="refactor-helper",
            resource_path="../../../secret.txt",
        )
        assert "escapes skill directory" in escaped.content


def test_tool_create_skill_respects_bound_workspace(tmp_path: Path) -> None:
    """tool_create_skill writes project skills under bound workspace."""
    reg = ToolRegistry()
    set_active_registry(reg)
    set_active_skill_workspace(tmp_path)
    try:
        res = tool_create_skill.fn(
            name="double_num",
            code="def double_num(x: int) -> int:\n    return x * 2\n",
            scope="project",
        )
        assert "skill_double_num" in res
        assert (tmp_path / ".agentsx" / "skills" / "double_num.py").is_file()
        assert "skill_double_num" in reg
    finally:
        set_active_registry(None)
        set_active_skill_workspace(None)


@pytest.mark.asyncio
async def test_extension_registers_tools_commands_and_prompt(tmp_path: Path) -> None:
    """ExtensionAPI plugins can register tools, slash commands, and prompt hooks."""
    ext = ExtensionAPI()

    @tool(description="Plugin ping tool")
    def plugin_ping() -> str:
        return "pong"

    async def cmd_hello(args: str) -> str:
        return f"hello {args}"

    ext.register_tool(plugin_ping)
    ext.register_command("hello", cmd_hello, description="Say hello")
    ext.on_system_prompt(lambda: "Plugin context active.")

    cfg = RuntimeConfig(
        provider=_DummyProvider(),
        workspace=tmp_path,
        extensions=ext,
        enable_skills=False,
    )
    async with await AgentRuntime.create(cfg) as rt:
        assert rt.tools is not None
        assert "plugin_ping" in rt.tools
        sys_msg = [m for m in rt.harness.messages if m.role == MessageRole.SYSTEM][0]
        assert "Plugin context active." in sys_msg.content
        assert await try_plugin_command("/hello world", rt.extensions) is True
        assert await try_plugin_command("/nope", rt.extensions) is False


def test_resolve_custom_markdown_command(tmp_path: Path) -> None:
    """Markdown slash commands expand $ARGUMENTS cleanly."""
    cmd_dir = tmp_path / ".agentsx" / "commands"
    cmd_dir.mkdir(parents=True)
    (cmd_dir / "review.md").write_text(
        "---\nname: review\ndescription: Review target\n---\n"
        "Inspect $ARGUMENTS carefully.",
        encoding="utf-8",
    )
    cmds = scan_commands(cmd_dir)
    expanded = resolve_custom_command("/review src/app.py", cmds)
    assert expanded == "Inspect src/app.py carefully."
