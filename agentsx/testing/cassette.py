"""Deterministic VCR-style recording, secret redaction, and counterfactual replay."""

import hashlib
import json
import re
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

from agentsx.extensions.api import EVENT_ON_TOOL_RESULT, ExtensionAPI, ExtensionEvent
from agentsx.protocol.errors import ProviderError
from agentsx.protocol.events import (
    AgentEvent,
    ModelResponseEvent,
    StreamEvent,
    TextStreamEvent,
    ToolCallStreamEvent,
    ToolExecutionEvent,
    TurnEndEvent,
    UsageStreamEvent,
)
from agentsx.protocol.messages import (
    AgentMessage,
    ToolCall,
    ToolResult,
    ToolResultStatus,
)
from agentsx.provider import estimate_cost_usd
from agentsx.provider.abc import Model, Provider
from agentsx.tools import ToolRegistry, ToolSpec

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "<REDACTED_API_KEY>"),
    (
        re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._-]{12,}"),
        r"\1<REDACTED_TOKEN>",
    ),
    (
        re.compile(
            r"(?i)((?:api_key|x-api-key|authorization|token|secret)"
            r"\s*[:=]\s*['\"]?)([^\s'\";,]{6,})"
        ),
        r"\1<REDACTED>",
    ),
)


def redact_secrets(text: str) -> str:
    """Mask likely API keys and bearer tokens before saving cassette payloads."""
    sanitized = text
    for pattern, repl in _SECRET_PATTERNS:
        sanitized = pattern.sub(repl, sanitized)
    return sanitized


