"""Framework-agnostic local HTTP recording proxy for external AI agents."""

import asyncio
import hashlib
import json
from http import HTTPStatus
from pathlib import Path
from types import TracebackType

import httpx

from agentsx.testing.cassette import (
    CassetteStep,
    TrajectoryCassette,
    redact_secrets,
)


class CassetteProxyServer:
    """Zero-dependency HTTP reverse proxy capturing OpenAI/Anthropic traffic.

    Point any external agent (Claude Code, Codex CLI, OpenAI Agents SDK,
    LangGraph, PydanticAI) at ``http://127.0.0.1:<port>`` via
    ``OPENAI_BASE_URL`` or ``ANTHROPIC_BASE_URL`` to record full multi-step
    trajectories into a standard redacted ``TrajectoryCassette`` JSON file.
    """

    def __init__(
        self,
        upstream_url: str,
        save_path: Path,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        timeout: float = 120.0,
    ) -> None:
        self._upstream = upstream_url.rstrip("/")
        self._save_path = save_path
        self._host = host
        self._requested_port = port
        self._timeout = timeout
        self._server: asyncio.AbstractServer | None = None
        self._client: httpx.AsyncClient | None = None
        self._cassette = TrajectoryCassette(provider_name="proxy")
        self._bound_port = 0

    @property
    def port(self) -> int:
        """Listening TCP port once started."""
        return self._bound_port

    @property
    def url(self) -> str:
        """Base HTTP URL pointing at this proxy server."""
        return f"http://{self._host}:{self._bound_port}"

    @property
    def cassette(self) -> TrajectoryCassette:
        """Recorded TrajectoryCassette captured so far."""
        return self._cassette

    async def start(self) -> None:
        """Bind socket and begin forwarding requests."""
        self._client = httpx.AsyncClient(timeout=self._timeout)
        self._server = await asyncio.start_server(
            self._handle_connection,
            self._host,
            self._requested_port,
        )
        sockets = self._server.sockets
        if sockets:
            self._bound_port = int(sockets[0].getsockname()[1])

    async def stop(self) -> Path:
        """Shut down server, close HTTP client, and flush redacted cassette."""
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        return self._cassette.save(self._save_path)

    async def __aenter__(self) -> "CassetteProxyServer":
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        del exc_type, exc_val, exc_tb
        await self.stop()

    async def _handle_connection(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Handle a single HTTP/1.1 request and close cleanly."""
        try:
            raw_head = await reader.readuntil(b"\r\n\r\n")
        except (
            asyncio.IncompleteReadError,
            ConnectionError,
            asyncio.LimitOverrunError,
        ):
            writer.close()
            await writer.wait_closed()
            return

        head_text = raw_head.decode("latin-1")
        lines = head_text.split("\r\n")
        if not lines or not lines[0]:
            writer.close()
            await writer.wait_closed()
            return

        parts = lines[0].split(" ", 2)
        if len(parts) < 2:
            writer.close()
            await writer.wait_closed()
            return
        method, path = parts[0], parts[1]

        req_headers: dict[str, str] = {}
        content_length = 0
        for line in lines[1:]:
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            key = k.strip()
            val = v.strip()
            low = key.lower()
            if low in ("host", "content-length", "connection", "accept-encoding"):
                continue
            req_headers[key] = val
            if low == "content-length":
                content_length = int(val)

        # Preserve exact Content-Length read when body was present
        for line in lines[1:]:
            if line.lower().startswith("content-length:"):
                content_length = int(line.split(":", 1)[1].strip())
                break

        body = b""
        if content_length > 0:
            body = await reader.readexactly(content_length)

        await self._forward_and_record(method, path, req_headers, body, writer)

    async def _forward_and_record(
        self,
        method: str,
        path: str,
        headers: dict[str, str],
        body: bytes,
        writer: asyncio.StreamWriter,
    ) -> None:
        if self._client is None:
            writer.close()
            await writer.wait_closed()
            return

        target_url = f"{self._upstream}{path}"
        req_json = _safe_json_dict(body)
        is_chat = path.split("?")[0].endswith(("/chat/completions", "/messages"))
        is_stream = bool(req_json.get("stream")) if req_json is not None else False

        try:
            if is_stream:
                async with self._client.stream(
                    method,
                    target_url,
                    headers=headers,
                    content=body,
                ) as resp:
                    await self._write_response_head(
                        writer,
                        resp.status_code,
                        resp.headers,
                        content_length=None,
                    )
                    chunks: list[bytes] = []
                    async for raw_chunk in resp.aiter_bytes():
                        chunks.append(raw_chunk)
                        writer.write(raw_chunk)
                        await writer.drain()
                    resp_bytes = b"".join(chunks)
            else:
                resp = await self._client.request(
                    method,
                    target_url,
                    headers=headers,
                    content=body,
                )
                resp_bytes = resp.content
                await self._write_response_head(
                    writer,
                    resp.status_code,
                    resp.headers,
                    content_length=len(resp_bytes),
                )
                writer.write(resp_bytes)
                await writer.drain()

            if is_chat and resp.status_code < 400 and req_json is not None:
                self._record_exchange(path, req_json, resp_bytes, is_stream=is_stream)
        except httpx.HTTPError as exc:
            err_body = json.dumps({"error": str(exc)}).encode("utf-8")
            await self._write_response_head(
                writer,
                502,
                httpx.Headers({"Content-Type": "application/json"}),
                content_length=len(err_body),
            )
            writer.write(err_body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    @staticmethod
    async def _write_response_head(
        writer: asyncio.StreamWriter,
        status_code: int,
        headers: httpx.Headers,
        *,
        content_length: int | None,
    ) -> None:
        try:
            reason = HTTPStatus(status_code).phrase
        except ValueError:
            reason = "OK"
        head_lines = [f"HTTP/1.1 {status_code} {reason}"]
        for k, v in headers.multi_items():
            low = k.lower()
            if low in (
                "transfer-encoding",
                "content-encoding",
                "content-length",
                "connection",
            ):
                continue
            head_lines.append(f"{k}: {v}")
        if content_length is not None:
            head_lines.append(f"Content-Length: {content_length}")
        head_lines.append("Connection: close")
        writer.write(("\r\n".join(head_lines) + "\r\n\r\n").encode("latin-1"))
        await writer.drain()

    def _record_exchange(
        self,
        path: str,
        req_json: dict[str, object],
        resp_bytes: bytes,
        *,
        is_stream: bool,
    ) -> None:
        is_anthropic = path.split("?")[0].endswith("/messages")
        req_model = str(req_json.get("model", "") or self._cassette.model_id)
        if req_model and req_model != "unknown":
            self._cassette.model_id = req_model
        self._cassette.provider_name = "anthropic" if is_anthropic else "openai"

        digest = hashlib.sha256(
            json.dumps(
                req_json.get("messages", []), sort_keys=True, ensure_ascii=False
            ).encode("utf-8")
        ).hexdigest()
        preview = _extract_last_msg_preview(req_json.get("messages"))

        if is_stream:
            text, tool_calls, usage = (
                _parse_anthropic_sse(resp_bytes)
                if is_anthropic
                else _parse_openai_sse(resp_bytes)
            )
        else:
            resp_json = _safe_json_dict(resp_bytes) or {}
            text, tool_calls, usage = (
                _parse_anthropic_json(resp_json)
                if is_anthropic
                else _parse_openai_json(resp_json)
            )

        self._cassette.steps.append(
            CassetteStep(
                step=len(self._cassette.steps) + 1,
                request_digest=digest,
                request_preview=preview,
                text_chunks=[text] if text else [],
                tool_calls=tool_calls,
                usage=usage,
            )
        )
        self._cassette.save(self._save_path)


def _safe_json_dict(raw: bytes) -> dict[str, object] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _extract_last_msg_preview(raw_msgs: object) -> str:
    if not isinstance(raw_msgs, list) or not raw_msgs:
        return ""
    last = raw_msgs[-1]
    if isinstance(last, dict):
        content = last.get("content", "")
        if isinstance(content, list):
            texts = [
                str(b.get("text", ""))
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            ]
            content = " ".join(texts)
        return redact_secrets(" ".join(str(content).split()))[:160]
    return ""


def _safe_json_args(raw_args: object) -> dict[str, object]:
    if isinstance(raw_args, dict):
        return dict(raw_args)
    if isinstance(raw_args, str) and raw_args.strip():
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                return dict(parsed)
        except json.JSONDecodeError:
            return {"raw": raw_args}
    return {}


def _parse_openai_json(
    data: dict[str, object],
) -> tuple[str, list[dict[str, object]], dict[str, int] | None]:
    text = ""
    tool_calls: list[dict[str, object]] = []
    choices = data.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        msg = choices[0].get("message")
        if isinstance(msg, dict):
            text = str(msg.get("content") or "")
            raw_tcs = msg.get("tool_calls")
            if isinstance(raw_tcs, list):
                for idx, tc in enumerate(raw_tcs, start=1):
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function")
                    if isinstance(fn, dict):
                        tool_calls.append(
                            {
                                "id": str(tc.get("id") or f"proxy_tc_{idx}"),
                                "name": str(fn.get("name", "")),
                                "arguments": _safe_json_args(fn.get("arguments")),
                            }
                        )
    raw_usage = data.get("usage")
    usage: dict[str, int] | None = None
    if isinstance(raw_usage, dict):
        usage = {
            "prompt_tokens": int(raw_usage.get("prompt_tokens", 0) or 0),
            "completion_tokens": int(raw_usage.get("completion_tokens", 0) or 0),
        }
    return text, tool_calls, usage


def _parse_anthropic_json(
    data: dict[str, object],
) -> tuple[str, list[dict[str, object]], dict[str, int] | None]:
    texts: list[str] = []
    tool_calls: list[dict[str, object]] = []
    blocks = data.get("content")
    if isinstance(blocks, list):
        for idx, blk in enumerate(blocks, start=1):
            if not isinstance(blk, dict):
                continue
            b_type = blk.get("type")
            if b_type == "text":
                texts.append(str(blk.get("text", "")))
            elif b_type == "tool_use":
                tool_calls.append(
                    {
                        "id": str(blk.get("id") or f"proxy_tc_{idx}"),
                        "name": str(blk.get("name", "")),
                        "arguments": _safe_json_args(blk.get("input")),
                    }
                )
    raw_usage = data.get("usage")
    usage: dict[str, int] | None = None
    if isinstance(raw_usage, dict):
        usage = {
            "prompt_tokens": int(raw_usage.get("input_tokens", 0) or 0),
            "completion_tokens": int(raw_usage.get("output_tokens", 0) or 0),
        }
    return "".join(texts), tool_calls, usage


def _iter_sse_json_events(raw: bytes) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        payload = stripped[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
            if isinstance(obj, dict):
                events.append(obj)
        except json.JSONDecodeError:
            continue
    return events


def _parse_openai_sse(
    raw: bytes,
) -> tuple[str, list[dict[str, object]], dict[str, int] | None]:
    texts: list[str] = []
    tc_buf: dict[int, dict[str, object]] = {}
    usage: dict[str, int] | None = None

    for ev in _iter_sse_json_events(raw):
        raw_usage = ev.get("usage")
        if isinstance(raw_usage, dict):
            usage = {
                "prompt_tokens": int(raw_usage.get("prompt_tokens", 0) or 0),
                "completion_tokens": int(raw_usage.get("completion_tokens", 0) or 0),
            }
        choices = ev.get("choices")
        if not isinstance(choices, list) or not choices:
            continue
        first = choices[0]
        if not isinstance(first, dict):
            continue
        delta = first.get("delta")
        if not isinstance(delta, dict):
            continue
        if delta.get("content"):
            texts.append(str(delta["content"]))
        raw_tcs = delta.get("tool_calls")
        if isinstance(raw_tcs, list):
            for item in raw_tcs:
                if not isinstance(item, dict):
                    continue
                idx = int(item.get("index", 0) or 0)
                slot = tc_buf.setdefault(
                    idx, {"id": f"proxy_tc_{idx + 1}", "name": "", "args_parts": []}
                )
                if item.get("id"):
                    slot["id"] = str(item["id"])
                fn = item.get("function")
                if isinstance(fn, dict):
                    if fn.get("name"):
                        slot["name"] = str(fn["name"])
                    if fn.get("arguments"):
                        parts = slot["args_parts"]
                        if isinstance(parts, list):
                            parts.append(str(fn["arguments"]))

    tool_calls: list[dict[str, object]] = [
        {
            "id": str(slot["id"]),
            "name": str(slot["name"]),
            "arguments": _safe_json_args("".join(slot["args_parts"]))
            if isinstance(slot["args_parts"], list)
            else {},
        }
        for _, slot in sorted(tc_buf.items())
    ]
    return "".join(texts), tool_calls, usage


def _parse_anthropic_sse(
    raw: bytes,
) -> tuple[str, list[dict[str, object]], dict[str, int] | None]:
    texts: list[str] = []
    tc_buf: dict[int, dict[str, object]] = {}
    in_tokens = 0
    out_tokens = 0
    saw_usage = False

    for ev in _iter_sse_json_events(raw):
        ev_type = str(ev.get("type", ""))
        if ev_type == "message_start":
            msg = ev.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
                in_tokens += int(msg["usage"].get("input_tokens", 0) or 0)
                saw_usage = True
        elif ev_type == "message_delta":
            raw_ev_usage = ev.get("usage")
            if isinstance(raw_ev_usage, dict):
                out_tokens += int(str(raw_ev_usage.get("output_tokens", 0) or 0))
                saw_usage = True
        elif ev_type == "content_block_start":
            blk = ev.get("content_block")
            idx = int(str(ev.get("index", 0) or 0))
            if isinstance(blk, dict) and blk.get("type") == "tool_use":
                tc_buf[idx] = {
                    "id": str(blk.get("id") or f"proxy_tc_{idx + 1}"),
                    "name": str(blk.get("name", "")),
                    "args_parts": [],
                }
        elif ev_type == "content_block_delta":
            delta = ev.get("delta")
            idx = int(str(ev.get("index", 0) or 0))
            if not isinstance(delta, dict):
                continue
            if delta.get("type") == "text_delta" and delta.get("text"):
                texts.append(str(delta["text"]))
            elif delta.get("type") == "input_json_delta" and idx in tc_buf:
                parts = tc_buf[idx]["args_parts"]
                if isinstance(parts, list) and delta.get("partial_json"):
                    parts.append(str(delta["partial_json"]))

    tool_calls: list[dict[str, object]] = [
        {
            "id": str(slot["id"]),
            "name": str(slot["name"]),
            "arguments": _safe_json_args("".join(slot["args_parts"]))
            if isinstance(slot["args_parts"], list)
            else {},
        }
        for _, slot in sorted(tc_buf.items())
    ]
    usage = (
        {"prompt_tokens": in_tokens, "completion_tokens": out_tokens}
        if saw_usage
        else None
    )
    return "".join(texts), tool_calls, usage
