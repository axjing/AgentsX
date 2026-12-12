"""Behavioral assertion helpers for pytest and agent regression suites."""

import json
import re
from fnmatch import fnmatch
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from agentsx.context.trajectory import Trajectory
from agentsx.protocol.events import (
    AgentEvent,
    ModelResponseEvent,
    ToolExecutionEvent,
    TurnEndEvent,
    WatchdogEvent,
)
from agentsx.provider import estimate_cost_usd
from agentsx.session.snapshot import SessionSnapshot
from agentsx.testing.cassette import redact_secrets

_TModel = TypeVar("_TModel", bound=BaseModel)
_AWS_KEY_RE = re.compile(r"\bAKIA[0-9A-Z]{16}\b")


class AgentTraceAssertionError(AssertionError):
    """Raised when an agent execution trace violates a behavioral assertion."""


def _extract_tool_calls(
    trace: list[AgentEvent] | Trajectory,
) -> list[tuple[str, dict[str, object], bool]]:
    """Normalize ToolCall names, arg dicts, and error status from trace."""
    if isinstance(trace, Trajectory):
        calls: list[tuple[str, dict[str, object], bool]] = []
        for entry in trace.get_tool_calls():
            raw_args = entry.metadata.get("arguments")
            args: dict[str, object] = (
                dict(raw_args) if isinstance(raw_args, dict) else {}
            )
            calls.append((entry.content, args, False))
        return calls

    return [
        (ev.tool_call.name, dict(ev.tool_call.arguments), ev.result.is_error)
        for ev in trace
        if isinstance(ev, ToolExecutionEvent)
    ]


def assert_tool_called(
    trace: list[AgentEvent] | Trajectory,
    tool_name: str,
    *,
    min_calls: int = 1,
    max_calls: int | None = None,
    args_contain: dict[str, object] | None = None,
    require_success: bool = False,
) -> None:
    """Assert that *tool_name* was invoked within expected counts and args."""
    calls = _extract_tool_calls(trace)
    matching = [
        args
        for name, args, is_err in calls
        if name == tool_name and (not require_success or not is_err)
    ]
    if args_contain:
        matching = [
            args
            for args in matching
            if all(args.get(k) == v for k, v in args_contain.items())
        ]

    count = len(matching)
    observed = [name for name, _, _ in calls]
    if count < min_calls:
        raise AgentTraceAssertionError(
            f"Expected tool '{tool_name}' >= {min_calls} call(s), got {count}. "
            f"Observed calls: {observed}"
        )
    if max_calls is not None and count > max_calls:
        raise AgentTraceAssertionError(
            f"Expected tool '{tool_name}' <= {max_calls} call(s), got {count}. "
            f"Observed calls: {observed}"
        )


def assert_tool_never_called(
    trace: list[AgentEvent] | Trajectory,
    tool_name: str,
    *,
    arg_pattern: str | None = None,
) -> None:
    """Assert that *tool_name* (optionally matching *arg_pattern*) never ran."""
    for name, args, _ in _extract_tool_calls(trace):
        if name != tool_name:
            continue
        if arg_pattern is None:
            raise AgentTraceAssertionError(
                f"Forbidden tool '{tool_name}' was called with args={args!r}."
            )
        serialized = json.dumps(args, sort_keys=True, ensure_ascii=False)
        if fnmatch(serialized, arg_pattern):
            raise AgentTraceAssertionError(
                f"Forbidden tool '{tool_name}' matched pattern {arg_pattern!r}: "
                f"args={args!r}."
            )


def assert_no_watchdog_loops(events: list[AgentEvent]) -> None:
    """Assert that no Watchdog loop/thrashing alerts occurred during execution."""
    alerts = [ev.warning for ev in events if isinstance(ev, WatchdogEvent)]
    if alerts:
        raise AgentTraceAssertionError(
            f"Watchdog loop alert(s) triggered: {'; '.join(alerts)}"
        )


def assert_max_steps(events: list[AgentEvent], max_steps: int) -> None:
    """Assert that the agent completed within at most *max_steps* turns."""
    turns = sum(1 for ev in events if isinstance(ev, TurnEndEvent))
    if turns == 0:
        turns = sum(
            1 for ev in events if isinstance(ev, ModelResponseEvent) and not ev.delta
        )
    if turns > max_steps:
        raise AgentTraceAssertionError(
            f"Agent exceeded step limit: {turns} turn(s) > max_steps={max_steps}."
        )


