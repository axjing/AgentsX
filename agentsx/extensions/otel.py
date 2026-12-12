"""Zero-dependency OpenTelemetry (OTLP JSON) trace exporter extension."""

import json
import secrets
import time
from pathlib import Path

import httpx

from agentsx.config import get_settings
from agentsx.extensions.api import (
    EVENT_ON_ERROR,
    EVENT_ON_MODEL_REQUEST,
    EVENT_ON_MODEL_RESPONSE,
    EVENT_ON_TOOL_CALL,
    EVENT_ON_TOOL_RESULT,
    EVENT_SESSION_END,
    EVENT_SESSION_START,
    ExtensionAPI,
    ExtensionEvent,
)


def _otlp_attr(key: str, value: object) -> dict[str, object]:
    """Encode a key/value pair into OTLP AnyValue dictionary format."""
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": str(value)}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": str(value)}}


class OTelTraceExtension:
    """Builds W3C/OTLP spans from AgentsX runtime lifecycle events.

    Always persists standard OTLP/JSON traces locally under
    ``<trace_dir>/<session>.otlp.json`` and optionally forwards them via HTTP
    POST when ``endpoint`` or ``AGENTSX_OTLP_ENDPOINT`` is configured.
    """

    def __init__(
        self,
        *,
        endpoint: str = "",
        trace_dir: Path | None = None,
        service_name: str = "agentsx",
        http_timeout: float = 5.0,
    ) -> None:
        settings = get_settings()
        self._endpoint = endpoint or settings.otlp_endpoint
        self._trace_dir = trace_dir or Path(".agentsx/traces")
        self._service_name = service_name
        self._http_timeout = http_timeout

        self._trace_id = secrets.token_hex(16)
        self._root_span_id = secrets.token_hex(8)
        self._session_id = "default"
        self._session_start_ns = time.time_ns()
        self._open_model_span: tuple[str, int, str] | None = None
        self._open_tool_spans: list[tuple[str, int, str]] = []
        self._completed_spans: list[dict[str, object]] = []
        self._last_saved_path: Path | None = None

    @property
    def trace_id(self) -> str:
        """Current W3C 16-byte trace ID (32 lowercase hex characters)."""
        return self._trace_id

    @property
    def spans(self) -> list[dict[str, object]]:
        """Completed OTLP span objects captured so far."""
        return list(self._completed_spans)

    @property
    def last_saved_path(self) -> Path | None:
        """Filesystem path of the last flushed ``.otlp.json`` file."""
        return self._last_saved_path

    def attach(self, extensions: ExtensionAPI) -> None:
        """Subscribe to lifecycle hooks on *extensions*."""
        extensions.on(EVENT_SESSION_START, self._on_session_start)
        extensions.on(EVENT_ON_MODEL_REQUEST, self._on_model_request)
        extensions.on(EVENT_ON_MODEL_RESPONSE, self._on_model_response)
        extensions.on(EVENT_ON_TOOL_CALL, self._on_tool_call)
        extensions.on(EVENT_ON_TOOL_RESULT, self._on_tool_result)
        extensions.on(EVENT_ON_ERROR, self._on_error)
        extensions.on(EVENT_SESSION_END, self._on_session_end)

    def build_otlp_payload(self) -> dict[str, object]:
        """Serialize collected spans into standard OTLP JSON ExportTrace payload."""
        return {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [_otlp_attr("service.name", self._service_name)]
                    },
                    "scopeSpans": [
                        {
                            "scope": {"name": "agentsx.extensions.otel"},
                            "spans": list(self._completed_spans),
                        }
                    ],
                }
            ]
        }

    async def flush(self) -> Path:
        """Write trace JSON to disk and optionally send to OTLP HTTP endpoint."""
        self._trace_dir.mkdir(parents=True, exist_ok=True)
        out_path = self._trace_dir / f"{self._session_id}.otlp.json"
        payload = self.build_otlp_payload()
        out_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        self._last_saved_path = out_path

        if self._endpoint:
            async with httpx.AsyncClient(timeout=self._http_timeout) as client:
                await client.post(self._endpoint, json=payload)
        return out_path

    async def _on_session_start(self, event: ExtensionEvent) -> None:
        raw_sid = str(event.data.get("session_id") or "default")
        safe_sid = "".join(c if (c.isalnum() or c in "-_") else "_" for c in raw_sid)
        self._session_id = safe_sid or "default"
        self._trace_id = secrets.token_hex(16)
        self._root_span_id = secrets.token_hex(8)
        self._session_start_ns = time.time_ns()
        self._completed_spans.clear()

    async def _on_model_request(self, event: ExtensionEvent) -> None:
        model_id = str(event.data.get("model") or "unknown")
        self._open_model_span = (secrets.token_hex(8), time.time_ns(), model_id)

    async def _on_model_response(self, event: ExtensionEvent) -> None:
        now_ns = time.time_ns()
        if self._open_model_span is not None:
            span_id, start_ns, model_id = self._open_model_span
            self._open_model_span = None
        else:
            span_id = secrets.token_hex(8)
            start_ns = now_ns
            model_id = str(event.data.get("model") or "unknown")

        attrs = [
            _otlp_attr("gen_ai.system", "agentsx"),
            _otlp_attr("gen_ai.request.model", model_id),
        ]
        if "prompt_tokens" in event.data:
            attrs.append(
                _otlp_attr("gen_ai.usage.input_tokens", event.data["prompt_tokens"])
            )
        if "completion_tokens" in event.data:
            attrs.append(
                _otlp_attr(
                    "gen_ai.usage.output_tokens",
                    event.data["completion_tokens"],
                )
            )
        self._completed_spans.append(
            self._make_span(
                span_id=span_id,
                parent_span_id=self._root_span_id,
                name=f"llm.chat {model_id}",
                start_ns=start_ns,
                end_ns=now_ns,
                attributes=attrs,
            )
        )

    async def _on_tool_call(self, event: ExtensionEvent) -> None:
        tool_name = str(event.data.get("name") or "tool")
        self._open_tool_spans.append((secrets.token_hex(8), time.time_ns(), tool_name))

    async def _on_tool_result(self, event: ExtensionEvent) -> None:
        now_ns = time.time_ns()
        tool_name = str(event.data.get("name") or "tool")
        if self._open_tool_spans:
            span_id, start_ns, recorded_name = self._open_tool_spans.pop()
            tool_name = recorded_name or tool_name
        else:
            span_id = secrets.token_hex(8)
            start_ns = now_ns

        success = bool(event.data.get("success", True))
        self._completed_spans.append(
            self._make_span(
                span_id=span_id,
                parent_span_id=self._root_span_id,
                name=f"tool.{tool_name}",
                start_ns=start_ns,
                end_ns=now_ns,
                attributes=[
                    _otlp_attr("tool.name", tool_name),
                    _otlp_attr("tool.success", success),
                ],
                status_code=1 if success else 2,
            )
        )

    async def _on_error(self, event: ExtensionEvent) -> None:
        now_ns = time.time_ns()
        msg = str(event.data.get("error") or event.data.get("message") or "error")
        self._completed_spans.append(
            self._make_span(
                span_id=secrets.token_hex(8),
                parent_span_id=self._root_span_id,
                name="agent.error",
                start_ns=now_ns,
                end_ns=now_ns,
                attributes=[_otlp_attr("error.message", msg[:300])],
                status_code=2,
            )
        )

    async def _on_session_end(self, event: ExtensionEvent) -> None:
        now_ns = time.time_ns()
        self._completed_spans.append(
            self._make_span(
                span_id=self._root_span_id,
                parent_span_id="",
                name="agentsx.session",
                start_ns=self._session_start_ns,
                end_ns=now_ns,
                attributes=[_otlp_attr("session.id", self._session_id)],
            )
        )
        await self.flush()

    def _make_span(
        self,
        *,
        span_id: str,
        parent_span_id: str,
        name: str,
        start_ns: int,
        end_ns: int,
        attributes: list[dict[str, object]],
        status_code: int = 1,
    ) -> dict[str, object]:
        span: dict[str, object] = {
            "traceId": self._trace_id,
            "spanId": span_id,
            "name": name,
            "kind": 1,
            "startTimeUnixNano": str(start_ns),
            "endTimeUnixNano": str(max(end_ns, start_ns)),
            "attributes": attributes,
            "status": {"code": status_code},
        }
        if parent_span_id:
            span["parentSpanId"] = parent_span_id
        return span
