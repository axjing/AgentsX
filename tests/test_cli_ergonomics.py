"""Tests for Phase 6 CLI ergonomics, subcommands, piped stdin, and REPL features."""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from agentsx.cli.main import _async_run, app
from agentsx.cli.repl import handle_command
from agentsx.protocol.events import AgentEvent, ModelResponseEvent
from agentsx.protocol.messages import AgentMessage, MessageRole
from agentsx.scheduler import ScheduleStore
from agentsx.session.store import SessionStore
from agentsx.tools import ToolRegistry

runner = CliRunner()


class TestCliSubcommands:
    """Tests for top-level management subcommands."""

    def test_doctor_command(self, tmp_path: Path) -> None:
        result = runner.invoke(app, ["doctor", "--workspace", str(tmp_path)])
        assert result.exit_code == 0
        assert "AgentsX Doctor" in result.output
        assert "Shell" in result.output

    def test_skills_list_and_inspect(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setattr(Path, "home", lambda: home)
        sdir = tmp_path / ".agentsx" / "skills" / "demo"
        sdir.mkdir(parents=True)
        (sdir / "SKILL.md").write_text(
            "---\nname: demo\ndescription: Demo skill\n---\nSkill steps.",
            encoding="utf-8",
        )

        list_res = runner.invoke(app, ["skills", "list", "--workspace", str(tmp_path)])
        assert list_res.exit_code == 0
        assert "demo" in list_res.output

        insp_res = runner.invoke(
            app,
            ["skills", "inspect", "demo", "--workspace", str(tmp_path)],
        )
        assert insp_res.exit_code == 0
        assert "Skill steps." in insp_res.output

    def test_mcp_and_plugins_list(self, tmp_path: Path) -> None:
        (tmp_path / ".agentsx").mkdir()
        (tmp_path / ".agentsx" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"local": {"command": "echo"}}}),
            encoding="utf-8",
        )
        res_mcp = runner.invoke(app, ["mcp", "list", "--workspace", str(tmp_path)])
        assert res_mcp.exit_code == 0
        assert "local" in res_mcp.output

        res_plug = runner.invoke(app, ["plugins", "list", "--workspace", str(tmp_path)])
        assert res_plug.exit_code == 0

    def test_schedule_cli_lifecycle(self, tmp_path: Path) -> None:
        store = ScheduleStore(
            path=tmp_path / "schedules.json",
            logs_dir=tmp_path / "logs",
        )
        with patch("agentsx.cli.main.ScheduleStore", return_value=store):
            add_res = runner.invoke(
                app,
                [
                    "schedule",
                    "add",
                    "--name",
                    "audit",
                    "--prompt",
                    "Check logs",
                    "--cron",
                    "0 9 * * *",
                ],
            )
            assert add_res.exit_code == 0
            assert "Created job" in add_res.output
            jid = store.list_jobs()[0].id

            dis_res = runner.invoke(app, ["schedule", "disable", jid])
            assert dis_res.exit_code == 0
            en_res = runner.invoke(app, ["schedule", "enable", jid])
            assert en_res.exit_code == 0
            rem_res = runner.invoke(app, ["schedule", "remove", jid])
            assert rem_res.exit_code == 0


class TestRunPipedAndFormatting:
    """Tests for agentsx run stdin piping, --json, and --quiet."""

    def test_run_accepts_piped_stdin(self) -> None:
        with patch("agentsx.cli.main._async_run") as mock_run:
            result = runner.invoke(
                app,
                ["run", "Summarize:", "--no-tools"],
                input="piped body text",
            )
            assert result.exit_code == 0
            called_prompt = mock_run.call_args[0][0]
            assert "Summarize:" in called_prompt
            assert "piped body text" in called_prompt

    @pytest.mark.asyncio
    async def test_async_run_json_and_quiet_modes(
        self,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        mock_provider = MagicMock()
        mock_provider.model.id = "mock-model"

        async def fake_prompt(
            *args: object,
            **kwargs: object,
        ) -> AsyncIterator[AgentEvent]:
            yield ModelResponseEvent(content="Clean answer", delta=False)

        with (
            patch("agentsx.cli.main.create_provider", return_value=mock_provider),
            patch(
                "agentsx.agent.harness.AgentHarness.prompt",
                side_effect=fake_prompt,
            ),
        ):
            await _async_run(
                prompt="Hi",
                model_name="mock-model",
                no_tools=True,
                max_steps=2,
                json_output=True,
            )
            out_json = capsys.readouterr().out.strip()
            parsed = json.loads(out_json.splitlines()[-1])
            assert parsed["type"] == "ModelResponseEvent"
            assert parsed["content"] == "Clean answer"

            await _async_run(
                prompt="Hi",
                model_name="mock-model",
                no_tools=True,
                max_steps=2,
                quiet=True,
            )
            out_quiet = capsys.readouterr().out.strip()
            assert out_quiet == "Clean answer"


class TestReplPersonalWorkflows:
    """Tests for REPL /search, /export, /schedule, /tools."""

    def test_repl_search_export_and_tools(self, tmp_path: Path) -> None:
        store = SessionStore(base_dir=tmp_path / "sessions")
        sess = store.create(model_name="gpt-4o", title="Test")
        store.append(
            sess.id,
            AgentMessage(role=MessageRole.USER, content="How to configure ruff?"),
        )
        store.append(
            sess.id,
            AgentMessage(role=MessageRole.ASSISTANT, content="Edit pyproject.toml."),
        )
        msgs = store.get_messages(sess.id)

        handle_command("/search ruff", msgs, store=store, session_id=sess.id)
        md_out = tmp_path / "out.md"
        handle_command(
            f"/export {md_out}",
            msgs,
            store=store,
            session_id=sess.id,
        )
        assert md_out.is_file()
        assert "pyproject.toml" in md_out.read_text(encoding="utf-8")

        json_out = tmp_path / "out.json"
        handle_command(
            f"/export {json_out}",
            msgs,
            store=store,
            session_id=sess.id,
        )
        assert json_out.is_file()
        loaded = json.loads(json_out.read_text(encoding="utf-8"))
        assert len(loaded) == 2

        handle_command("/tools", msgs, tools=ToolRegistry())
        handle_command("/schedule", msgs)
