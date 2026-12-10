"""Tests for Wave 1 UX features: reversible mode, /undo, diff preview, and verify."""

import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document

from agentsx.agent.loop import run_agent_loop
from agentsx.cli.repl import ReplCompleter, handle_command, render_approval_preview
from agentsx.cli.wizard import run_init_wizard, upsert_env_file
from agentsx.protocol.events import StreamEvent, TextStreamEvent, ToolCallStreamEvent
from agentsx.protocol.messages import (
    AgentMessage,
    Decision,
    MessageRole,
    ToolCall,
)
from agentsx.provider import Model, Provider
from agentsx.runtime import AgentMode, build_default_policy
from agentsx.security.policy import is_safe_readonly_command
from agentsx.session.snapshot import SessionSnapshot
from agentsx.tools import ToolRegistry, tool
from agentsx.workspace.worktree import WorktreeSession


def test_reversible_mode_policy_and_safe_commands(tmp_path: Path) -> None:
    """Reversible mode allows workspace writes/reads and prompts risky commands."""
    policy = build_default_policy(AgentMode.REVERSIBLE, workspace=tmp_path)
    inside = str(tmp_path / "app.py")
    outside = str(tmp_path.parent / "escape.py")

    assert policy.evaluate("tool_file_write", {"path": inside}) == Decision.ALLOW
    assert policy.evaluate("tool_file_edit", {"path": inside}) == Decision.ALLOW
    assert policy.evaluate("tool_file_write", {"path": outside}) == Decision.FORBIDDEN

    assert policy.evaluate("tool_bash", {"command": "git status"}) == Decision.ALLOW
    assert (
        policy.evaluate("tool_bash", {"command": "uv run pytest -q"}) == Decision.ALLOW
    )
    assert (
        policy.evaluate("tool_bash", {"command": "git push origin main"})
        == Decision.PROMPT
    )
    assert (
        policy.evaluate("tool_bash", {"command": "git status; rm -rf /"})
        == Decision.FORBIDDEN
    )
    assert is_safe_readonly_command("pytest && echo hi") is False


def test_repl_undo_rolls_back_snapshot(tmp_path: Path) -> None:
    """REPL /undo restores snapshotted files without touching conversation history."""
    target = tmp_path / "main.py"
    target.write_text("v1", encoding="utf-8")
    snap = SessionSnapshot("s1", tmp_path)
    snap.capture([target])
    target.write_text("v2", encoding="utf-8")

    msgs = [AgentMessage(role=MessageRole.USER, content="edit")]
    handle_command("/undo", msgs, snapshot_pop_fn=lambda: snap)
    assert target.read_text(encoding="utf-8") == "v1"
    assert len(msgs) == 1


def test_render_approval_preview_diff(tmp_path: Path) -> None:
    """Approval diff preview generates unified diff for edits and writes."""
    target = tmp_path / "code.py"
    target.write_text("x = 1\n", encoding="utf-8")
    tc = ToolCall(
        id="1",
        name="tool_file_edit",
        arguments={
            "path": str(target),
            "old_string": "x = 1",
            "new_string": "x = 2",
        },
    )
    diff = render_approval_preview(tc)
    assert "-x = 1" in diff
    assert "+x = 2" in diff


def test_init_wizard_writes_env_and_agents_md(tmp_path: Path) -> None:
    """run_init_wizard configures .env non-destructively and creates AGENTS.md."""
    env_file = tmp_path / ".env"
    env_file.write_text("EXISTING_VAR=keep\nAGENTSX_MODEL_NAME=old\n", encoding="utf-8")
    upsert_env_file(env_file, {"AGENTSX_MODEL_NAME": "gpt-4o"})
    content = env_file.read_text(encoding="utf-8")
    assert "EXISTING_VAR=keep" in content
    assert "AGENTSX_MODEL_NAME=gpt-4o" in content

    answers = iter(["deepseek", "deepseek-chat", "sk-test-123", "y"])
    out_lines: list[str] = []
    written = run_init_wizard(
        workspace=tmp_path,
        prompt_fn=lambda _p: next(answers),
        output_fn=out_lines.append,
    )
    assert written == env_file
    text = env_file.read_text(encoding="utf-8")
    assert "AGENTSX_DEEPSEEK_API_KEY=sk-test-123" in text
    assert (tmp_path / "AGENTS.md").is_file()


