"""Read-only offline artifact loader and zero-dependency local HTTP viewer."""

import html
import json
import webbrowser
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from agentsx.security.auditor import AuditFinding, AuditReport, AuditSeverity
from agentsx.testing.cassette import TrajectoryCassette
from agentsx.testing.html_report import render_cassette_html, render_gate_html


@dataclass(frozen=True)
class DiscoveredViewArtifact:
    """Viewable local cassette, OTLP trace, or HTML report."""

    kind: str
    label: str
    path: Path
    size_bytes: int


def discover_workspace_artifacts(root: Path) -> list[DiscoveredViewArtifact]:
    """Locate viewable cassettes, OTLP traces, and HTML reports under *root*."""
    resolved = root.resolve()
    artifacts: list[DiscoveredViewArtifact] = []
    search_dirs: list[tuple[str, Path, tuple[str, ...]]] = [
        ("cassette", resolved / ".agentsx" / "cassettes", (".json",)),
        ("otlp", resolved / ".agentsx" / "traces", (".json",)),
        ("report", resolved / ".agentsx", (".html",)),
    ]
    for kind, folder, suffixes in search_dirs:
        if not folder.is_dir():
            continue
        for fp in sorted(folder.iterdir()):
            if fp.is_file() and fp.suffix.lower() in suffixes:
                if kind == "cassette" and fp.name == "audit-lock.json":
                    continue
                artifacts.append(
                    DiscoveredViewArtifact(
                        kind=kind,
                        label=fp.relative_to(resolved).as_posix(),
                        path=fp.resolve(),
                        size_bytes=fp.stat().st_size,
                    )
                )
    return artifacts


def _report_from_gate_json(data: dict[str, object]) -> AuditReport:
    """Reconstruct AuditReport cleanly from serialized ``agentsx gate --json`` data."""
    raw_audit = data.get("audit")
    audit_dict = raw_audit if isinstance(raw_audit, dict) else {}
    raw_findings = audit_dict.get("findings")
    findings: list[AuditFinding] = []
    if isinstance(raw_findings, list):
        for item in raw_findings:
            if not isinstance(item, dict):
                continue
            sev_str = str(item.get("severity", "medium")).lower()
            try:
                sev = AuditSeverity(sev_str)
            except ValueError:
                sev = AuditSeverity.MEDIUM
            findings.append(
                AuditFinding(
                    rule_id=str(item.get("rule_id", "")),
                    severity=sev,
                    file_path=str(item.get("file_path", "")),
                    line=int(str(item.get("line", 1) or 1)),
                    message=str(item.get("message", "")),
                )
            )
    raw_summary = audit_dict.get("summary")
    suppressed = (
        int(str(raw_summary.get("suppressed", 0) or 0))
        if isinstance(raw_summary, dict)
        else 0
    )
    return AuditReport(
        target=str(audit_dict.get("target", ".")),
        scanned_files=int(str(audit_dict.get("scanned_files", 0) or 0)),
        findings=findings,
        suppressed_count=suppressed,
    )


def _render_hub_index(root: Path, artifacts: list[DiscoveredViewArtifact]) -> str:
    """Render safe standalone read-only artifact navigation page."""
    rows = "".join(
        f"<tr><td><code>{html.escape(a.kind)}</code></td>"
        f"<td><a href='/view?file={quote(a.label)}'>{html.escape(a.label)}</a></td>"
        f"<td>{a.size_bytes} bytes</td></tr>"
        for a in artifacts
    )
    empty_row = "<tr><td colspan='3'>No .agentsx artifacts found yet.</td></tr>"
    return (
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
        "<title>AgentsX Local Artifact Hub</title>"
        "<style>body{font-family:system-ui,sans-serif;padding:24px;max-width:960px;"
        "margin:0 auto;background:#0f172a;color:#e2e8f0;}"
        "a{color:#38bdf8;text-decoration:none;}a:hover{text-decoration:underline;}"
        "table{width:100%;border-collapse:collapse;background:#1e293b;"
        "border-radius:10px;overflow:hidden;}"
        "th,td{padding:10px 14px;border-bottom:1px solid #334155;text-align:left;}"
        "</style></head><body><h1>AgentsX Local Artifact Hub</h1>"
        f"<p>Workspace: <code>{html.escape(str(root))}</code></p>"
        "<table><thead><tr><th>Type</th><th>Path</th><th>Size</th></tr></thead>"
        f"<tbody>{rows or empty_row}</tbody></table></body></html>"
    )


def load_view_html(target: Path) -> tuple[str, str]:
    """Render *target* (cassette, OTLP trace, gate JSON, HTML, or workspace dir)."""
    resolved = target.resolve()
    if resolved.is_dir():
        artifacts = discover_workspace_artifacts(resolved)
        return "AgentsX Local Artifact Hub", _render_hub_index(resolved, artifacts)

    if not resolved.is_file():
        raise FileNotFoundError(f"View target not found: {target}")

    if resolved.suffix.lower() in (".html", ".htm"):
        return resolved.name, resolved.read_text(encoding="utf-8")

    raw = json.loads(resolved.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Unsupported JSON structure in {target}")

    if "resourceSpans" in raw:
        cassette = TrajectoryCassette.from_otlp(raw)
        return f"OTLP Trace: {resolved.name}", render_cassette_html(
            cassette, title=f"OTLP Trace — {resolved.name}"
        )
    if "audit" in raw and "passed" in raw:
        report = _report_from_gate_json(raw)
        b_delta = (
            raw["baseline_delta"]
            if isinstance(raw.get("baseline_delta"), dict)
            else None
        )
        return f"Gate Report: {resolved.name}", render_gate_html(
            passed=bool(raw["passed"]),
            audit_report=report,
            baseline_delta=b_delta,
        )
    cassette = TrajectoryCassette.load(resolved)
    return f"Cassette: {resolved.name}", render_cassette_html(
        cassette, title=f"Cassette — {resolved.name}"
    )


def make_view_handler(
    root: Path,
    allowed: dict[str, Path],
) -> type[BaseHTTPRequestHandler]:
    """Build a strict allowlisted read-only HTTP request handler for *root*."""

    class _ViewHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                _, body = load_view_html(root)
                self._send_html(HTTPStatus.OK, body)
                return

            if parsed.path == "/view":
                params = parse_qs(parsed.query)
                rel = (params.get("file") or [""])[0]
                target_fp = allowed.get(rel)
                if target_fp is None or not target_fp.is_file():
                    self._send_html(HTTPStatus.NOT_FOUND, "<h1>404 Not Found</h1>")
                    return
                _, body = load_view_html(target_fp)
                self._send_html(HTTPStatus.OK, body)
                return

            self._send_html(HTTPStatus.NOT_FOUND, "<h1>404 Not Found</h1>")

        def _send_html(self, status: HTTPStatus, body: str) -> None:
            encoded = body.encode("utf-8")
            self.send_response(int(status))
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

    return _ViewHandler


def serve_view_hub(
    target: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = False,
) -> None:
    """Start an ephemeral read-only HTTP viewer server until interrupted."""
    resolved = target.resolve()
    artifacts = discover_workspace_artifacts(resolved)
    allowed = {a.label: a.path for a in artifacts}
    handler_cls = make_view_handler(resolved, allowed)
    server = ThreadingHTTPServer((host, port), handler_cls)
    actual_port = int(server.server_address[1])
    if open_browser:
        webbrowser.open(f"http://{host}:{actual_port}/")
    try:
        server.serve_forever()
    finally:
        server.server_close()
