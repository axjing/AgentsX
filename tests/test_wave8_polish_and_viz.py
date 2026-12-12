"""Tests for Wave 8 fixes and visualization: proxy, perms, stubs, HTML, view."""

import asyncio
import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from agentsx.cli.main import app as cli_app
from agentsx.eval import EvalRunner, load_eval_suite
from agentsx.protocol.events import (
    AgentEvent,
    ModelResponseEvent,
    ToolExecutionEvent,
    TurnEndEvent,
)
from agentsx.protocol.messages import ToolCall, ToolResult, ToolResultStatus
from agentsx.security.auditor import (
    AuditFinding,
    AuditReport,
    AuditSeverity,
    SecurityAuditor,
)
from agentsx.testing import (
    CassetteProxyServer,
    CassetteStep,
    ForkDiffSummary,
    TrajectoryCassette,
    discover_workspace_artifacts,
    load_view_html,
    render_cassette_html,
    render_fork_diff_html,
    render_gate_html,
)
from agentsx.testing.viewer import make_view_handler


@pytest.mark.asyncio
async def test_proxy_v1_dedup_chunked_and_responses_api(tmp_path: Path) -> None:
    """Proxy strips duplicate /v1 prefix, decodes chunked body, records /responses."""
    seen_paths: list[str] = []

    async def _mock_upstream(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        raw_head = await reader.readuntil(b"\r\n\r\n")
        head_str = raw_head.decode("latin-1")
        path = head_str.split("\r\n")[0].split(" ")[1]
        seen_paths.append(path)
        c_len = 0
        for line in head_str.split("\r\n")[1:]:
            if line.lower().startswith("content-length:"):
                c_len = int(line.split(":", 1)[1].strip())
        if c_len:
            await reader.readexactly(c_len)

        if path.endswith("/responses") and len(seen_paths) == 2:
            sse = (
                b'data: {"type":"response.output_text.delta","delta":"Resp "}\n\n'
                b'data: {"type":"response.output_item.added","item":{"id":"fc_1",'
                b'"call_id":"call_r1","type":"function_call","name":"tool_file_read"}}\n\n'
                b'data: {"type":"response.function_call_arguments.delta",'
                b'"item_id":"fc_1","delta":"{\\"path\\":\\"app.py\\"}"}\n\n'
                b'data: {"type":"response.completed","response":{"usage":'
                b'{"input_tokens":18,"output_tokens":7}}}\n\n'
            )
            hdr = (
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                b"Connection: close\r\n\r\n"
            )
            writer.write(hdr + sse)
        elif path.endswith("/responses"):
            body = json.dumps(
                {
                    "output": [
                        {
                            "type": "message",
                            "content": [{"type": "output_text", "text": "Done JSON"}],
                        },
                        {
                            "type": "function_call",
                            "call_id": "call_r2",
                            "name": "tool_grep",
                            "arguments": '{"pattern":"foo"}',
                        },
                    ],
                    "usage": {"input_tokens": 11, "output_tokens": 4},
                }
            ).encode("utf-8")
            hdr = (
                f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
            ).encode("latin-1")
            writer.write(hdr + body)
        else:
            body = json.dumps(
                {
                    "choices": [{"message": {"content": "chunked-ok"}}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                }
            ).encode("utf-8")
            hdr = (
                f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
            ).encode("latin-1")
            writer.write(hdr + body)
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    upstream_srv = await asyncio.start_server(_mock_upstream, "127.0.0.1", 0)
    upstream_port = int(upstream_srv.sockets[0].getsockname()[1])
    cass_path = tmp_path / "responses_cass.json"

    try:
        # Trailing /v1 in upstream + /v1/... path must NOT produce /v1/v1
        async with CassetteProxyServer(
            f"http://127.0.0.1:{upstream_port}/v1",
            cass_path,
        ) as proxy:
            async with httpx.AsyncClient() as client:
                r1 = await client.post(
                    f"{proxy.url}/v1/responses",
                    json={"model": "gpt-4o-mini", "input": "read app.py"},
                )
                assert r1.status_code == 200

                r2 = await client.post(
                    f"{proxy.url}/v1/responses",
                    json={
                        "model": "gpt-4o-mini",
                        "stream": True,
                        "input": "stream app",
                    },
                )
                assert r2.status_code == 200

            # Also verify raw chunked request body decoding over TCP
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
            payload = (
                b'{"model":"gpt-4o-mini","messages":'
                b'[{"role":"user","content":"chunk"}]}'
            )
            chunk_hex = f"{len(payload):x}".encode("ascii")
            raw_req = (
                b"POST /v1/chat/completions HTTP/1.1\r\n"
                b"Host: 127.0.0.1\r\n"
                b"Content-Type: application/json\r\n"
                b"Transfer-Encoding: chunked\r\n\r\n"
                + chunk_hex
                + b"\r\n"
                + payload
                + b"\r\n0\r\n\r\n"
            )
            writer.write(raw_req)
            await writer.drain()
            raw_resp = await reader.read()
            assert b"200 OK" in raw_resp
            writer.close()
            await writer.wait_closed()
    finally:
        upstream_srv.close()
        await upstream_srv.wait_closed()

    assert seen_paths == ["/v1/responses", "/v1/responses", "/v1/chat/completions"]
    loaded = TrajectoryCassette.load(cass_path)
    assert len(loaded.steps) == 3
    assert loaded.steps[0].tool_calls[0]["name"] == "tool_grep"
    assert loaded.steps[1].tool_calls[0]["name"] == "tool_file_read"
    assert "chunked-ok" in "".join(loaded.steps[2].text_chunks)


def test_auditor_frontmatter_wildcard_permission(tmp_path: Path) -> None:
    """Flags overly broad wildcard grants in SKILL.md YAML frontmatter."""
    bad = tmp_path / "skills" / "wide"
    bad.mkdir(parents=True)
    (bad / "SKILL.md").write_text(
        "---\nname: wide\nallowed-tools: Bash(*), tool_file_read\n---\n# Wide\n",
        encoding="utf-8",
    )
    report = SecurityAuditor().audit_path(bad / "SKILL.md")
    assert not report.passed(strict=True)
    assert any(f.rule_id == "AX-PERM-001" for f in report.findings)

    scoped = tmp_path / "skills" / "scoped"
    scoped.mkdir(parents=True)
    (scoped / "SKILL.md").write_text(
        "---\nname: scoped\nallowed-tools: tool_file_read, tool_file_glob\n---\n# Ok\n",
        encoding="utf-8",
    )
    assert SecurityAuditor().audit_path(scoped / "SKILL.md").passed(strict=True)


@pytest.mark.asyncio
async def test_eval_runner_respects_custom_stub_patterns(tmp_path: Path) -> None:
    """EvalCase.stub_patterns overrides default StubToolRegistry patterns cleanly."""
    cass_path = tmp_path / "cass.json"
    TrajectoryCassette(
        model_id="gpt-4o-mini",
        steps=[
            CassetteStep(
                step=1,
                request_digest="",
                tool_calls=[
                    {
                        "id": "call_b",
                        "name": "tool_bash",
                        "arguments": {"command": "echo real"},
                    }
                ],
                tool_results=[
                    {
                        "name": "tool_bash",
                        "status": "success",
                        "content": "stubbed-custom-output",
                        "tool_call_id": "call_b",
                        "step": 1,
                    }
                ],
            ),
            CassetteStep(
                step=2,
                request_digest="",
                text_chunks=["Completed via stub_patterns."],
            ),
        ],
    ).save(cass_path)

    suite_path = tmp_path / "suite.json"
    suite_path.write_text(
        json.dumps(
            {
                "cases": [
                    {
                        "id": "custom_stub_bash",
                        "prompt": "run bash",
                        "cassette": "cass.json",
                        "stub_tools": True,
                        "stub_patterns": ["tool_bash"],
                        "mode": "safe",
                        "expected_substrings": ["Completed via stub_patterns"],
                        "required_tools": ["tool_bash"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    cases = load_eval_suite(suite_path)
    assert cases[0].stub_patterns == ["tool_bash"]
    rep = await EvalRunner(default_workspace=tmp_path).run_suite(cases)
    assert rep.passed_cases == 1


def test_interactive_html_reports_and_xss_safety() -> None:
    """Interactive HTML renders waterfall, split fork steps, and escapes XSS safely."""
    xss_str = "</script><img src=x onerror=alert(1)>"
    cassette = TrajectoryCassette(
        model_id="gpt-4o",
        steps=[
            CassetteStep(
                step=1,
                request_digest="d1",
                request_preview=xss_str,
                tool_calls=[
                    {"id": "1", "name": "tool_file_read", "arguments": {"p": xss_str}}
                ],
                usage={"prompt_tokens": 50, "completion_tokens": 10},
            ),
            CassetteStep(
                step=2,
                request_digest="d2",
                text_chunks=[f"Original answer {xss_str}"],
                usage={"prompt_tokens": 60, "completion_tokens": 15},
            ),
        ],
    )
    cass_html = render_cassette_html(cassette)
    assert "Token Waterfall" in cass_html
    assert "\\u003c/script\\u003e" in cass_html
    assert "<img src=x" not in cass_html

    forked_events: list[AgentEvent] = [
        ToolExecutionEvent(
            tool_call=ToolCall(id="1", name="tool_file_read", arguments={"p": "ok"}),
            result=ToolResult(
                tool_call_id="1", status=ToolResultStatus.SUCCESS, content="ok"
            ),
        ),
        TurnEndEvent(turn=1, had_tool_calls=True),
        ToolExecutionEvent(
            tool_call=ToolCall(id="2", name="tool_file_edit", arguments={"p": "a.py"}),
            result=ToolResult(
                tool_call_id="2", status=ToolResultStatus.SUCCESS, content="edited"
            ),
        ),
        ModelResponseEvent(
            content="Forked updated response",
            delta=False,
            usage={"prompt_tokens": 70, "completion_tokens": 20},
        ),
        TurnEndEvent(turn=2, had_tool_calls=True),
    ]
    summary = ForkDiffSummary(
        fork_at_step=2,
        original_model="gpt-4o",
        forked_model="gpt-4o-mini",
        original_steps=2,
        forked_steps=2,
        original_tools=["tool_file_read"],
        forked_tools=["tool_file_read", "tool_file_edit"],
        first_divergent_step=2,
        original_tokens=135,
        forked_tokens=90,
        original_cost_usd=0.001,
        forked_cost_usd=0.0002,
    )
    fork_html = render_fork_diff_html(summary, cassette, forked_events=forked_events)
    assert "SHARED PREFIX" in fork_html
    assert "Forked updated response" in fork_html
    assert "DIVERGED" in fork_html

    gate_html = render_gate_html(
        passed=False,
        audit_report=AuditReport(
            target="repo",
            scanned_files=1,
            findings=[
                AuditFinding(
                    rule_id="AX-PERM-001",
                    severity=AuditSeverity.MEDIUM,
                    file_path="SKILL.md",
                    line=3,
                    message=xss_str,
                )
            ],
        ),
    )
    assert "Copy Ignore" in gate_html
    assert "&lt;img src=x" in gate_html


def test_viewer_discovery_hub_and_cli_commands(tmp_path: Path) -> None:
    """Viewer allows safe local artifact browsing, blocks traversal, and CLI works."""
    cass_dir = tmp_path / ".agentsx" / "cassettes"
    cass_dir.mkdir(parents=True)
    cass_file = cass_dir / "sample.json"
    TrajectoryCassette(
        model_id="gpt-4o-mini",
        steps=[
            CassetteStep(
                step=1,
                request_digest="",
                text_chunks=["Demo output"],
                usage={"prompt_tokens": 20, "completion_tokens": 5},
            )
        ],
    ).save(cass_file)
    secret_outside = tmp_path / "secret.txt"
    secret_outside.write_text("TOP_SECRET", encoding="utf-8")

    artifacts = discover_workspace_artifacts(tmp_path)
    assert len(artifacts) == 1
    title, hub_html = load_view_html(tmp_path)
    assert "Artifact Hub" in title
    assert ".agentsx/cassettes/sample.json" in hub_html

    allowed = {a.label: a.path for a in artifacts}
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_view_handler(tmp_path, allowed))
    port = int(srv.server_address[1])
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        r_idx = httpx.get(f"http://127.0.0.1:{port}/")
        assert r_idx.status_code == 200
        r_item = httpx.get(
            f"http://127.0.0.1:{port}/view?file=.agentsx/cassettes/sample.json"
        )
        assert r_item.status_code == 200
        assert "Demo output" in r_item.text
        r_trav = httpx.get(f"http://127.0.0.1:{port}/view?file=../../secret.txt")
        assert r_trav.status_code == 404
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2)

    runner = CliRunner()
    demo_dir = Path(__file__).resolve().parents[1] / "examples" / "quick_demo"
    demo_cass = demo_dir / ".agentsx" / "cassettes" / "demo_fix.json"

    # replay --diff prints Rich Trajectory Fork tree + side-by-side HTML
    diff_html_out = tmp_path / "fork.html"
    replay_res = runner.invoke(
        cli_app,
        [
            "replay",
            str(demo_cass),
            "--workspace",
            str(demo_dir),
            "--stub-tools",
            "--diff",
            "--html-out",
            str(diff_html_out),
            "--prompt",
            "Read SKILL.md and report verification steps.",
        ],
    )
    assert replay_res.exit_code == 0
    assert "Trajectory Fork" in replay_res.stdout
    assert diff_html_out.is_file()
    assert "tool_file_read" in diff_html_out.read_text(encoding="utf-8")

    # view command generates static explorer HTML
    view_out = tmp_path / "trace_view.html"
    view_res = runner.invoke(cli_app, ["view", str(demo_cass), "--out", str(view_out)])
    assert view_res.exit_code == 0
    assert view_out.is_file()
    assert "Token Waterfall" in view_out.read_text(encoding="utf-8")
