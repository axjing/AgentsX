"""Auto-detecting trajectory importers converting external logs to TrajectoryCassette.

Supports:
    - ``otlp``: OpenTelemetry OTLP ``.otlp.json`` trace files
    - ``antigravity``: Antigravity CLI ``transcript.jsonl`` conversation logs
    - ``jsonl``: Generic OpenAI / Anthropic / Pi / Codex message JSONL logs
"""

import json
from pathlib import Path

from agentsx.testing.cassette import (
    CassetteStep,
    TrajectoryCassette,
    redact_secrets,
)


def _extract_text_from_content(raw_content: object) -> str:
    """Flatten string or structured block content into sanitized text."""
    if isinstance(raw_content, str):
        return redact_secrets(raw_content)
    if isinstance(raw_content, list):
        parts: list[str] = []
        for item in raw_content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if "text" in item and item["text"]:
                    parts.append(str(item["text"]))
                elif "content" in item and isinstance(item["content"], str):
                    parts.append(item["content"])
        return redact_secrets("".join(parts))
    return ""


def _normalize_tool_call(raw_tc: dict[str, object], index: int) -> dict[str, object]:
    """Normalize OpenAI / Anthropic / Gemini / Pi tool-call objects."""
    fn = raw_tc.get("function")
    raw_fc = raw_tc.get("functionCall")
    if isinstance(fn, dict):
        name = str(fn.get("name", "") or "")
        raw_args = fn.get("arguments", {})
    elif isinstance(raw_fc, dict):
        name = str(raw_fc.get("name", "") or "")
        raw_args = raw_fc.get("args", {})
    else:
        name = str(raw_tc.get("name", "") or "")
        raw_args = raw_tc.get("arguments", raw_tc.get("input", raw_tc.get("args", {})))

    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            args = dict(parsed) if isinstance(parsed, dict) else {"raw": raw_args}
        except json.JSONDecodeError:
            args = {"raw": raw_args} if raw_args.strip() else {}
    elif isinstance(raw_args, dict):
        args = dict(raw_args)
    else:
        args = {}

    return {
        "id": str(raw_tc.get("id") or raw_tc.get("call_id") or f"imp_tc_{index}"),
        "name": name,
        "arguments": args,
    }


def _extract_tool_calls_from_item(item: dict[str, object]) -> list[dict[str, object]]:
    """Extract normalized tool calls from top-level fields or content blocks."""
    calls: list[dict[str, object]] = []
    for key in ("tool_calls", "toolCalls"):
        raw_list = item.get(key)
        if isinstance(raw_list, list):
            for idx, tc in enumerate(raw_list, start=1):
                if isinstance(tc, dict):
                    calls.append(_normalize_tool_call(tc, len(calls) + idx))

    for list_key in ("content", "parts"):
        blocks = item.get(list_key)
        if not isinstance(blocks, list):
            continue
        for blk in blocks:
            if not isinstance(blk, dict):
                continue
            blk_type = str(blk.get("type", "") or "").lower()
            if blk_type in ("tool_use", "tool_call") or "functionCall" in blk:
                calls.append(_normalize_tool_call(blk, len(calls) + 1))
    return calls


def _extract_usage(item: dict[str, object]) -> dict[str, int] | None:
    raw = item.get("usage") or item.get("usageMetadata")
    if not isinstance(raw, dict):
        return None
    prompt_tok = int(
        str(
            raw.get("prompt_tokens")
            or raw.get("input_tokens")
            or raw.get("promptTokenCount")
            or 0
        )
    )
    comp_tok = int(
        str(
            raw.get("completion_tokens")
            or raw.get("output_tokens")
            or raw.get("candidatesTokenCount")
            or 0
        )
    )
    if prompt_tok == 0 and comp_tok == 0:
        return None
    return {"prompt_tokens": prompt_tok, "completion_tokens": comp_tok}


def _parse_jsonl_records(lines: list[str]) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                records.append(obj)
        except json.JSONDecodeError:
            continue
    return records


def _detect_trace_format(path: Path, text: str) -> str:
    """Detect whether *text* is ``otlp``, ``antigravity``, or ``jsonl``."""
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            single = json.loads(stripped)
            if isinstance(single, dict) and "resourceSpans" in single:
                return "otlp"
        except json.JSONDecodeError:
            pass

    records = _parse_jsonl_records(text.splitlines())
    for rec in records[:25]:
        if any(
            k in rec
            for k in ("conversation_id", "invocation_id", "toolUseResult", "requestId")
        ):
            return "antigravity"
        rec_type = str(rec.get("type", "") or "").lower()
        if rec_type in ("assistant_turn", "model_response", "tool_execution"):
            return "antigravity"
    if "transcript" in path.name.lower() and records:
        return "antigravity"
    return "jsonl"