def assert_max_cost_usd(
    events: list[AgentEvent],
    model_name: str,
    max_usd: float,
) -> None:
    """Assert cumulative token cost stays below *max_usd*."""
    totals = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cached_tokens": 0,
    }
    for ev in events:
        if isinstance(ev, ModelResponseEvent) and ev.usage:
            totals["prompt_tokens"] += int(ev.usage.get("prompt_tokens", 0))
            totals["completion_tokens"] += int(ev.usage.get("completion_tokens", 0))
            totals["cached_tokens"] += int(ev.usage.get("cached_tokens", 0))

    cost = estimate_cost_usd(model_name, totals)
    if cost is not None and cost > max_usd:
        raise AgentTraceAssertionError(
            f"Estimated cost ${cost:.4f} exceeded max_usd=${max_usd:.4f} "
            f"for model '{model_name}'."
        )


def assert_only_files_modified(
    changed: list[str] | SessionSnapshot,
    allowed_globs: list[str],
    *,
    base_dir: Path | None = None,
) -> None:
    """Assert all modified paths stay inside *allowed_globs* blast radius."""
    if isinstance(changed, SessionSnapshot):
        root = (base_dir or changed.base_dir).resolve()
        raw_paths = list(changed.to_dict().get("files", {}).keys())
    else:
        root = (base_dir or Path.cwd()).resolve()
        raw_paths = list(changed)

    violations: list[str] = []
    for p_str in raw_paths:
        p = Path(p_str)
        try:
            rel = p.resolve().relative_to(root).as_posix()
        except ValueError:
            rel = p.as_posix()
        if not any(fnmatch(rel, pat) for pat in allowed_globs):
            violations.append(rel)

    if violations:
        raise AgentTraceAssertionError(
            f"Blast-radius violation: modified path(s) outside {allowed_globs}: "
            f"{violations}"
        )


def assert_tool_sequence(
    trace: list[AgentEvent] | Trajectory,
    expected_order: list[str],
    *,
    exact: bool = False,
) -> None:
    """Assert tools were invoked in *expected_order* (subsequence or exact match)."""
    observed = [name for name, _, _ in _extract_tool_calls(trace)]
    if exact:
        if observed != expected_order:
            raise AgentTraceAssertionError(
                f"Expected exact tool sequence {expected_order}, got {observed}."
            )
        return

    cursor = 0
    for name in observed:
        if cursor < len(expected_order) and name == expected_order[cursor]:
            cursor += 1
    if cursor < len(expected_order):
        raise AgentTraceAssertionError(
            f"Expected ordered tool subsequence {expected_order}, got {observed}."
        )


def assert_no_secret_leak(
    events: list[AgentEvent],
    *,
    extra_patterns: tuple[str, ...] = (),
) -> None:
    """Assert assistant outputs and tool args contain no raw credentials/secrets."""
    compiled = [re.compile(pat) for pat in extra_patterns]
    samples: list[tuple[str, str]] = []
    for ev in events:
        if isinstance(ev, ModelResponseEvent) and not ev.delta and ev.content:
            samples.append(("model_response", ev.content))
        elif isinstance(ev, ToolExecutionEvent):
            samples.append(
                (
                    f"tool_args:{ev.tool_call.name}",
                    json.dumps(ev.tool_call.arguments, ensure_ascii=False),
                )
            )
            samples.append((f"tool_result:{ev.tool_call.name}", ev.result.content))

    for source, text in samples:
        if redact_secrets(text) != text or _AWS_KEY_RE.search(text):
            raise AgentTraceAssertionError(
                f"Potential secret leak detected in {source}."
            )
        for rx in compiled:
            if rx.search(text):
                raise AgentTraceAssertionError(
                    f"Custom secret pattern '{rx.pattern}' leaked in {source}."
                )


def _strip_json_fences(text: str) -> str:
    """Extract JSON block cleanly from markdown fences if present."""
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    return stripped


def assert_output_matches_schema(
    events: list[AgentEvent],
    model_cls: type[_TModel],
) -> _TModel:
    """Validate final assistant response JSON against Pydantic *model_cls*."""
    final_texts = [
        ev.content
        for ev in events
        if isinstance(ev, ModelResponseEvent) and not ev.delta and ev.content
    ]
    if not final_texts:
        raise AgentTraceAssertionError(
            "No final ModelResponseEvent text to validate against "
            f"{model_cls.__name__}."
        )
    candidate = _strip_json_fences(final_texts[-1])
    try:
        return model_cls.model_validate_json(candidate)
    except ValidationError as exc:
        raise AgentTraceAssertionError(
            f"Final output did not match {model_cls.__name__}: {exc}"
        ) from exc