def compute_request_digest(
    messages: list[AgentMessage],
    tool_names: list[str] | None = None,
) -> str:
    """Compute a deterministic SHA-256 fingerprint for an LLM request."""
    canonical_msgs = [
        {
            "role": m.role.value,
            "content": redact_secrets(m.content),
            "name": m.name or "",
            "tool_call_id": m.tool_call_id or "",
            "tool_calls": [
                {"name": tc.name, "arguments": tc.arguments}
                for tc in (m.tool_calls or [])
            ],
        }
        for m in messages
    ]
    payload = json.dumps(
        {"messages": canonical_msgs, "tools": sorted(tool_names or [])},
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclass
class CassetteStep:
    """Single recorded LLM step inside a TrajectoryCassette."""

    step: int
    request_digest: str
    request_preview: str = ""
    text_chunks: list[str] = field(default_factory=list)
    tool_calls: list[dict[str, object]] = field(default_factory=list)
    usage: dict[str, int] | None = None
    tool_results: list[dict[str, object]] = field(default_factory=list)

    def to_dict(self) -> dict[str, object]:
        """Serialize step to a JSON-compatible dict."""
        return {
            "step": self.step,
            "request_digest": self.request_digest,
            "request_preview": self.request_preview,
            "text_chunks": list(self.text_chunks),
            "tool_calls": list(self.tool_calls),
            "usage": dict(self.usage) if self.usage is not None else None,
            "tool_results": list(self.tool_results),
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> "CassetteStep":
        """Deserialize a CassetteStep from JSON dict data."""
        raw_chunks = data.get("text_chunks")
        chunks = [str(c) for c in raw_chunks] if isinstance(raw_chunks, list) else []
        raw_tcs = data.get("tool_calls")
        tool_calls = (
            [dict(tc) for tc in raw_tcs if isinstance(tc, dict)]
            if isinstance(raw_tcs, list)
            else []
        )
        raw_trs = data.get("tool_results")
        tool_results = (
            [dict(tr) for tr in raw_trs if isinstance(tr, dict)]
            if isinstance(raw_trs, list)
            else []
        )
        raw_usage = data.get("usage")
        usage = (
            {str(k): int(v) for k, v in raw_usage.items()}
            if isinstance(raw_usage, dict)
            else None
        )
        raw_step = data.get("step", 0)
        return cls(
            step=int(raw_step) if isinstance(raw_step, (int, float, str)) else 0,
            request_digest=str(data.get("request_digest", "")),
            request_preview=str(data.get("request_preview", "")),
            text_chunks=chunks,
            tool_calls=tool_calls,
            usage=usage,
            tool_results=tool_results,
        )


@dataclass
class TrajectoryCassette:
    """Ordered collection of recorded provider steps stored locally as JSON."""

    model_id: str = "unknown"
    provider_name: str = "openai"
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    steps: list[CassetteStep] = field(default_factory=list)
    metadata: dict[str, object] = field(default_factory=dict)

    def save(self, path: Path) -> Path:
        """Persist cassette to *path* with secret redaction applied."""
        resolved = path.resolve()
        resolved.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": 1,
            "model_id": self.model_id,
            "provider_name": self.provider_name,
            "created_at": self.created_at,
            "metadata": self.metadata,
            "steps": [s.to_dict() for s in self.steps],
        }
        raw_json = json.dumps(payload, indent=2, ensure_ascii=False)
        resolved.write_text(redact_secrets(raw_json) + "\n", encoding="utf-8")
        return resolved

    @classmethod
    def load(cls, path: Path) -> "TrajectoryCassette":
        """Load a saved TrajectoryCassette from *path*."""
        data = json.loads(path.read_text(encoding="utf-8"))
        raw_steps = data.get("steps", [])
        steps = [
            CassetteStep.from_dict(item) for item in raw_steps if isinstance(item, dict)
        ]
        meta = data.get("metadata")
        return cls(
            model_id=str(data.get("model_id", "unknown")),
            provider_name=str(data.get("provider_name", "openai")),
            created_at=str(data.get("created_at", "")),
            steps=steps,
            metadata=dict(meta) if isinstance(meta, dict) else {},
        )

    @classmethod
    def from_otlp(cls, payload: dict[str, object]) -> "TrajectoryCassette":
        """Convert an OTLP JSON trace payload into a replayable TrajectoryCassette."""
        spans: list[dict[str, object]] = []
        raw_rs = payload.get("resourceSpans")
        if isinstance(raw_rs, list):
            for rs in raw_rs:
                if not isinstance(rs, dict):
                    continue
                raw_ss = rs.get("scopeSpans")
                if not isinstance(raw_ss, list):
                    continue
                for ss in raw_ss:
                    if not isinstance(ss, dict):
                        continue
                    raw_sp = ss.get("spans")
                    if isinstance(raw_sp, list):
                        spans.extend(sp for sp in raw_sp if isinstance(sp, dict))

        def _span_start(sp: dict[str, object]) -> int:
            raw_val = sp.get("startTimeUnixNano", 0)
            return int(raw_val) if isinstance(raw_val, (int, str)) else 0

        spans.sort(key=_span_start)
        steps: list[CassetteStep] = []
        model_id = "unknown"

        for sp in spans:
            attrs = _decode_otlp_attributes(sp.get("attributes"))
            sp_name = str(sp.get("name", ""))
            req_model = str(attrs.get("gen_ai.request.model", "") or "")
            if req_model or sp_name.startswith("llm."):
                if req_model:
                    model_id = req_model
                usage: dict[str, int] | None = None
                in_tok = attrs.get("gen_ai.usage.input_tokens")
                out_tok = attrs.get("gen_ai.usage.output_tokens")
                if in_tok is not None or out_tok is not None:
                    usage = {
                        "prompt_tokens": int(str(in_tok or 0)),
                        "completion_tokens": int(str(out_tok or 0)),
                    }
                output_text = str(attrs.get("gen_ai.completion", "") or "")
                steps.append(
                    CassetteStep(
                        step=len(steps) + 1,
                        request_digest="",
                        request_preview=str(attrs.get("gen_ai.prompt", sp_name))[:160],
                        text_chunks=[output_text] if output_text else [],
                        usage=usage,
                    )
                )
            elif sp_name.startswith("tool.") or "tool.name" in attrs:
                t_name = str(attrs.get("tool.name") or sp_name.removeprefix("tool."))
                if not steps:
                    steps.append(CassetteStep(step=1, request_digest=""))
                target_step = steps[-1]
                tc_id = f"otlp_tc_{len(target_step.tool_calls) + 1}"
                target_step.tool_calls.append(
                    {"id": tc_id, "name": t_name, "arguments": {}}
                )
                success = attrs.get("tool.success", True)
                target_step.tool_results.append(
                    {
                        "name": t_name,
                        "status": "success" if success else "error",
                        "content": str(attrs.get("tool.output", "")),
                        "tool_call_id": tc_id,
                        "step": target_step.step,
                    }
                )

        return cls(
            model_id=model_id,
            provider_name="otlp",
            steps=steps,
            metadata={"source": "otlp"},
        )

    def to_events(self) -> list[AgentEvent]:
        """Convert recorded cassette steps into standard ``AgentEvent`` items.

        Allows trajectories recorded from external HTTP agents (via
        ``CassetteProxyServer``) or imported from OTLP traces to be asserted
        directly with ``assert_tool_called``, ``assert_max_cost_usd``, etc.
        """
        events: list[AgentEvent] = []
        for item in self.steps:
            text = "".join(item.text_chunks)
            if text or item.usage is not None or not item.tool_calls:
                events.append(
                    ModelResponseEvent(
                        content=text,
                        delta=False,
                        usage=dict(item.usage) if item.usage is not None else None,
                    )
                )
            results_by_id: dict[str, dict[str, object]] = {}
            results_by_name: dict[str, list[dict[str, object]]] = {}
            for tr in item.tool_results:
                tc_id = str(tr.get("tool_call_id", "") or "")
                if tc_id:
                    results_by_id[tc_id] = tr
                t_name = str(tr.get("name", "") or "")
                if t_name:
                    results_by_name.setdefault(t_name, []).append(tr)

            for idx, tc in enumerate(item.tool_calls, start=1):
                tc_id = str(tc.get("id") or f"cass_tc_{item.step}_{idx}")
                tc_name = str(tc.get("name", "") or "unknown")
                raw_args = tc.get("arguments")
                args: dict[str, Any] = (
                    dict(raw_args) if isinstance(raw_args, dict) else {}
                )
                matched = results_by_id.get(tc_id)
                if matched is None and tc_name in results_by_name:
                    bucket = results_by_name[tc_name]
                    if bucket:
                        matched = bucket.pop(0)
                status_raw = (
                    str(matched.get("status", "success"))
                    if matched is not None
                    else "success"
                )
                status = (
                    ToolResultStatus.ERROR
                    if status_raw.lower() == ToolResultStatus.ERROR.value
                    else ToolResultStatus.SUCCESS
                )
                content = str(matched.get("content", "")) if matched is not None else ""
                events.append(
                    ToolExecutionEvent(
                        tool_call=ToolCall(id=tc_id, name=tc_name, arguments=args),
                        result=ToolResult(
                            tool_call_id=tc_id,
                            status=status,
                            content=content,
                        ),
                    )
                )
            events.append(
                TurnEndEvent(
                    turn=item.step,
                    had_tool_calls=bool(item.tool_calls),
                )
            )
        return events


def _decode_otlp_attributes(raw_attrs: object) -> dict[str, object]:
    """Decode an OTLP ``attributes`` array into a flat Python dictionary."""
    result: dict[str, object] = {}
    if not isinstance(raw_attrs, list):
        return result
    for entry in raw_attrs:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("key", ""))
        val_obj = entry.get("value")
        if not key or not isinstance(val_obj, dict):
            continue
        if "stringValue" in val_obj:
            result[key] = str(val_obj["stringValue"])
        elif "intValue" in val_obj:
            result[key] = int(str(val_obj["intValue"]))
        elif "doubleValue" in val_obj:
            result[key] = float(str(val_obj["doubleValue"]))
        elif "boolValue" in val_obj:
            result[key] = bool(val_obj["boolValue"])
    return result