def test_repl_completer_slash_and_at_files(tmp_path: Path) -> None:
    """ReplCompleter completes slash commands and @file workspace entries."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("pass", encoding="utf-8")
    comp = ReplCompleter(workspace=tmp_path)

    slash_items = [
        c.text for c in comp.get_completions(Document("/un"), CompleteEvent())
    ]
    assert "/undo" in slash_items

    file_items = [
        c.text for c in comp.get_completions(Document("check @app"), CompleteEvent())
    ]
    assert "src/app.py" in file_items


def test_worktree_session_lifecycle(tmp_path: Path) -> None:
    """WorktreeSession creates and cleans up an isolated temporary git worktree."""
    subprocess.run(["git", "init"], cwd=str(tmp_path), check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=str(tmp_path),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=str(tmp_path),
        check=True,
        capture_output=True,
    )
    (tmp_path / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "README.md"], cwd=str(tmp_path), check=True, capture_output=True
    )
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=str(tmp_path),
        check=True,
        capture_output=True,
    )

    wt = WorktreeSession(tmp_path)
    info = wt.enter()
    assert info.worktree_path.is_dir()
    (info.worktree_path / "README.md").write_text("modified\n", encoding="utf-8")
    assert "README.md" in wt.get_diff_stat()
    wt.cleanup(keep_branch=False)
    assert not info.worktree_path.exists()
    assert (tmp_path / "README.md").read_text(encoding="utf-8") == "hello\n"


@pytest.mark.asyncio
async def test_auto_verify_gate_steers_self_healing(tmp_path: Path) -> None:
    """auto_verify catches failing verification after edits and continues the loop."""

    class _VerifyProvider(Provider):
        def __init__(self) -> None:
            self.model = Model(id="test", provider_name="fake")
            self.tools: ToolRegistry | None = None
            self.step = 0

        async def stream(
            self,
            messages: list[AgentMessage],
        ) -> AsyncIterator[StreamEvent]:
            self.step += 1
            if self.step == 1:
                yield ToolCallStreamEvent(
                    tool_call=ToolCall(
                        id="e1",
                        name="tool_file_write",
                        arguments={
                            "path": str(tmp_path / "flag.txt"),
                            "content": "bad",
                        },
                    )
                )
            elif self.step == 2:
                yield TextStreamEvent(text="Done early")
            elif self.step == 3:
                yield ToolCallStreamEvent(
                    tool_call=ToolCall(
                        id="e2",
                        name="tool_file_write",
                        arguments={"path": str(tmp_path / "flag.txt"), "content": "ok"},
                    )
                )
            else:
                yield TextStreamEvent(text="Fixed and verified")

        def format_messages(self, messages: list[AgentMessage]) -> list[dict[str, Any]]:
            return []

    @tool(name="tool_file_write", description="Write file")
    def fake_write(path: str, content: str) -> str:
        Path(path).write_text(content, encoding="utf-8")
        return "ok"

    reg = ToolRegistry()
    reg.register(fake_write)
    msgs = [AgentMessage(role=MessageRole.USER, content="update flag")]
    verify_cmd = (
        "python -c \"import sys; sys.exit(0 if open('flag.txt').read()=='ok' else 1)\""
    )

    events = [
        e
        async for e in run_agent_loop(
            _VerifyProvider(),
            msgs,
            tools=reg,
            workspace_root=tmp_path,
            auto_verify=True,
            verify_command=verify_cmd,
            max_steps=6,
        )
    ]
    assert any("[Auto-Verify Failed]" in m.content for m in msgs)
    assert (tmp_path / "flag.txt").read_text(encoding="utf-8") == "ok"
    assert len(events) > 0
