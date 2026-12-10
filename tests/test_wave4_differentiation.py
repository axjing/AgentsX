"""Tests for Wave 4: multi-model eval matrix, LLM distillation gate, OS sandbox."""

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from agentsx.agent.distiller import SkillDistiller
from agentsx.agent.verifier import extract_diagnostic_summary
from agentsx.cli.commands import cmd_distill_llm_preview, cmd_distill_preview
from agentsx.cli.main import app
from agentsx.context.trajectory import Trajectory
from agentsx.eval import EvalCase, EvalRunner
from agentsx.protocol.errors import PolicyError
from agentsx.protocol.events import StreamEvent, TextStreamEvent, UsageStreamEvent
from agentsx.protocol.messages import AgentMessage, MessageRole
from agentsx.provider import Model, Provider
from agentsx.security.sandbox import (
    detect_sandbox_backend,
    wrap_subprocess_command,
)
from agentsx.tools.builtin.exec.shell import (
    bind_sandbox_mode,
    reset_sandbox_mode,
    tool_bash,
)


class _MatrixProvider(Provider):
    def __init__(self, model_id: str, reply: str) -> None:
        self.model = Model(id=model_id, provider_name="openai", max_tokens=1024)
        self.tools = None
        self._reply = reply

    async def stream(self, messages: list[AgentMessage]) -> AsyncIterator[StreamEvent]:
        yield TextStreamEvent(text=self._reply)
        yield UsageStreamEvent(
            prompt_tokens=1_000,
            completion_tokens=200,
            total_tokens=1_200,
        )

    def format_messages(self, messages: list[AgentMessage]) -> list[dict[str, object]]:
        return []


def test_eval_matrix_and_candidate_regression_gate(tmp_path: Path) -> None:
    """EvalRunner compares multiple models and gates candidate skill regressions."""
    cases = [
        EvalCase(
            id="c1",
            prompt="Check auth",
            expected_substrings=["PASSED"],
        )
    ]

    def _factory(case: EvalCase) -> Provider:
        if case.model_name == "gpt-4o":
            return _MatrixProvider("gpt-4o", "PASSED expensive")
        return _MatrixProvider("gpt-4o-mini", "PASSED cheap")

    runner = EvalRunner(default_workspace=tmp_path, provider_factory=_factory)
    matrix = asyncio.run(runner.run_matrix(cases, ["gpt-4o", "gpt-4o-mini"]))
    assert len(matrix.rows) == 2
    assert matrix.best_model == "gpt-4o-mini"

    # Candidate that preserves pass rate passes regression gate
    ok_reg = asyncio.run(
        runner.compare_with_candidate(cases, "Follow coding guidelines.")
    )
    assert ok_reg.approved is True

    # Candidate causing failure fails regression gate
    def _regressing_factory(case: EvalCase) -> Provider:
        return _MatrixProvider("gpt-4o-mini", "FAILED")

    bad_runner = EvalRunner(
        default_workspace=tmp_path,
        provider_factory=_regressing_factory,
    )
    bad_reg = asyncio.run(
        bad_runner.compare_with_candidate(
            cases,
            "Bad instruction",
            baseline_report=matrix.rows[1].report,
        )
    )
    assert bad_reg.approved is False
    assert "regressed" in bad_reg.reason

    # CLI eval --models displays comparative table
    suite_file = tmp_path / "matrix.json"
    suite_file.write_text(
        json.dumps(
            [{"id": "c1", "prompt": "Check", "expected_substrings": ["PASSED"]}]
        ),
        encoding="utf-8",
    )
    cli = CliRunner()
    with patch("agentsx.cli.main.EvalRunner", return_value=runner):
        res = cli.invoke(
            app, ["eval", str(suite_file), "--models", "gpt-4o,gpt-4o-mini"]
        )
    assert res.exit_code == 0
    assert "gpt-4o-mini" in res.stdout
    assert "Recommended best model" in res.stdout