def _preview_messages(messages: list[AgentMessage]) -> str:
    """Return a sanitized one-line preview of the latest message."""
    if not messages:
        return ""
    last = messages[-1]
    return redact_secrets(" ".join(last.content.split()))[:160]


def _tool_names_from_provider(provider: Provider) -> list[str]:
    """Extract currently visible tool names on *provider* if bound."""
    if provider.tools is None:
        return []
    return [t.name for t in provider.tools.list_tools()]


class RecordingProvider(Provider):
    """Transparent Provider wrapper that records every streamed step to a cassette."""

    def __init__(
        self,
        inner: Provider,
        cassette: TrajectoryCassette | None = None,
        *,
        save_path: Path | None = None,
    ) -> None:
        super().__init__(model=inner.model)
        self._inner = inner
        self.tools = inner.tools
        self.cassette = cassette or TrajectoryCassette(
            model_id=inner.model.id,
            provider_name=inner.model.provider_name,
        )
        self._save_path = save_path

    async def stream(
        self,
        messages: list[AgentMessage],
    ) -> AsyncIterator[StreamEvent]:
        """Forward streaming from *inner* while recording step chunks and usage."""
        if self.tools is not None:
            self._inner.tools = self.tools

        step_num = len(self.cassette.steps) + 1
        digest = compute_request_digest(
            messages,
            _tool_names_from_provider(self),
        )
        recorded = CassetteStep(
            step=step_num,
            request_digest=digest,
            request_preview=_preview_messages(messages),
        )

        async for event in self._inner.stream(messages):
            if isinstance(event, TextStreamEvent):
                recorded.text_chunks.append(redact_secrets(event.text))
            elif isinstance(event, ToolCallStreamEvent):
                tc = event.tool_call
                recorded.tool_calls.append(
                    {
                        "id": tc.id,
                        "name": tc.name,
                        "arguments": tc.arguments,
                    }
                )
            elif isinstance(event, UsageStreamEvent):
                recorded.usage = {
                    "prompt_tokens": event.prompt_tokens,
                    "completion_tokens": event.completion_tokens,
                    "total_tokens": event.total_tokens,
                    "cached_tokens": event.cached_tokens,
                }
            yield event

        self.cassette.steps.append(recorded)
        if self._save_path is not None:
            self.cassette.save(self._save_path)

    def record_tool_result(
        self,
        tool_name: str,
        status: str,
        content: str,
        *,
        tool_call_id: str = "",
        step: int = 0,
    ) -> None:
        """Attach an observed tool execution outcome to the active cassette step."""
        if not self.cassette.steps:
            return
        target_step = self.cassette.steps[-1]
        if step > 0:
            for item in self.cassette.steps:
                if item.step == step:
                    target_step = item
                    break
        target_step.tool_results.append(
            {
                "name": tool_name,
                "tool_call_id": tool_call_id,
                "status": status,
                "content": redact_secrets(content),
            }
        )
        if self._save_path is not None:
            self.cassette.save(self._save_path)

    def attach_extensions(self, extensions: ExtensionAPI) -> None:
        """Subscribe to ExtensionAPI tool results to record them automatically."""

        async def _on_tool_result(event: ExtensionEvent) -> None:
            name = str(event.data.get("name", ""))
            success = bool(event.data.get("success", True))
            content = str(event.data.get("content", ""))
            status = (
                ToolResultStatus.SUCCESS.value
                if success
                else ToolResultStatus.ERROR.value
            )
            if name:
                self.record_tool_result(name, status, content)

        extensions.on(EVENT_ON_TOOL_RESULT, _on_tool_result)

    def format_messages(self, messages: list[AgentMessage]) -> list[dict[str, Any]]:
        """Delegate formatting to wrapped inner provider."""
        if self.tools is not None:
            self._inner.tools = self.tools
        return self._inner.format_messages(messages)


