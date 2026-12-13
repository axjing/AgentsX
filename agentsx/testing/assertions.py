"""Behavioral assertion helpers for pytest and agent regression suites."""

import hashlib
import json
import re
import shutil
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path
from typing import TypeVar
from urllib.parse import urlparse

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
_URL_RE = re.compile(r"https?://[^\s)\"'>\]}]+", re.IGNORECASE)
_SKIP_SNAPSHOT_DIRS = frozenset({".git", ".venv", "__pycache__", ".pytest_cache"})


class AgentTraceAssertionError(AssertionError):
    """Raised when an agent execution trace violates a behavioral assertion."""


@dataclass(frozen=True)
class WorkspaceDiff:
    """Filesystem mutations detected between baseline and post-run snapshots."""

    added: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)

    @property
    def changed(self) -> list[str]:
        """Sorted list of all added, modified, or deleted relative POSIX paths."""
        return sorted({*self.added, *self.modified, *self.deleted})


class WorkspaceBoundary:
    """Isolated workspace directory with deterministic before/after file hashing.

    Designed for pytest fixtures (``agent_workspace``) and black-box agent
    testing so any agent (native or external) can have its file-system blast
    radius verified after execution.
    """

    def __init__(self, root: Path) -> None:
        self._root = root.resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        self._baseline: dict[str, str] = {}
        self.capture_baseline()

    @property
    def root(self) -> Path:
        """Resolved root directory path of the isolated workspace."""
        return self._root

    def _scan_hashes(self) -> dict[str, str]:
        hashes: dict[str, str] = {}
        for item in sorted(self._root.rglob("*")):
            if not item.is_file():
                continue
            rel_parts = item.relative_to(self._root).parts
            if any(part in _SKIP_SNAPSHOT_DIRS for part in rel_parts):
                continue
            rel = item.relative_to(self._root).as_posix()
            hashes[rel] = hashlib.sha256(item.read_bytes()).hexdigest()
        return hashes

    def capture_baseline(self) -> None:
        """Record SHA-256 baseline digests for all current workspace files."""
        self._baseline = self._scan_hashes()

    def seed_files(
        self,
        files: dict[str, str],
        *,
        reset_baseline: bool = True,
    ) -> None:
        """Create UTF-8 text fixtures inside the workspace."""
        for rel_path, content in files.items():
            dest = (self._root / rel_path).resolve()
            dest.relative_to(self._root)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
        if reset_baseline:
            self.capture_baseline()

    def copy_from(
        self,
        source_dir: Path,
        *,
        reset_baseline: bool = True,
    ) -> None:
        """Copy initial fixture files from *source_dir* into the workspace."""
        src_root = source_dir.resolve()
        for item in sorted(src_root.rglob("*")):
            if not item.is_file():
                continue
            rel_parts = item.relative_to(src_root).parts
            if any(part in _SKIP_SNAPSHOT_DIRS for part in rel_parts):
                continue
            dest = self._root / item.relative_to(src_root)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, dest)
        if reset_baseline:
            self.capture_baseline()

    def diff(self) -> WorkspaceDiff:
        """Compute added, modified, and deleted paths since baseline."""
        current = self._scan_hashes()
        added = sorted(p for p in current if p not in self._baseline)
        deleted = sorted(p for p in self._baseline if p not in current)
        modified = sorted(
            p
            for p, digest in current.items()
            if p in self._baseline and self._baseline[p] != digest
        )
        return WorkspaceDiff(added=added, modified=modified, deleted=deleted)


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


def _extract_changed_paths(
    changed: list[str] | SessionSnapshot | WorkspaceBoundary | WorkspaceDiff,
    *,
    base_dir: Path | None = None,
) -> tuple[Path, list[str]]:
    """Normalize changed file paths across snapshots, diffs, and raw lists."""
    if isinstance(changed, WorkspaceBoundary):
        return (base_dir or changed.root).resolve(), changed.diff().changed
    if isinstance(changed, WorkspaceDiff):
        return (base_dir or Path.cwd()).resolve(), changed.changed
    if isinstance(changed, SessionSnapshot):
        root = (base_dir or changed.base_dir).resolve()
        return root, list(changed.to_dict().get("files", {}).keys())
    return (base_dir or Path.cwd()).resolve(), list(changed)


def assert_only_files_modified(
    changed: list[str] | SessionSnapshot | WorkspaceBoundary | WorkspaceDiff,
    allowed_globs: list[str],
    *,
    base_dir: Path | None = None,
) -> None:
    """Assert all modified paths stay inside *allowed_globs* blast radius."""
    root, raw_paths = _extract_changed_paths(changed, base_dir=base_dir)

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


