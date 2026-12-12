"""Evaluation runner for AgentsX task suites."""

import json
import time
from collections.abc import Callable
from pathlib import Path

from agentsx.agent.verifier import run_completion_verification
from agentsx.eval.models import (
    EvalCase,
    EvalCaseResult,
    EvalMatrixReport,
    EvalReport,
    ModelMatrixRow,
    RegressionCheckResult,
)
from agentsx.protocol.events import AgentEvent, ErrorEvent, ModelResponseEvent
from agentsx.provider import Provider
from agentsx.runtime import AgentRuntime, RuntimeConfig, coerce_agent_mode
from agentsx.testing.assertions import (
    AgentTraceAssertionError,
    assert_max_cost_usd,
    assert_max_steps,
    assert_tool_called,
    assert_tool_never_called,
)
from agentsx.testing.cassette import (
    DEFAULT_STUB_TOOL_PATTERNS,
    ReplayProvider,
    StubToolRegistry,
    TrajectoryCassette,
)
from agentsx.tools import ToolRegistry
from agentsx.tools.builtin import ALL_TOOLS


def load_eval_suite(suite_path: Path) -> list[EvalCase]:
    """Load EvalCase definitions from a JSON array or JSONL file."""
    raw_text = suite_path.read_text(encoding="utf-8").strip()
    if not raw_text:
        return []

    if suite_path.suffix.lower() == ".jsonl":
        items = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
    else:
        parsed = json.loads(raw_text)
        items = parsed if isinstance(parsed, list) else parsed.get("cases", [])

    cases: list[EvalCase] = []
    for idx, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        cases.append(
            EvalCase(
                id=str(item.get("id") or f"case_{idx}"),
                prompt=str(item.get("prompt", "")),
                expected_substrings=[
                    str(x) for x in (item.get("expected_substrings") or [])
                ],
                forbidden_substrings=[
                    str(x) for x in (item.get("forbidden_substrings") or [])
                ],
                required_tools=[str(x) for x in (item.get("required_tools") or [])],
                forbidden_tools=[str(x) for x in (item.get("forbidden_tools") or [])],
                verify_command=str(item.get("verify_command", "")),
                cassette=str(item.get("cassette", "")),
                stub_tools=bool(item.get("stub_tools", False)),
                stub_patterns=[str(x) for x in (item.get("stub_patterns") or [])],
                workspace=str(item.get("workspace", "")),
                model_name=str(item.get("model_name", "")),
                mode=str(item.get("mode", "safe")),
                max_steps=int(item.get("max_steps", 8)),
                max_steps_used=int(item.get("max_steps_used", 0)),
                max_cost_usd=float(item.get("max_cost_usd", 0.0)),
                timeout=float(item.get("timeout", 60.0)),
            )
        )
    return cases