class ReplayProvider(Provider):
    """Offline deterministic Provider replaying a saved TrajectoryCassette.

    When *fork_at_step* (> 0) and *fork_provider* are supplied, steps prior to
    *fork_at_step* replay deterministically from cassette, and step
    ``>= fork_at_step`` routes live to *fork_provider* for counterfactual runs.
    """

    def __init__(
        self,
        cassette: TrajectoryCassette,
        *,
        strict: bool = False,
        fork_at_step: int = 0,
        fork_provider: Provider | None = None,
    ) -> None:
        base_model = (
            fork_provider.model
            if fork_at_step == 1 and fork_provider is not None
            else Model(
                id=cassette.model_id,
                provider_name=cassette.provider_name,
            )
        )
        super().__init__(model=base_model)
        self._cassette = cassette
        self._strict = strict
        self._fork_at_step = fork_at_step
        self._fork_provider = fork_provider
        self._cursor = 0

    @property
    def current_step(self) -> int:
        """Number of steps consumed so far."""
        return self._cursor

    async def stream(
        self,
        messages: list[AgentMessage],
    ) -> AsyncIterator[StreamEvent]:
        """Replay recorded step events or delegate after *fork_at_step*."""
        next_step = self._cursor + 1
        if (
            self._fork_at_step > 0
            and next_step >= self._fork_at_step
            and self._fork_provider is not None
        ):
            self._cursor = next_step
            self.model = self._fork_provider.model
            if self.tools is not None:
                self._fork_provider.tools = self.tools
            async for event in self._fork_provider.stream(messages):
                yield event
            return

        if self._cursor >= len(self._cassette.steps):
            raise ProviderError(
                f"Replay cassette exhausted at step {next_step} "
                f"(recorded {len(self._cassette.steps)} step(s))."
            )

        recorded = self._cassette.steps[self._cursor]
        if self._strict:
            digest = compute_request_digest(
                messages,
                _tool_names_from_provider(self),
            )
            if digest != recorded.request_digest:
                raise ProviderError(
                    f"Strict replay mismatch at step {next_step}: "
                    f"expected digest {recorded.request_digest[:12]}, "
                    f"got {digest[:12]} (preview={_preview_messages(messages)!r})."
                )

        self._cursor += 1
        for chunk in recorded.text_chunks:
            yield TextStreamEvent(text=chunk)
        for tc_raw in recorded.tool_calls:
            raw_args = tc_raw.get("arguments")
            args: dict[str, object] = (
                dict(raw_args) if isinstance(raw_args, dict) else {}
            )
            yield ToolCallStreamEvent(
                tool_call=ToolCall(
                    id=str(tc_raw.get("id", f"replay_tc_{next_step}")),
                    name=str(tc_raw.get("name", "")),
                    arguments=args,
                )
            )
        if recorded.usage is not None:
            yield UsageStreamEvent(
                prompt_tokens=int(recorded.usage.get("prompt_tokens", 0)),
                completion_tokens=int(recorded.usage.get("completion_tokens", 0)),
                total_tokens=int(recorded.usage.get("total_tokens", 0)),
                cached_tokens=int(recorded.usage.get("cached_tokens", 0)),
            )

    def format_messages(self, messages: list[AgentMessage]) -> list[dict[str, Any]]:
        """Delegate to fork_provider if forked, else return minimal wire dicts."""
        if (
            self._fork_at_step > 0
            and (self._cursor + 1) >= self._fork_at_step
            and self._fork_provider is not None
        ):
            if self.tools is not None:
                self._fork_provider.tools = self.tools
            return self._fork_provider.format_messages(messages)
        return [{"role": m.role.value, "content": m.content} for m in messages]


