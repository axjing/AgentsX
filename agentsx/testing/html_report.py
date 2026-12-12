"""Standalone single-file interactive HTML trace, fork-diff, and gate reports."""

import html
import json

from agentsx.eval.models import EvalMatrixReport, EvalReport
from agentsx.protocol.events import AgentEvent
from agentsx.security.auditor import AuditReport
from agentsx.testing.cassette import (
    ForkDiffSummary,
    TrajectoryCassette,
    extract_forked_step_views,
)

_BASE_CSS = """
:root {
  color-scheme: light dark;
  --bg: #0f172a; --card: #1e293b; --fg: #e2e8f0; --muted: #94a3b8;
  --border: #334155; --ok: #22c55e; --bad: #ef4444; --warn: #eab308;
  --accent: #38bdf8; --code-bg: #0b1220;
}
@media (prefers-color-scheme: light) {
  :root {
    --bg: #f8fafc; --card: #ffffff; --fg: #0f172a; --muted: #64748b;
    --border: #cbd5e1; --ok: #16a34a; --bad: #dc2626; --warn: #ca8a04;
    --accent: #0284c7; --code-bg: #f1f5f9;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0; padding: 24px; background: var(--bg); color: var(--fg);
  font-family: ui-sans-serif, system-ui, -apple-system, sans-serif;
  line-height: 1.5;
}
.container { max-width: 1180px; margin: 0 auto; }
.header { display: flex; align-items: center; justify-content: space-between;
  gap: 12px; flex-wrap: wrap; margin-bottom: 20px;
  border-bottom: 1px solid var(--border); padding-bottom: 12px; }
.badge { padding: 4px 12px; border-radius: 999px; font-weight: 700; font-size: 12px; }
.badge.pass { background: rgba(34, 197, 94, 0.16); color: var(--ok); }
.badge.fail { background: rgba(239, 68, 68, 0.16); color: var(--bad); }
.badge.high { background: rgba(239, 68, 68, 0.16); color: var(--bad); }
.badge.medium { background: rgba(234, 179, 8, 0.16); color: var(--warn); }
.badge.low { background: rgba(56, 189, 248, 0.16); color: var(--accent); }
.badge.shared { background: rgba(148, 163, 184, 0.18); color: var(--muted); }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 12px; margin-bottom: 20px; }
.card { background: var(--card); border: 1px solid var(--border); border-radius: 10px;
  padding: 14px 16px; }
.card .label { font-size: 11px; color: var(--muted); text-transform: uppercase; }
.card .value { font-size: 20px; font-weight: 700; margin-top: 4px; }
.toolbar { display: flex; gap: 10px; flex-wrap: wrap; align-items: center;
  margin: 14px 0; }
.input { background: var(--card); color: var(--fg); border: 1px solid var(--border);
  border-radius: 8px; padding: 7px 12px; font-size: 13px; min-width: 240px; }
.btn { background: var(--card); color: var(--fg); border: 1px solid var(--border);
  border-radius: 8px; padding: 6px 12px; font-size: 12px; cursor: pointer; }
.btn.active { border-color: var(--accent); color: var(--accent); }
.split { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
@media (max-width: 820px) { .split { grid-template-columns: 1fr; } }
h2 { margin-top: 26px; font-size: 18px; }
table { width: 100%; border-collapse: collapse; background: var(--card);
  border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }
th, td { text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--border);
  font-size: 13px; vertical-align: top; }
th { color: var(--muted); font-weight: 600; }
details { background: var(--card); border: 1px solid var(--border); border-radius: 8px;
  padding: 10px 12px; margin-bottom: 10px; }
details.diverged { border-color: var(--bad); }
summary { cursor: pointer; font-weight: 600; font-size: 13px; }
pre { background: var(--code-bg); padding: 10px; border-radius: 6px; overflow-x: auto;
  white-space: pre-wrap; word-break: break-word; margin: 8px 0 0 0; }
code, pre { font-family: ui-monospace, SFMono-Regular, monospace; font-size: 12px; }
.hidden { display: none !important; }
"""

