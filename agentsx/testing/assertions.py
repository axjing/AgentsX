"""Behavioral assertion helpers for pytest and agent regression suites."""

import json
from fnmatch import fnmatch
from pathlib import Path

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