DEFAULT_STUB_TOOL_PATTERNS: tuple[str, ...] = (
    "tool_web_*",
    "tool_mcp_call",
    "mcp_*",
)


class StubToolRegistry(ToolRegistry):
    """ToolRegistry wrapper serving recorded stub outputs for external tools."""

    def __init__(
        self,
        inner: ToolRegistry,
        cassette: TrajectoryCassette,
        *,
        stub_patterns: tuple[str, ...] = DEFAULT_STUB_TOOL_PATTERNS,
    ) -> None:
        super().__init__()
        self._inner = inner
        self._stub_patterns = stub_patterns
        self._queues: dict[str, deque[dict[str, object]]] = {}
        for step in cassette.steps:
            for tr in step.tool_results:
                t_name = str(tr.get("name", ""))
                if t_name:
                    self._queues.setdefault(t_name, deque()).append(tr)

    def get(self, name: str) -> ToolSpec | None:
        """Look up tool spec from wrapped registry."""
        return self._inner.get(name)

    def __contains__(self, name: str) -> bool:
        """Check whether tool exists in wrapped registry."""
        return name in self._inner

    def list_tools(self) -> list[ToolSpec]:
        """Return visible tools from wrapped registry."""
        return self._inner.list_tools()

    def list_toolsets(self) -> dict[str, list[ToolSpec]]:
        """Return toolset groups from wrapped registry."""
        return self._inner.list_toolsets()

    def to_openai_tools(self) -> list[dict[str, object]]:
        """Delegate OpenAI schemas to wrapped registry."""
        return self._inner.to_openai_tools()

    def to_anthropic_tools(self) -> list[dict[str, object]]:
        """Delegate Anthropic schemas to wrapped registry."""
        return self._inner.to_anthropic_tools()

    async def call(self, name: str, /, **kwargs: object) -> ToolResult:
        """Serve stubbed output when *name* matches stub_patterns and has a record."""
        if any(fnmatch(name, pat) for pat in self._stub_patterns):
            q = self._queues.get(name)
            if q:
                rec = q.popleft()
                raw_status = str(rec.get("status", "success")).lower()
                status = (
                    ToolResultStatus.ERROR
                    if raw_status == "error"
                    else ToolResultStatus.SUCCESS
                )
                return ToolResult(
                    tool_call_id=str(rec.get("tool_call_id", "")),
                    status=status,
                    content=str(rec.get("content", "")),
                )
        return await self._inner.call(name, **kwargs)


