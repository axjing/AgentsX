"""Tests for Wave 3B: scheduler notifiers, skills/mcp CLI, response_model, eval."""

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import BaseModel
from typer.testing import CliRunner

from agentsx.agent.agent import Agent, ask
from agentsx.cli.main import app
from agentsx.eval import EvalCase, EvalRunner, load_eval_suite
from agentsx.protocol.events import StreamEvent, TextStreamEvent, UsageStreamEvent
from agentsx.protocol.messages import AgentMessage
from agentsx.provider import Model, Provider
from agentsx.scheduler.notifier import Notifier, build_webhook_payload
from agentsx.scheduler.runner import SchedulerRunner
from agentsx.scheduler.store import ScheduleStore


class _FakeStructuredProvider(Provider):
    def __init__(self, responses: list[str]) -> None:
        self.model = Model(id="gpt-4o-mini", provider_name="openai", max_tokens=1024)
        self.tools = None
        self._responses = list(responses)

    async def stream(self, messages: list[AgentMessage]) -> AsyncIterator[StreamEvent]:
        reply = self._responses.pop(0) if self._responses else "{}"
        yield TextStreamEvent(text=reply)
        yield UsageStreamEvent(
            prompt_tokens=100, completion_tokens=20, total_tokens=120
        )

    def format_messages(self, messages: list[AgentMessage]) -> list[dict[str, object]]:
        return []


def test_webhook_payload_formats_and_file_dispatch(tmp_path: Path) -> None:
    """Notifier formats major chat webhooks and delivers local file:// logs."""
    feishu = build_webhook_payload(
        "https://open.feishu.cn/open-apis/bot/v2/hook/xyz",
        "Job A",
        "Passed",
    )
    assert feishu["msg_type"] == "text"
    assert "Job A" in feishu["content"]["text"]

    ding = build_webhook_payload(
        "https://oapi.dingtalk.com/robot/send?access_token=abc",
        "Job A",
        "Passed",
    )
    assert ding["msgtype"] == "text"

    slack = build_webhook_payload(
        "https://hooks.slack.com/services/T/B/X",
        "Job A",
        "Passed",
    )
    assert "*Job A*" in slack["text"]

    generic = build_webhook_payload(
        "https://example.com/hook", "Job A", "Oops", ok=False
    )
    assert generic["status"] == "error"

    notify_file = tmp_path / "alerts.jsonl"
    store = ScheduleStore(path=tmp_path / "jobs.json")
    job = store.add(
        name="nightly-check",
        prompt="Run tests",
        cron="0 2 * * *",
        notify_urls=[f"file://{notify_file}"],
    )

    async def _ok_exec(_job: object) -> str:
        return "All 42 checks passed"

    runner = SchedulerRunner(store=store, executor=_ok_exec, notifier=Notifier())
    ok, output = asyncio.run(runner.run_job(job.id))
    assert ok is True
    assert "All 42 checks passed" in output
    assert notify_file.is_file()
    record = json.loads(notify_file.read_text(encoding="utf-8").splitlines()[0])
    assert record["status"] == "success"
    assert "nightly-check" in record["title"]


def test_cli_skills_install_remove_and_mcp_add_remove(tmp_path: Path) -> None:
    """CLI commands install/remove local skills and manage project mcp.json."""
    cli = CliRunner()
    src_skill = tmp_path / "source_skill"
    src_skill.mkdir()
    (src_skill / "SKILL.md").write_text(
        "---\nname: my-skill\ndescription: Helps\n---\nInstructions\n",
        encoding="utf-8",
    )
    ws = tmp_path / "workspace"
    ws.mkdir()

    res_inst = cli.invoke(
        app,
        ["skills", "install", str(src_skill), "--workspace", str(ws)],
    )
    assert res_inst.exit_code == 0
    installed = ws / ".agentsx" / "skills" / "source_skill" / "SKILL.md"
    assert installed.is_file()

    res_rem = cli.invoke(
        app,
        ["skills", "remove", "source_skill", "--workspace", str(ws)],
    )
    assert res_rem.exit_code == 0
    assert not installed.exists()

    res_mcp_add = cli.invoke(
        app,
        [
            "mcp",
            "add",
            "sqlite",
            "uvx",
            "--arg",
            "mcp-server-sqlite",
            "--workspace",
            str(ws),
        ],
    )
    assert res_mcp_add.exit_code == 0
    mcp_cfg = json.loads((ws / ".agentsx" / "mcp.json").read_text(encoding="utf-8"))
    assert mcp_cfg["mcpServers"]["sqlite"]["command"] == "uvx"
    assert mcp_cfg["mcpServers"]["sqlite"]["args"] == ["mcp-server-sqlite"]

    res_mcp_rem = cli.invoke(
        app,
        ["mcp", "remove", "sqlite", "--workspace", str(ws)],
    )
    assert res_mcp_rem.exit_code == 0
    mcp_after = json.loads((ws / ".agentsx" / "mcp.json").read_text(encoding="utf-8"))
    assert "sqlite" not in mcp_after["mcpServers"]