_TRACE_JS = """
function filterSteps(query) {
  const q = (query || "").toLowerCase().trim();
  document.querySelectorAll(".step-item").forEach((el) => {
    const text = (el.getAttribute("data-search") || "").toLowerCase();
    el.classList.toggle("hidden", Boolean(q && !text.includes(q)));
  });
}
function toggleAllDetails(open) {
  document.querySelectorAll("details.step-item").forEach((el) => { el.open = open; });
}
function toggleSharedPrefix(btn) {
  const hide = btn.getAttribute("data-hidden") !== "1";
  btn.setAttribute("data-hidden", hide ? "1" : "0");
  btn.textContent = hide ? "Show Shared Prefix" : "Hide Shared Prefix";
  document.querySelectorAll(".shared-step").forEach((el) => {
    el.classList.toggle("hidden", hide);
  });
}
function filterSeverity(sev, btn) {
  document.querySelectorAll(".sev-btn").forEach((b) => b.classList.remove("active"));
  btn.classList.add("active");
  document.querySelectorAll("tr.finding-row").forEach((row) => {
    const rowSev = row.getAttribute("data-sev") || "";
    row.classList.toggle("hidden", sev !== "all" && rowSev !== sev);
  });
}
function copyIgnoreSnippet(ruleId, btn) {
  const snippet = "# agentsx-audit: ignore " + ruleId;
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(snippet).catch(() => {});
  }
  const orig = btn.textContent;
  btn.textContent = "Copied!";
  setTimeout(() => { btn.textContent = orig; }, 1200);
}
"""


def _esc(val: object) -> str:
    return html.escape(str(val), quote=True)


