"""Tests for Wave 3A: memory governance, diff learning, distillation, FTS5 recall."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from agentsx.agent.crystallizer import append_memory_rule, prune_memory_file
from agentsx.agent.distiller import (
    CorrectionLearner,
    SkillCandidate,
    SkillDistiller,
    recall_relevant_experiences,
)
from agentsx.agent.harness import AgentHarness
from agentsx.cli.commands import cmd_distill_preview, cmd_memory, cmd_undo
from agentsx.protocol.events import (
    StreamEvent,
    TextStreamEvent,
    ToolCallStreamEvent,
)
from agentsx.protocol.messages import AgentMessage, MessageRole, ToolCall
from agentsx.provider import Model, Provider
from agentsx.runtime import AgentRuntime, RuntimeConfig
from agentsx.session.snapshot import SessionSnapshot
from agentsx.session.sqlite_store import SQLiteSessionStore
from agentsx.tools import ToolRegistry, tool


class _SeqProvider(Provider):
    def __init__(self) -> None:
        self.model = Model(id="gpt-4o-mini", provider_name="openai", max_tokens=1024)
        self.tools = None
        self._turn = 0
        self.seen_prompts: list[str] = []

    async def stream(self, messages: list[AgentMessage]) -> AsyncIterator[StreamEvent]:
        self.seen_prompts.append("\n".join(m.content for m in messages))
        self._turn += 1
        if self._turn == 1:
            yield ToolCallStreamEvent(
                tool_call=ToolCall(
                    id="c1", name="echo_tool", arguments={"msg": "step1"}
                )
            )
        elif self._turn == 2:
            yield ToolCallStreamEvent(
                tool_call=ToolCall(
                    id="c2", name="echo_tool", arguments={"msg": "step2"}
                )
            )
        else:
            yield TextStreamEvent(text="done cleanly")

    def format_messages(self, messages: list[AgentMessage]) -> list[dict[str, object]]:
        return []


def test_memory_dedup_provenance_and_prune(tmp_path: Path) -> None:
    """Memory governance deduplicates rules with provenance and prunes excess lines."""
    written1, mem_path = append_memory_rule(
        "Always run pytest before commit",
        workspace_root=tmp_path,
        source="rsi",
    )
    written2, _ = append_memory_rule(
        "Always   run pytest before commit",
        workspace_root=tmp_path,
        source="tool_remember",
    )
    assert written1 is True
    assert written2 is False
    content = mem_path.read_text(encoding="utf-8")
    assert "[source=rsi," in content

    # Populate duplicate and old rules cleanly, then prune
    mem_path.write_text(
        "# Memory\n"
        "- Rule alpha [source=rsi, date=2026-01-01]\n"
        "- Rule alpha [source=manual, date=2026-01-02]\n"
        "- Rule beta\n"
        "- Rule gamma\n",
        encoding="utf-8",
    )
    removed = prune_memory_file(mem_path, max_entries=2)
    assert removed == 2
    pruned = mem_path.read_text(encoding="utf-8")
    assert "Rule alpha" not in pruned
    assert "Rule beta" in pruned
    assert "Rule gamma" in pruned
    assert "Pruned" in cmd_memory("prune", workspace_root=tmp_path)


def test_correction_diff_learner_and_undo(tmp_path: Path) -> None:
    """/undo captures diff vs reverted agent write and saves strictly locally."""
    target = tmp_path / "app.py"
    target.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    snap = SessionSnapshot(session_id="s1", base_dir=tmp_path)
    snap.capture([target])
    target.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

    msg = cmd_undo(snap)
    assert "Undid changes" in msg
    assert "recorded local correction lesson" in msg
    assert target.read_text(encoding="utf-8") == "def add(a, b):\n    return a + b\n"

    corrections_log = tmp_path / ".agentsx" / "corrections.jsonl"
    memory_file = tmp_path / ".agentsx" / "memory.md"
    assert corrections_log.is_file()
    assert memory_file.is_file()
    log_text = corrections_log.read_text(encoding="utf-8")
    assert "return a - b" in log_text
    assert "return a + b" in log_text
    assert "[source=correction_diff," in memory_file.read_text(encoding="utf-8")

    # Direct file edit diff learning also persists strictly inside workspace
    manual = CorrectionLearner(workspace_root=tmp_path).learn_from_file_diff(
        target,
        "def add(a, b): return a + b",
        "def add(a: int, b: int) -> int:\n    return a + b",
        reason="type annotations required",
    )
    assert manual is not None
    assert "app.py" in manual


@pytest.mark.asyncio
async def test_trajectory_and_distiller_confirmation_gate(tmp_path: Path) -> None:
    """Distiller never writes without confirmed=True and rejects escaping paths."""

    @tool(description="Echo text")
    def echo_tool(msg: str) -> str:
        return f"echo:{msg}"

    reg = ToolRegistry()
    reg.register(echo_tool)
    harness = AgentHarness(
        provider=_SeqProvider(),
        tools=reg,
        workspace_root=tmp_path,
    )
    async for _ in harness.prompt("Fix tests cleanly"):
        pass

    assert len(harness.trajectory.get_tool_calls()) >= 2

    cand, preview = cmd_distill_preview(
        harness.trajectory,
        harness.messages,
        name="fix-tests-cleanly",
        workspace_root=tmp_path,
    )
    assert cand is not None
    assert "fix-tests-cleanly" in preview
    assert not cand.target_path.exists()

    with pytest.raises(PermissionError, match="Explicit user confirmation"):
        SkillDistiller.save_candidate(cand, confirmed=False, workspace_root=tmp_path)
    assert not cand.target_path.exists()

    escaping = SkillCandidate(
        name="bad",
        description="bad",
        content="bad",
        target_path=tmp_path.parent / "escape.md",
    )
    with pytest.raises(PermissionError, match="escapes allowed local"):
        SkillDistiller.save_candidate(escaping, confirmed=True, workspace_root=tmp_path)

    saved = SkillDistiller.save_candidate(cand, confirmed=True, workspace_root=tmp_path)
    assert saved.is_file()
    assert saved.name == "SKILL.md"
    assert "echo_tool" in saved.read_text(encoding="utf-8")

    # Command kind also respects confirmation gate and builds .md command
    cmd_cand = SkillDistiller().distill(
        harness.trajectory,
        harness.messages,
        name="run-fix",
        kind="command",
        workspace_root=tmp_path,
    )
    assert cmd_cand is not None
    saved_cmd = SkillDistiller.save_candidate(
        cmd_cand, confirmed=True, workspace_root=tmp_path
    )
    assert saved_cmd == (tmp_path / ".agentsx" / "commands" / "run-fix.md").resolve()


@pytest.mark.asyncio
async def test_fts5_experience_recall_across_sqlite_sessions(tmp_path: Path) -> None:
    """SQLite FTS5 cross-session recall surfaces past solved context selectively."""
    db_path = tmp_path / "sessions.db"
    store = SQLiteSessionStore(db_path=db_path)
    try:
        past = store.create(model_name="gpt-4o-mini", title="Solved Redis timeout")
        store.append(
            past.id,
            AgentMessage(
                role=MessageRole.USER,
                content="Fix redis pool timeout in worker service",
            ),
        )
        store.append(
            past.id,
            AgentMessage(
                role=MessageRole.ASSISTANT,
                content="Solved redis timeout by setting socket_connect_timeout=5",
            ),
        )
        current = store.create(model_name="gpt-4o-mini", title="New session")

        hint = recall_relevant_experiences(
            "Investigate redis timeout issue in worker",
            store,
            current_session_id=current.id,
        )
        assert "Relevant Past Local Experiences" in hint
        assert "socket_connect_timeout" in hint or "redis" in hint.lower()

        provider = _SeqProvider()
        cfg = RuntimeConfig(
            workspace=tmp_path,
            session_store=store,
            session_id=current.id,
            persist_session=True,
            enable_mcp=False,
            enable_skills=False,
            enable_extensions=False,
            provider=provider,
        )
        async with await AgentRuntime.create(cfg) as runtime:
            # Make echo_tool available for _SeqProvider steps
            @tool(description="Echo")
            def echo_tool(msg: str) -> str:
                return msg

            assert runtime.tools is not None
            runtime.tools.register(echo_tool)
            await runtime.ask("Investigate redis timeout issue")

        assert any(
            "Relevant Past Local Experiences" in prompt_seen
            for prompt_seen in provider.seen_prompts
        )
    finally:
        store.close()