@dataclass(frozen=True)
class ForkDiffSummary:
    """Comparison summary between a recorded cassette and a counterfactual fork run."""

    fork_at_step: int
    original_model: str
    forked_model: str
    original_steps: int
    forked_steps: int
    original_tools: list[str]
    forked_tools: list[str]
    first_divergent_step: int | None
    original_tokens: int
    forked_tokens: int
    original_cost_usd: float
    forked_cost_usd: float

    def to_dict(self) -> dict[str, object]:
        """Serialize diff summary to dict."""
        return {
            "fork_at_step": self.fork_at_step,
            "original_model": self.original_model,
            "forked_model": self.forked_model,
            "original_steps": self.original_steps,
            "forked_steps": self.forked_steps,
            "original_tools": list(self.original_tools),
            "forked_tools": list(self.forked_tools),
            "first_divergent_step": self.first_divergent_step,
            "original_tokens": self.original_tokens,
            "forked_tokens": self.forked_tokens,
            "original_cost_usd": self.original_cost_usd,
            "forked_cost_usd": self.forked_cost_usd,
        }


def build_fork_diff(
    cassette: TrajectoryCassette,
    forked_events: list[AgentEvent],
    *,
    fork_at_step: int,
    forked_model: str,
) -> ForkDiffSummary:
    """Compare recorded cassette trajectory against a forked live execution."""
    orig_tools: list[str] = []
    orig_prompt = 0
    orig_comp = 0
    orig_cached = 0
    for step in cassette.steps:
        for tc in step.tool_calls:
            orig_tools.append(str(tc.get("name", "")))
        if step.usage:
            orig_prompt += int(step.usage.get("prompt_tokens", 0))
            orig_comp += int(step.usage.get("completion_tokens", 0))
            orig_cached += int(step.usage.get("cached_tokens", 0))

    fork_tools: list[str] = []
    fork_prompt = 0
    fork_comp = 0
    fork_cached = 0
    fork_turns = 0
    for ev in forked_events:
        if isinstance(ev, ToolExecutionEvent):
            fork_tools.append(ev.tool_call.name)
        elif isinstance(ev, TurnEndEvent):
            fork_turns += 1
        elif isinstance(ev, ModelResponseEvent) and ev.usage:
            fork_prompt += int(ev.usage.get("prompt_tokens", 0))
            fork_comp += int(ev.usage.get("completion_tokens", 0))
            fork_cached += int(ev.usage.get("cached_tokens", 0))

    divergent: int | None = None
    max_len = max(len(orig_tools), len(fork_tools))
    for idx in range(max_len):
        o = orig_tools[idx] if idx < len(orig_tools) else None
        f = fork_tools[idx] if idx < len(fork_tools) else None
        if o != f:
            divergent = idx + 1
            break

    orig_cost = (
        estimate_cost_usd(
            cassette.model_id,
            {
                "prompt_tokens": orig_prompt,
                "completion_tokens": orig_comp,
                "cached_tokens": orig_cached,
            },
        )
        or 0.0
    )
    fork_cost = (
        estimate_cost_usd(
            forked_model or cassette.model_id,
            {
                "prompt_tokens": fork_prompt,
                "completion_tokens": fork_comp,
                "cached_tokens": fork_cached,
            },
        )
        or 0.0
    )
    return ForkDiffSummary(
        fork_at_step=fork_at_step,
        original_model=cassette.model_id,
        forked_model=forked_model or cassette.model_id,
        original_steps=len(cassette.steps),
        forked_steps=fork_turns,
        original_tools=orig_tools,
        forked_tools=fork_tools,
        first_divergent_step=divergent,
        original_tokens=orig_prompt + orig_comp,
        forked_tokens=fork_prompt + fork_comp,
        original_cost_usd=round(orig_cost, 6),
        forked_cost_usd=round(fork_cost, 6),
    )