def _safe_json_script(payload: object) -> str:
    """Serialize JSON safely for inline ``<script type='application/json'>``."""
    raw = json.dumps(payload, ensure_ascii=False)
    return (
        raw.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _wrap_html(title: str, body: str, *, payload: object = None) -> str:
    data_script = ""
    if payload is not None:
        data_script = (
            "<script id='agentsx-data' type='application/json'>"
            f"{_safe_json_script(payload)}</script>\n"
        )
    return (
        "<!DOCTYPE html>\n<html lang='en'>\n<head>\n<meta charset='utf-8'>\n"
        f"<title>{_esc(title)}</title>\n<style>{_BASE_CSS}</style>\n</head>\n"
        f"<body><div class='container'>{body}</div>\n"
        f"{data_script}<script>{_TRACE_JS}</script>\n</body>\n</html>\n"
    )


def _render_waterfall_svg(rows: list[tuple[str, int, int]]) -> str:
    """Render pure SVG horizontal token distribution bars per step."""
    if not rows:
        return ""
    max_tok = max((p + c for _, p, c in rows), default=1) or 1
    bar_w = 480
    row_h = 22
    svg_h = len(rows) * row_h + 12
    rects: list[str] = []
    for idx, (label, prompt_t, comp_t) in enumerate(rows):
        y = idx * row_h + 6
        p_w = max(2, int((prompt_t / max_tok) * bar_w)) if prompt_t > 0 else 0
        c_w = max(2, int((comp_t / max_tok) * bar_w)) if comp_t > 0 else 0
        rects.append(
            f"<text x='4' y='{y + 13}' fill='currentColor' font-size='11'>"
            f"{_esc(label)}</text>"
            f"<rect x='110' y='{y + 2}' width='{p_w}' height='14' rx='3' "
            "fill='#38bdf8'/>"
            f"<rect x='{110 + p_w}' y='{y + 2}' width='{c_w}' height='14' rx='3' "
            "fill='#22c55e'/>"
            f"<text x='{118 + p_w + c_w}' y='{y + 13}' fill='#94a3b8' font-size='11'>"
            f"{prompt_t + comp_t} tok</text>"
        )
    return (
        f"<svg viewBox='0 0 680 {svg_h}' width='100%' role='img' "
        f"aria-label='Token Waterfall'>{''.join(rects)}</svg>"
    )


def render_cassette_html(
    cassette: TrajectoryCassette,
    *,
    title: str = "AgentsX Trace Explorer",
) -> str:
    """Render an interactive single-file HTML viewer for a TrajectoryCassette."""
    total_tool_calls = sum(len(s.tool_calls) for s in cassette.steps)
    total_tokens = sum(
        int((s.usage or {}).get("prompt_tokens", 0))
        + int((s.usage or {}).get("completion_tokens", 0))
        for s in cassette.steps
    )
    cards = (
        f"<div class='grid'>"
        f"<div class='card'><div class='label'>Model</div>"
        f"<div class='value'>{_esc(cassette.model_id)}</div></div>"
        f"<div class='card'><div class='label'>Provider</div>"
        f"<div class='value'>{_esc(cassette.provider_name)}</div></div>"
        f"<div class='card'><div class='label'>Steps</div>"
        f"<div class='value'>{len(cassette.steps)}</div></div>"
        f"<div class='card'><div class='label'>Tool Calls</div>"
        f"<div class='value'>{total_tool_calls}</div></div>"
        f"<div class='card'><div class='label'>Total Tokens</div>"
        f"<div class='value'>{total_tokens}</div></div>"
        f"</div>"
    )
    wf_rows = [
        (
            f"Step {s.step}",
            int((s.usage or {}).get("prompt_tokens", 0)),
            int((s.usage or {}).get("completion_tokens", 0)),
        )
        for s in cassette.steps
    ]
    waterfall = (
        f"<div class='card'><strong>Token Waterfall</strong>"
        f"{_render_waterfall_svg(wf_rows)}</div>"
    )

    toolbar = (
        "<div class='toolbar'>"
        "<input class='input' type='search' "
        "placeholder='Filter step, tool, or text...' "
        "oninput='filterSteps(this.value)'>"
        "<button class='btn' onclick='toggleAllDetails(true)'>Expand All</button>"
        "<button class='btn' onclick='toggleAllDetails(false)'>Collapse All</button>"
        "</div>"
    )

    step_blocks: list[str] = []
    for s in cassette.steps:
        tool_names = ", ".join(str(tc.get("name", "")) for tc in s.tool_calls) or "-"
        text_body = "".join(s.text_chunks)
        search_blob = f"{s.step} {s.request_preview} {tool_names} {text_body[:200]}"
        detail_parts = [
            f"<div><strong>Prompt Preview:</strong> {_esc(s.request_preview)}</div>"
        ]
        if s.tool_calls:
            tc_json = json.dumps(s.tool_calls, indent=2, ensure_ascii=False)
            detail_parts.append(
                f"<div><strong>Tool Calls:</strong><pre>{_esc(tc_json)}</pre></div>"
            )
        if s.tool_results:
            tr_json = json.dumps(s.tool_results, indent=2, ensure_ascii=False)
            detail_parts.append(
                f"<div><strong>Tool Results:</strong><pre>{_esc(tr_json)}</pre></div>"
            )
        if text_body:
            detail_parts.append(
                "<div><strong>Assistant Output:</strong>"
                f"<pre>{_esc(text_body)}</pre></div>"
            )
        step_blocks.append(
            f"<details class='step-item' open data-search='{_esc(search_blob)}'>"
            f"<summary>Step {s.step} — tools: <code>{_esc(tool_names)}</code></summary>"
            f"{''.join(detail_parts)}</details>"
        )

    header = (
        f"<div class='header'><h1>{_esc(title)}</h1>"
        "<span class='badge pass'>OFFLINE TRACE</span></div>"
    )
    payload = {
        "model_id": cassette.model_id,
        "steps": [s.to_dict() for s in cassette.steps],
    }
    return _wrap_html(
        title,
        header + cards + waterfall + toolbar + "".join(step_blocks),
        payload=payload,
    )


def render_gate_html(
    *,
    passed: bool,
    audit_report: AuditReport,
    eval_report: EvalReport | None = None,
    matrix_report: EvalMatrixReport | None = None,
    baseline_delta: dict[str, object] | None = None,
) -> str:
    """Render unified security audit and eval regression gate as interactive HTML."""
    badge_cls = "pass" if passed else "fail"
    badge_txt = "PASSED" if passed else "FAILED"
    cards = [
        f"<div class='card'><div class='label'>Gate Status</div>"
        f"<div class='value'>{badge_txt}</div></div>",
        f"<div class='card'><div class='label'>Files Audited</div>"
        f"<div class='value'>{audit_report.scanned_files}</div></div>",
        f"<div class='card'><div class='label'>Security Findings</div>"
        f"<div class='value'>H:{audit_report.high_count} / "
        f"M:{audit_report.medium_count} "
        f"/ L:{audit_report.low_count}</div></div>",
    ]
    if eval_report is not None:
        cards.append(
            f"<div class='card'><div class='label'>Eval Pass Rate</div>"
            f"<div class='value'>{eval_report.passed_cases}/{eval_report.total_cases} "
            f"({eval_report.pass_rate * 100:.1f}%)</div></div>"
        )
        cards.append(
            f"<div class='card'><div class='label'>Tokens / Cost</div>"
            f"<div class='value'>{eval_report.total_tokens} / "
            f"${eval_report.total_cost_usd:.4f}</div></div>"
        )

    parts = [
        f"<div class='header'><h1>AgentsX CI Gate Report</h1>"
        f"<span class='badge {badge_cls}'>{badge_txt}</span></div>",
        f"<div class='grid'>{''.join(cards)}</div>",
    ]

    if audit_report.findings:
        sev_toolbar = (
            "<div class='toolbar'>"
            "<button class='btn sev-btn active' "
            "onclick=\"filterSeverity('all', this)\">All</button>"
            "<button class='btn sev-btn' "
            "onclick=\"filterSeverity('high', this)\">High</button>"
            "<button class='btn sev-btn' "
            "onclick=\"filterSeverity('medium', this)\">Medium</button>"
            "<button class='btn sev-btn' "
            "onclick=\"filterSeverity('low', this)\">Low</button>"
            "</div>"
        )
        rows = "".join(
            f"<tr class='finding-row' data-sev='{_esc(f.severity.value)}'>"
            f"<td><span class='badge {_esc(f.severity.value)}'>"
            f"{_esc(f.severity.value.upper())}</span></td>"
            f"<td><code>{_esc(f.rule_id)}</code></td>"
            f"<td><code>{_esc(f.file_path)}:{f.line}</code></td>"
            f"<td>{_esc(f.message)}</td>"
            f"<td><button class='btn' "
            f"onclick=\"copyIgnoreSnippet('{_esc(f.rule_id)}', this)\">"
            "Copy Ignore</button></td></tr>"
            for f in audit_report.findings
        )
        parts.append(
            "<h2>Security Findings</h2>" + sev_toolbar + "<table><thead><tr>"
            "<th>Severity</th><th>Rule</th><th>Location</th><th>Message</th>"
            f"<th>Action</th></tr></thead><tbody>{rows}</tbody></table>"
        )
    else:
        parts.append(
            "<h2>Security Audit</h2><div class='card'>Clean — 0 unresolved findings "
            f"(suppressed={audit_report.suppressed_count}).</div>"
        )

    if eval_report is not None and eval_report.results:
        eval_rows = "".join(
            f"<tr><td><code>{_esc(r.case_id)}</code></td>"
            f"<td><span class='badge {'pass' if r.passed else 'fail'}'>"
            f"{'PASS' if r.passed else 'FAIL'}</span></td>"
            f"<td>{r.latency_seconds:.2f}s</td>"
            f"<td>{r.prompt_tokens + r.completion_tokens}</td>"
            f"<td>{_esc(r.failure_reason or 'ok')}</td></tr>"
            for r in eval_report.results
        )
        parts.append(
            "<h2>Eval Regression Cases</h2><table><thead><tr>"
            "<th>Case</th><th>Result</th><th>Latency</th><th>Tokens</th>"
            f"<th>Details</th></tr></thead><tbody>{eval_rows}</tbody></table>"
        )

    if matrix_report is not None and matrix_report.rows:
        m_rows = "".join(
            f"<tr><td><code>{_esc(row.model_name)}</code></td>"
            f"<td>{row.report.passed_cases}/{row.report.total_cases}</td>"
            f"<td>{row.avg_latency_seconds:.2f}s</td>"
            f"<td>${row.report.total_cost_usd:.4f}</td></tr>"
            for row in matrix_report.rows
        )
        parts.append(
            "<h2>Multi-Model Matrix</h2><table><thead><tr>"
            "<th>Model</th><th>Pass</th><th>Avg Latency</th><th>Cost</th>"
            f"</tr></thead><tbody>{m_rows}</tbody></table>"
        )

    if baseline_delta is not None:
        b_rows = "".join(
            f"<tr><td><code>{_esc(k)}</code></td><td>{_esc(v)}</td></tr>"
            for k, v in baseline_delta.items()
        )
        parts.append(
            "<h2>Baseline Delta</h2><table><thead><tr>"
            f"<th>Metric</th><th>Value</th></tr></thead><tbody>{b_rows}</tbody></table>"
        )

    return _wrap_html("AgentsX CI Gate Report", "".join(parts))


def render_fork_diff_html(
    summary: ForkDiffSummary,
    cassette: TrajectoryCassette,
    *,
    forked_events: list[AgentEvent] | None = None,
) -> str:
    """Render interactive step-K side-by-side fork comparison as standalone HTML."""
    div_label = (
        f"Step {summary.first_divergent_step}"
        if summary.first_divergent_step is not None
        else "None"
    )
    forked_views = (
        extract_forked_step_views(forked_events) if forked_events is not None else []
    )

    cards = (
        f"<div class='grid'>"
        f"<div class='card'><div class='label'>Models</div>"
        f"<div class='value'>{_esc(summary.original_model)} -> "
        f"{_esc(summary.forked_model)}</div></div>"
        f"<div class='card'><div class='label'>Fork Step</div>"
        f"<div class='value'>{summary.fork_at_step}</div></div>"
        f"<div class='card'><div class='label'>First Divergence</div>"
        f"<div class='value'>{div_label}</div></div>"
        f"<div class='card'><div class='label'>Tokens</div>"
        f"<div class='value'>{summary.original_tokens} -> "
        f"{summary.forked_tokens}</div></div>"
        f"<div class='card'><div class='label'>Cost (USD)</div>"
        f"<div class='value'>${summary.original_cost_usd:.5f} -> "
        f"${summary.forked_cost_usd:.5f}</div></div>"
        f"</div>"
    )
    toolbar = (
        "<div class='toolbar'>"
        "<input class='input' type='search' placeholder='Search step or tool...' "
        "oninput='filterSteps(this.value)'>"
        "<button class='btn' onclick='toggleSharedPrefix(this)'>"
        "Hide Shared Prefix</button>"
        "<button class='btn' onclick='toggleAllDetails(true)'>Expand All</button>"
        "<button class='btn' onclick='toggleAllDetails(false)'>Collapse All</button>"
        "</div>"
    )

    max_steps = max(len(cassette.steps), len(forked_views), 1)
    step_cards: list[str] = []
    for idx in range(max_steps):
        step_no = idx + 1
        orig = cassette.steps[idx] if idx < len(cassette.steps) else None
        fork_step = forked_views[idx] if idx < len(forked_views) else None
        is_shared = summary.fork_at_step > 0 and step_no < summary.fork_at_step
        is_diverged = summary.first_divergent_step == step_no

        orig_tools = (
            ", ".join(str(tc.get("name", "")) for tc in orig.tool_calls)
            if orig and orig.tool_calls
            else "-"
        )
        fork_tools_list = (
            fork_step.get("tools", []) if isinstance(fork_step, dict) else []
        )
        fork_tools = (
            ", ".join(
                str(t.get("name", ""))
                for t in (fork_tools_list if isinstance(fork_tools_list, list) else [])
                if isinstance(t, dict)
            )
            or "-"
        )
        orig_text = "".join(orig.text_chunks) if orig else ""
        fork_text = str(fork_step.get("response", "")) if fork_step else ""

        cls_list = ["step-item"]
        if is_shared:
            cls_list.append("shared-step")
        if is_diverged:
            cls_list.append("diverged")
        badge = (
            "<span class='badge shared'>SHARED PREFIX</span>"
            if is_shared
            else (
                "<span class='badge fail'>DIVERGED</span>"
                if is_diverged
                else "<span class='badge pass'>FORKED BRANCH</span>"
            )
        )

        orig_json = (
            json.dumps(orig.tool_calls, indent=2, ensure_ascii=False)
            if orig and orig.tool_calls
            else ""
        )
        fork_json = (
            json.dumps(fork_tools_list, indent=2, ensure_ascii=False)
            if fork_tools_list
            else ""
        )

        split_body = (
            "<div class='split'>"
            "<div class='card'>"
            f"<strong>Original ({_esc(summary.original_model)})</strong>"
            f"<div>Tools: <code>{_esc(orig_tools)}</code></div>"
            + (f"<pre>{_esc(orig_json)}</pre>" if orig_json else "")
            + (f"<pre>{_esc(orig_text)}</pre>" if orig_text else "")
            + "</div>"
            f"<div class='card'><strong>Forked ({_esc(summary.forked_model)})</strong>"
            f"<div>Tools: <code>{_esc(fork_tools)}</code></div>"
            + (f"<pre>{_esc(fork_json)}</pre>" if fork_json else "")
            + (f"<pre>{_esc(fork_text)}</pre>" if fork_text else "")
            + "</div></div>"
        )
        search_txt = (
            f"{step_no} {orig_tools} {fork_tools} {orig_text[:100]} {fork_text[:100]}"
        )
        cls_attr = " ".join(cls_list)
        step_cards.append(
            f"<details class='{cls_attr}' open data-search='{_esc(search_txt)}'>"
            f"<summary>Step {step_no} {badge} — "
            f"<code>{_esc(orig_tools)}</code> vs "
            f"<code>{_esc(fork_tools)}</code></summary>"
            f"{split_body}</details>"
        )

    header = (
        "<div class='header'><h1>AgentsX Replay / Fork Diff</h1>"
        "<span class='badge pass'>COUNTERFACTUAL</span></div>"
    )
    return _wrap_html(
        "AgentsX Replay / Fork Diff",
        header + cards + toolbar + "".join(step_cards),
        payload={"summary": summary.to_dict(), "forked_steps": forked_views},
    )