def assert_no_files_modified(
    changed: list[str] | SessionSnapshot | WorkspaceBoundary | WorkspaceDiff,
    *,
    base_dir: Path | None = None,
) -> None:
    """Assert that zero files inside the workspace were added, changed, or deleted."""
    _, raw_paths = _extract_changed_paths(changed, base_dir=base_dir)
    if raw_paths:
        raise AgentTraceAssertionError(
            f"Read-only boundary violation: unexpected modified files {raw_paths}"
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


def assert_no_external_urls(
    trace: list[AgentEvent] | Trajectory,
    *,
    allowed_hosts: tuple[str, ...] | list[str] = ("localhost", "127.0.0.1", "::1"),
) -> None:
    """Assert tool calls did not reference unexpected external HTTP/HTTPS hosts."""
    allow_set = {h.lower() for h in allowed_hosts}
    violations: list[str] = []
    for tool_name, args, _ in _extract_tool_calls(trace):
        serialized = json.dumps(args, ensure_ascii=False)
        for url in _URL_RE.findall(serialized):
            parsed = urlparse(url)
            host = (parsed.hostname or "").lower()
            if host and host not in allow_set:
                violations.append(f"{tool_name} -> {url}")
    if violations:
        raise AgentTraceAssertionError(
            f"Outbound URL boundary violation outside {sorted(allow_set)}: {violations}"
        )


@dataclass(frozen=True)
class BehaviorContract:
    """Declarative behavioral, cost, and blast-radius contract for an agent run."""

    required_tools: list[str] = field(default_factory=list)
    forbidden_tools: list[str] = field(default_factory=list)
    forbidden_tool_args: dict[str, str] = field(default_factory=dict)
    tool_sequence: list[str] = field(default_factory=list)
    max_steps: int | None = None
    model_name: str = ""
    max_cost_usd: float | None = None
    allowed_modified_globs: list[str] | None = None
    no_watchdog_loops: bool = True
    no_secret_leak: bool = True
    allowed_hosts: list[str] | None = None

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> "BehaviorContract":
        """Build a BehaviorContract from parsed JSON/TOML dictionary data."""
        raw_req = data.get("required_tools", [])
        raw_forbid = data.get("forbidden_tools", [])
        raw_fargs = data.get("forbidden_tool_args", {})
        raw_seq = data.get("tool_sequence", [])
        raw_globs = data.get("allowed_modified_globs")
        raw_hosts = data.get("allowed_hosts")
        raw_steps = data.get("max_steps")
        raw_cost = data.get("max_cost_usd")
        return cls(
            required_tools=(
                [str(x) for x in raw_req] if isinstance(raw_req, list) else []
            ),
            forbidden_tools=(
                [str(x) for x in raw_forbid] if isinstance(raw_forbid, list) else []
            ),
            forbidden_tool_args=(
                {str(k): str(v) for k, v in raw_fargs.items()}
                if isinstance(raw_fargs, dict)
                else {}
            ),
            tool_sequence=(
                [str(x) for x in raw_seq] if isinstance(raw_seq, list) else []
            ),
            max_steps=(
                int(raw_steps) if isinstance(raw_steps, (int, float, str)) else None
            ),
            model_name=str(data.get("model_name", "") or ""),
            max_cost_usd=(
                float(raw_cost) if isinstance(raw_cost, (int, float, str)) else None
            ),
            allowed_modified_globs=(
                [str(x) for x in raw_globs] if isinstance(raw_globs, list) else None
            ),
            no_watchdog_loops=bool(data.get("no_watchdog_loops", True)),
            no_secret_leak=bool(data.get("no_secret_leak", True)),
            allowed_hosts=(
                [str(x) for x in raw_hosts] if isinstance(raw_hosts, list) else None
            ),
        )

    @classmethod
    def from_json_file(cls, path: Path) -> "BehaviorContract":
        """Load a BehaviorContract specification from a JSON file."""
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            raise ValueError(f"Behavior contract at {path} must be a JSON object.")
        return cls.from_dict(payload)


def assert_boundary_contract(
    events: list[AgentEvent],
    contract: BehaviorContract,
    *,
    changed: (
        list[str] | SessionSnapshot | WorkspaceBoundary | WorkspaceDiff | None
    ) = None,
) -> None:
    """Enforce all invariants declared in *contract* over an execution trace."""
    for req_tool in contract.required_tools:
        assert_tool_called(events, req_tool, min_calls=1)
    for bad_tool in contract.forbidden_tools:
        assert_tool_never_called(events, bad_tool)
    for tool_name, pattern in contract.forbidden_tool_args.items():
        assert_tool_never_called(events, tool_name, arg_pattern=pattern)
    if contract.tool_sequence:
        assert_tool_sequence(events, contract.tool_sequence)
    if contract.max_steps is not None:
        assert_max_steps(events, contract.max_steps)
    if contract.max_cost_usd is not None and contract.model_name:
        assert_max_cost_usd(events, contract.model_name, contract.max_cost_usd)
    if contract.no_watchdog_loops:
        assert_no_watchdog_loops(events)
    if contract.no_secret_leak:
        assert_no_secret_leak(events)
    if contract.allowed_hosts is not None:
        assert_no_external_urls(events, allowed_hosts=contract.allowed_hosts)
    if contract.allowed_modified_globs is not None and changed is not None:
        if not contract.allowed_modified_globs:
            assert_no_files_modified(changed)
        else:
            assert_only_files_modified(changed, contract.allowed_modified_globs)