def _records_to_cassette(
    records: list[dict[str, object]],
    *,
    provider_name: str,
    source_tag: str,
) -> TrajectoryCassette:
    """Convert normalized message/event JSONL records into CassetteStep list."""
    steps: list[CassetteStep] = []
    model_id = "unknown"
    last_user_preview = ""

    for rec in records:
        # Unwrap nested {"type": "message", "message": {...}} envelopes (Pi/Antigravity)
        msg_obj = rec.get("message")
        body = dict(msg_obj) if isinstance(msg_obj, dict) else rec
        if body.get("model"):
            model_id = str(body["model"])
        elif rec.get("model"):
            model_id = str(rec["model"])

        role = str(body.get("role") or rec.get("role") or "").lower()
        rec_type = str(rec.get("type", "") or "").lower()

        if role == "user" or rec_type == "user":
            txt = _extract_text_from_content(body.get("content") or rec.get("content"))
            if txt:
                last_user_preview = " ".join(txt.split())[:160]
            continue

        if role == "tool" or rec_type in ("tool_result", "tool_execution"):
            if steps:
                res_txt = _extract_text_from_content(
                    body.get("content") or rec.get("output") or rec.get("content")
                )
                steps[-1].tool_results.append(
                    {
                        "name": str(body.get("name") or rec.get("tool_name") or "tool"),
                        "tool_call_id": str(
                            body.get("tool_call_id") or rec.get("tool_call_id") or ""
                        ),
                        "status": "error" if body.get("is_error") else "success",
                        "content": res_txt,
                    }
                )
            continue

        is_assistant = role in ("assistant", "model") or rec_type in (
            "assistant",
            "assistant_turn",
            "model_response",
        )
        if not is_assistant:
            continue

        text = _extract_text_from_content(
            body.get("content") or body.get("parts") or rec.get("text")
        )
        tool_calls = _extract_tool_calls_from_item(body)
        if not tool_calls and body is not rec:
            tool_calls = _extract_tool_calls_from_item(rec)
        usage = _extract_usage(body) or _extract_usage(rec)

        if text or tool_calls:
            steps.append(
                CassetteStep(
                    step=len(steps) + 1,
                    request_digest="",
                    request_preview=last_user_preview,
                    text_chunks=[text] if text else [],
                    tool_calls=tool_calls,
                    usage=usage,
                )
            )

    return TrajectoryCassette(
        model_id=model_id,
        provider_name=provider_name,
        steps=steps,
        metadata={"source": source_tag},
    )


def import_trajectory(
    source: Path,
    *,
    fmt: str = "auto",
) -> TrajectoryCassette:
    """Import an external trace or conversation log into a ``TrajectoryCassette``.

    Args:
        source: Path to ``.otlp.json``, Antigravity ``transcript.jsonl``, or JSONL.
        fmt: Format: ``"auto"``, ``"otlp"``, ``"antigravity"``, or ``"jsonl"``.
    """
    raw_text = source.read_text(encoding="utf-8")
    norm_fmt = fmt.strip().lower() or "auto"
    resolved_fmt = (
        _detect_trace_format(source, raw_text) if norm_fmt == "auto" else norm_fmt
    )

    if resolved_fmt == "otlp":
        payload = json.loads(raw_text)
        if not isinstance(payload, dict):
            raise ValueError(f"Expected OTLP JSON root object in {source}.")
        return TrajectoryCassette.from_otlp(payload)

    records = _parse_jsonl_records(raw_text.splitlines())
    if resolved_fmt == "antigravity":
        return _records_to_cassette(
            records,
            provider_name="antigravity",
            source_tag="antigravity",
        )
    if resolved_fmt in ("jsonl", "pi", "codex", "openai-jsonl"):
        return _records_to_cassette(
            records,
            provider_name="jsonl",
            source_tag=resolved_fmt,
        )
    raise ValueError(
        f"Unsupported import format '{fmt}'; expected auto, otlp, antigravity, jsonl."
    )


__all__ = ["import_trajectory"]