def extract_forked_step_views(events: list[AgentEvent]) -> list[dict[str, object]]:
    """Group live/forked AgentEvent items into structured per-step summaries."""
    steps: list[dict[str, object]] = []
    cur_tools: list[dict[str, object]] = []
    cur_texts: list[str] = []
    cur_tokens = 0

    def _flush() -> None:
        nonlocal cur_tools, cur_texts, cur_tokens
        if not cur_tools and not cur_texts and cur_tokens == 0:
            return
        steps.append(
            {
                "step": len(steps) + 1,
                "tools": list(cur_tools),
                "response": "\n".join(cur_texts),
                "tokens": cur_tokens,
            }
        )
        cur_tools = []
        cur_texts = []
        cur_tokens = 0

    for ev in events:
        if isinstance(ev, ToolExecutionEvent):
            cur_tools.append(
                {
                    "name": ev.tool_call.name,
                    "arguments": dict(ev.tool_call.arguments),
                    "status": ev.result.status.value,
                    "content": ev.result.content,
                }
            )
        elif isinstance(ev, ModelResponseEvent) and not ev.delta:
            if ev.content:
                cur_texts.append(ev.content)
            if ev.usage:
                cur_tokens += int(ev.usage.get("prompt_tokens", 0)) + int(
                    ev.usage.get("completion_tokens", 0)
                )
        elif isinstance(ev, TurnEndEvent):
            _flush()

    _flush()
    return steps