@pytest.mark.asyncio
async def test_opt_in_llm_distillation_and_fallback(tmp_path: Path) -> None:
    """Default distill is deterministic; --llm synthesizes via provider safely."""
    traj = Trajectory(session_id="s1")
    traj.add_tool_call(1, "tool_repo_outline", {"path": "."})
    traj.add_tool_result(1, "app.py", success=True, tool_name="tool_repo_outline")
    traj.add_tool_call(2, "tool_bash", {"command": "pytest -q"})
    traj.add_tool_result(2, "3 passed", success=True, tool_name="tool_bash")
    msgs = [AgentMessage(role=MessageRole.USER, content="Verify project tests")]

    # Deterministic default
    det_cand, det_preview = cmd_distill_preview(
        traj,
        msgs,
        name="verify-suite",
        workspace_root=tmp_path,
    )
    assert det_cand is not None
    assert "Tool Execution Pattern" in det_preview
    assert not det_cand.target_path.exists()

    # Opt-in LLM synthesis
    fake_llm = _MatrixProvider(
        "gpt-4o-mini",
        "```markdown\n# Verify Suite\n1. Inspect outline.\n2. Run pytest.\n```",
    )
    llm_cand, llm_preview = await cmd_distill_llm_preview(
        traj,
        msgs,
        provider=fake_llm,
        name="verify-suite",
        workspace_root=tmp_path,
    )
    assert llm_cand is not None
    assert "# Verify Suite" in llm_cand.content
    assert llm_cand.content.startswith("---\nname: verify-suite")
    assert "(LLM)" in llm_preview
    assert not llm_cand.target_path.exists()

    # Provider error falls back cleanly to deterministic candidate
    class _BrokenProvider(_MatrixProvider):
        async def stream(
            self,
            messages: list[AgentMessage],
        ) -> AsyncIterator[StreamEvent]:
            raise RuntimeError("offline")
            yield TextStreamEvent(text="")

    fallback_cand = await SkillDistiller().distill_with_llm(
        traj,
        msgs,
        provider=_BrokenProvider("gpt-4o-mini", ""),
        name="verify-suite",
        workspace_root=tmp_path,
    )
    assert fallback_cand is not None
    assert "Tool Execution Pattern" in fallback_cand.content


def test_sandbox_backend_wrapping_and_strict_enforcement(tmp_path: Path) -> None:
    """Sandbox adapter wraps bwrap/sandbox-exec/Windows env and enforces strict mode."""
    # Off mode leaves args unchanged
    exe, args, env = wrap_subprocess_command(
        "bash",
        ["-c", "echo hi"],
        workspace=tmp_path,
        mode="off",
    )
    assert exe == "bash"
    assert args == ["-c", "echo hi"]
    assert env is None

    # Linux bwrap wrapping
    lin_status = detect_sandbox_backend(
        platform_name="linux",
        which_fn=lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
    )
    assert lin_status.backend == "bwrap"
    b_exe, b_args, b_env = wrap_subprocess_command(
        "/bin/bash",
        ["-c", "pytest"],
        workspace=tmp_path,
        mode="auto",
        allow_network=False,
        platform_name="linux",
        which_fn=lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
    )
    assert b_exe == "/usr/bin/bwrap"
    assert "--ro-bind" in b_args
    assert "--unshare-net" in b_args
    assert b_env is not None and b_env["AGENTSX_SANDBOX_ACTIVE"] == "1"

    # macOS sandbox-exec wrapping
    mac_exe, mac_args, _ = wrap_subprocess_command(
        "/bin/zsh",
        ["-c", "pytest"],
        workspace=tmp_path,
        mode="auto",
        platform_name="darwin",
        which_fn=lambda name: (
            "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None
        ),
    )
    assert mac_exe == "/usr/bin/sandbox-exec"
    assert mac_args[0] == "-p"
    assert "(deny file-write*" in mac_args[1]

    # Strict fails closed when OS sandbox unavailable
    with pytest.raises(PolicyError, match="Strict OS sandbox"):
        wrap_subprocess_command(
            "bash",
            ["-c", "echo hi"],
            workspace=tmp_path,
            mode="strict",
            platform_name="linux",
            which_fn=lambda _name: None,
        )


@pytest.mark.asyncio
async def test_tool_bash_respects_bound_sandbox_mode_and_diagnostics(
    tmp_path: Path,
) -> None:
    """tool_bash reads ContextVar sandbox mode and verifier extracts diagnostics."""
    tok = bind_sandbox_mode("strict")
    try:
        with patch(
            "agentsx.tools.builtin.exec.shell.wrap_subprocess_command",
            side_effect=PolicyError("strict sandbox blocked"),
        ):
            out = await tool_bash(command="echo hi", cwd=str(tmp_path))
            assert "strict sandbox blocked" in out
    finally:
        reset_sandbox_mode(tok)

    raw_output = "\n".join(
        [
            "Collecting tests...",
            "Noise progress line 1",
            "agentsx/app.py:42: error: Incompatible return value type",
            "FAILED tests/test_app.py::test_calc - AssertionError",
        ]
    )
    summary = extract_diagnostic_summary(raw_output)
    assert "agentsx/app.py:42: error:" in summary
    assert "FAILED tests/test_app.py::test_calc" in summary
    assert "Collecting tests" not in summary
