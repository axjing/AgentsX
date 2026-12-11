"""Deterministic VCR-style recording, secret redaction, and counterfactual replay."""

import hashlib
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agentsx.protocol.errors import ProviderError
from agentsx.protocol.events import (
    StreamEvent,
    TextStreamEvent,
    ToolCallStreamEvent,
    UsageStreamEvent,
)
from agentsx.protocol.messages import AgentMessage, ToolCall
from agentsx.provider.abc import Model, Provider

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

    def to_dict(self) -> dict[str, object]:
        """Serialize step to a JSON-compatible dict."""
        return {
            "step": self.step,
            "request_digest": self.request_digest,
            "request_preview": self.request_preview,
            "text_chunks": list(self.text_chunks),
            "tool_calls": list(self.tool_calls),
            "usage": dict(self.usage) if self.usage is not None else None,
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