class EvalRunner:
    """Executes an evaluation suite and aggregates accuracy, latency, and cost."""

    def __init__(
        self,
        *,
        default_workspace: Path | None = None,
        default_model: str = "",
        provider_factory: Callable[[EvalCase], Provider] | None = None,
        extra_system_prompt: str = "",
    ) -> None:
        self._default_workspace = default_workspace
        self._default_model = default_model
        self._provider_factory = provider_factory
        self._extra_system_prompt = extra_system_prompt

    async def run_case(self, case: EvalCase) -> EvalCaseResult:
        """Execute one EvalCase inside a fresh AgentRuntime."""
        start = time.monotonic()
        ws = (
            Path(case.workspace).resolve()
            if case.workspace
            else self._default_workspace
        )
        loaded_cassette: TrajectoryCassette | None = None
        provider: Provider | None = (
            self._provider_factory(case) if self._provider_factory else None
        )
        if case.cassette:
            cass_path = Path(case.cassette)
            if not cass_path.is_absolute() and ws is not None:
                cass_path = ws / cass_path
            if cass_path.is_file():
                loaded_cassette = TrajectoryCassette.load(cass_path)
                if provider is None:
                    provider = ReplayProvider(loaded_cassette)

        tools_registry: ToolRegistry | None = None
        if case.stub_tools and loaded_cassette is not None:
            base_tools = ToolRegistry()
            base_tools.register_all(*ALL_TOOLS)
            patterns = (
                tuple(case.stub_patterns)
                if case.stub_patterns
                else DEFAULT_STUB_TOOL_PATTERNS
            )
            tools_registry = StubToolRegistry(
                base_tools,
                loaded_cassette,
                stub_patterns=patterns,
            )

        cfg = RuntimeConfig(
            model_name=case.model_name or self._default_model,
            system_prompt=self._extra_system_prompt or None,
            workspace=ws,
            mode=coerce_agent_mode(case.mode),
            max_steps=case.max_steps,
            tools=tools_registry,
            enable_mcp=False,
            enable_extensions=False,
            provider=provider,
        )

        output = ""
        prompt_tokens = 0
        completion_tokens = 0
        cost_usd: float | None = None
        failure_reason = ""
        events: list[AgentEvent] = []
        resolved_model = case.model_name or self._default_model

        try:
            async with await AgentRuntime.create(cfg) as runtime:
                resolved_model = runtime.model_name
                parts: list[str] = []
                last_error: Exception | None = None
                async for event in runtime.prompt(case.prompt, timeout=case.timeout):
                    events.append(event)
                    if isinstance(event, ModelResponseEvent) and not event.delta:
                        if event.content:
                            parts.append(event.content)
                    elif isinstance(event, ErrorEvent):
                        last_error = event.error
                if not parts and last_error is not None:
                    raise last_error
                output = "\n".join(parts)
                stats = runtime.harness.token_stats
                prompt_tokens = stats.get("prompt_tokens", 0)
                completion_tokens = stats.get("completion_tokens", 0)
                cost_usd = runtime.harness.total_cost_usd
        except Exception as exc:  # noqa: BLE001
            failure_reason = f"runtime error: {exc}"

        if not failure_reason:
            for exp in case.expected_substrings:
                if exp not in output:
                    failure_reason = f"missing expected text: {exp!r}"
                    break
        if not failure_reason:
            for forb in case.forbidden_substrings:
                if forb in output:
                    failure_reason = f"matched forbidden text: {forb!r}"
                    break
        if not failure_reason:
            try:
                for req_tool in case.required_tools:
                    assert_tool_called(events, req_tool)
                for forb_tool in case.forbidden_tools:
                    assert_tool_never_called(events, forb_tool)
                if case.max_steps_used > 0:
                    assert_max_steps(events, case.max_steps_used)
                if case.max_cost_usd > 0.0:
                    assert_max_cost_usd(events, resolved_model, case.max_cost_usd)
            except AgentTraceAssertionError as exc:
                failure_reason = str(exc)
        if not failure_reason and case.verify_command:
            ok, report = await run_completion_verification(
                workspace=ws,
                command=case.verify_command,
            )
            if not ok:
                failure_reason = f"verify_command failed: {report[:200]}"

        elapsed = round(time.monotonic() - start, 4)
        return EvalCaseResult(
            case_id=case.id,
            passed=not failure_reason,
            latency_seconds=elapsed,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost_usd,
            output=output,
            failure_reason=failure_reason,
        )

    async def run_suite(self, cases: list[EvalCase]) -> EvalReport:
        """Run all *cases* sequentially and return an aggregate EvalReport."""
        results: list[EvalCaseResult] = []
        for case in cases:
            results.append(await self.run_case(case))

        total = len(results)
        passed = sum(1 for r in results if r.passed)
        pass_rate = (passed / total) if total > 0 else 0.0
        total_latency = sum(r.latency_seconds for r in results)
        total_tokens = sum(r.prompt_tokens + r.completion_tokens for r in results)
        total_cost = sum(r.cost_usd or 0.0 for r in results)
        return EvalReport(
            results=results,
            total_cases=total,
            passed_cases=passed,
            pass_rate=pass_rate,
            total_latency_seconds=round(total_latency, 4),
            total_tokens=total_tokens,
            total_cost_usd=round(total_cost, 6),
        )

    async def run_matrix(
        self,
        cases: list[EvalCase],
        models: list[str],
    ) -> EvalMatrixReport:
        """Execute *cases* side-by-side across each model in *models*."""
        clean_models = [m.strip() for m in models if m.strip()]
        rows: list[ModelMatrixRow] = []
        for model_name in clean_models:
            scoped_cases = [
                EvalCase(
                    id=c.id,
                    prompt=c.prompt,
                    expected_substrings=list(c.expected_substrings),
                    forbidden_substrings=list(c.forbidden_substrings),
                    verify_command=c.verify_command,
                    workspace=c.workspace,
                    model_name=model_name,
                    mode=c.mode,
                    max_steps=c.max_steps,
                    timeout=c.timeout,
                )
                for c in cases
            ]
            report = await self.run_suite(scoped_cases)
            avg_lat = (
                round(report.total_latency_seconds / report.total_cases, 4)
                if report.total_cases > 0
                else 0.0
            )
            eff = (
                round(report.pass_rate / max(report.total_cost_usd, 1e-6), 2)
                if report.total_cost_usd > 0.0
                else round(report.pass_rate * 100.0, 2)
            )
            rows.append(
                ModelMatrixRow(
                    model_name=model_name,
                    report=report,
                    avg_latency_seconds=avg_lat,
                    cost_efficiency_score=eff,
                )
            )

        best_model = ""
        if rows:
            best_row = max(
                rows,
                key=lambda r: (
                    r.report.pass_rate,
                    -r.report.total_cost_usd,
                    -r.avg_latency_seconds,
                ),
            )
            best_model = best_row.model_name
        return EvalMatrixReport(rows=rows, best_model=best_model)

    async def compare_with_candidate(
        self,
        cases: list[EvalCase],
        candidate_instructions: str,
        *,
        baseline_report: EvalReport | None = None,
        max_cost_multiplier: float = 1.5,
    ) -> RegressionCheckResult:
        """Verify that injecting *candidate_instructions* does not regress evals."""
        base = baseline_report or await self.run_suite(cases)
        cand_runner = EvalRunner(
            default_workspace=self._default_workspace,
            default_model=self._default_model,
            provider_factory=self._provider_factory,
            extra_system_prompt=candidate_instructions,
        )
        cand = await cand_runner.run_suite(cases)

        cost_ok = True
        if base.total_cost_usd > 0.0 and cand.total_cost_usd > (
            base.total_cost_usd * max_cost_multiplier
        ):
            cost_ok = False

        pass_ok = cand.pass_rate >= base.pass_rate
        approved = pass_ok and cost_ok
        if not pass_ok:
            reason = (
                f"pass rate regressed ({cand.pass_rate * 100:.1f}% < "
                f"{base.pass_rate * 100:.1f}%)"
            )
        elif not cost_ok:
            reason = (
                f"cost exceeded {max_cost_multiplier:.1f}x baseline "
                f"(${cand.total_cost_usd:.4f} vs ${base.total_cost_usd:.4f})"
            )
        else:
            reason = (
                f"verified ({cand.pass_rate * 100:.1f}% >= {base.pass_rate * 100:.1f}%)"
            )
        return RegressionCheckResult(
            approved=approved,
            baseline_pass_rate=base.pass_rate,
            candidate_pass_rate=cand.pass_rate,
            baseline_cost_usd=base.total_cost_usd,
            candidate_cost_usd=cand.total_cost_usd,
            reason=reason,
        )