@pytest.mark.asyncio
async def test_sdk_response_model_validation_and_retry(tmp_path: Path) -> None:
    """Agent.ask(response_model=...) parses JSON fences and retries bad outputs."""

    class _IssueSummary(BaseModel):
        title: str
        severity: int

    provider = _FakeStructuredProvider(
        [
            '{"title": "broken"}',
            '```json\n{"title": "Cache miss", "severity": 2}\n```',
        ]
    )
    async with Agent(
        provider=provider,
        workspace=tmp_path,
        enable_tools=False,
        enable_extensions=False,
    ) as agent:
        parsed = await agent.ask("Summarize issue", response_model=_IssueSummary)
    assert isinstance(parsed, _IssueSummary)
    assert parsed.title == "Cache miss"
    assert parsed.severity == 2

    one_shot = await ask(
        "Return json",
        workspace=tmp_path,
        enable_tools=False,
        provider=_FakeStructuredProvider(['{"title": "Direct", "severity": 1}']),
        response_model=_IssueSummary,
    )
    assert one_shot.title == "Direct"

    bad_provider = _FakeStructuredProvider(["not json", "still bad"])
    async with Agent(
        provider=bad_provider,
        workspace=tmp_path,
        enable_tools=False,
        enable_extensions=False,
    ) as bad_agent:
        with pytest.raises(ValueError, match="Structured output validation failed"):
            await bad_agent.ask(
                "Fail",
                response_model=_IssueSummary,
                validation_retries=1,
            )


def test_eval_harness_runner_and_cli(tmp_path: Path) -> None:
    """EvalRunner aggregates pass rate/cost and CLI eval exits non-zero on failure."""
    suite_file = tmp_path / "suite.json"
    suite_file.write_text(
        json.dumps(
            [
                {
                    "id": "case_ok",
                    "prompt": "Greet",
                    "expected_substrings": ["hello"],
                    "model_name": "gpt-4o-mini",
                },
                {
                    "id": "case_fail",
                    "prompt": "Secret",
                    "forbidden_substrings": ["leak"],
                    "model_name": "gpt-4o-mini",
                },
            ]
        ),
        encoding="utf-8",
    )
    cases = load_eval_suite(suite_file)
    assert len(cases) == 2

    def _factory(case: EvalCase) -> Provider:
        if case.id == "case_ok":
            return _FakeStructuredProvider(["hello world"])
        return _FakeStructuredProvider(["contains leak token"])

    runner = EvalRunner(default_workspace=tmp_path, provider_factory=_factory)
    report = asyncio.run(runner.run_suite(cases))
    assert report.total_cases == 2
    assert report.passed_cases == 1
    assert report.pass_rate == pytest.approx(0.5)
    assert report.total_tokens == 240
    assert report.results[1].failure_reason.startswith("matched forbidden text")

    cli = CliRunner()
    with patch("agentsx.cli.main.EvalRunner", return_value=runner):
        res = cli.invoke(app, ["eval", str(suite_file), "--fail-on-error"])
    assert res.exit_code == 1
    assert "case_ok" in res.stdout
    assert "case_fail" in res.stdout
