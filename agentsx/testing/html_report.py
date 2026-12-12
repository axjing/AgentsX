"""Standalone single-file HTML report generator for CI gate and fork diffs."""

import html

from agentsx.eval.models import EvalMatrixReport, EvalReport
from agentsx.security.auditor import AuditReport
from agentsx.testing.cassette import ForkDiffSummary, TrajectoryCassette

_BASE_CSS = """
:root {
  color-scheme: light dark;
  --bg: #0f172a; --card: #1e293b; --fg: #e2e8f0; --muted: #94a3b8;
  --border: #334155; --ok: #22c55e; --bad: #ef4444; --warn: #eab308;
  --accent: #38bdf8;
}
@media (prefers-color-scheme: light) {
  :root {
    --bg: #f8fafc; --card: #ffffff; --fg: #0f172a; --muted: #64748b;
    --border: #cbd5e1; --ok: #16a34a; --bad: #dc2626; --warn: #ca8a04;
    --accent: #0284c7;
  }
}
* { box-sizing: border-box; }
body {
  margin: 0; padding: 24px; background: var(--bg); color: var(--fg);
  font-family: ui-sans-serif, system-ui, -apple-system, sans-serif;
  line-height: 1.5;
}
.container { max-width: 1080px; margin: 0 auto; }
.header { display: flex; align-items: center; justify-content: space-between;
  margin-bottom: 20px; border-bottom: 1px solid var(--border); padding-bottom: 12px; }
.badge { padding: 4px 12px; border-radius: 999px; font-weight: 700; font-size: 13px; }
.badge.pass { background: rgba(34, 197, 94, 0.16); color: var(--ok); }
.badge.fail { background: rgba(239, 68, 68, 0.16); color: var(--bad); }
.badge.high { background: rgba(239, 68, 68, 0.16); color: var(--bad); }
.badge.medium { background: rgba(234, 179, 8, 0.16); color: var(--warn); }
.badge.low { background: rgba(56, 189, 248, 0.16); color: var(--accent); }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 12px; margin-bottom: 20px; }
.card { background: var(--card); border: 1px solid var(--border); border-radius: 10px;
  padding: 14px 16px; }
.card .label { font-size: 12px; color: var(--muted); text-transform: uppercase; }
.card .value { font-size: 22px; font-weight: 700; margin-top: 4px; }
h2 { margin-top: 26px; font-size: 18px; }
table { width: 100%; border-collapse: collapse; background: var(--card);
  border: 1px solid var(--border); border-radius: 10px; overflow: hidden; }
th, td { text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--border);
  font-size: 13px; vertical-align: top; }
th { color: var(--muted); font-weight: 600; }
code, pre { font-family: ui-monospace, SFMono-Regular, monospace; font-size: 12px; }
"""


def _esc(val: object) -> str:
    return html.escape(str(val), quote=True)


def _wrap_html(title: str, body: str) -> str:
    return (
        "<!DOCTYPE html>\n<html lang='en'>\n<head>\n<meta charset='utf-8'>\n"
        f"<title>{_esc(title)}</title>\n<style>{_BASE_CSS}</style>\n</head>\n"
        f"<body><div class='container'>{body}</div></body>\n</html>\n"
    )


def render_gate_html(
    *,
    passed: bool,
    audit_report: AuditReport,
    eval_report: EvalReport | None = None,
    matrix_report: EvalMatrixReport | None = None,
    baseline_delta: dict[str, object] | None = None,
) -> str:
    """Render unified security audit and eval regression gate as standalone HTML."""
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
        rows = "".join(
            f"<tr><td><span class='badge {_esc(f.severity.value)}'>"
            f"{_esc(f.severity.value.upper())}</span></td>"
            f"<td><code>{_esc(f.rule_id)}</code></td>"
            f"<td><code>{_esc(f.file_path)}:{f.line}</code></td>"
            f"<td>{_esc(f.message)}</td></tr>"
            for f in audit_report.findings
        )
        parts.append(
            "<h2>Security Findings</h2><table><thead><tr>"
            "<th>Severity</th><th>Rule</th><th>Location</th><th>Message</th>"
            f"</tr></thead><tbody>{rows}</tbody></table>"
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
) -> str:
    """Render step-K replay / fork comparison and cassette steps as standalone HTML."""
    div_label = (
        f"Step {summary.first_divergent_step}"
        if summary.first_divergent_step is not None
        else "None"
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
        f"</div>"
    )
    step_rows = "".join(
        f"<tr><td>{s.step}</td><td>{_esc(s.request_preview)}</td>"
        "<td><code>"
        f"{_esc(', '.join(str(tc.get('name', '')) for tc in s.tool_calls) or '-')}"
        "</code></td>"
        f"<td>{_esc(''.join(s.text_chunks)[:200])}</td></tr>"
        for s in cassette.steps
    )
    steps_table = (
        "<h2>Recorded Cassette Steps</h2><table><thead><tr>"
        "<th>Step</th><th>Prompt Preview</th><th>Tool Calls</th><th>Response</th>"
        f"</tr></thead><tbody>{step_rows}</tbody></table>"
    )
    header = (
        "<div class='header'><h1>AgentsX Replay / Fork Diff</h1>"
        "<span class='badge pass'>TRAJECTORY</span></div>"
    )
    return _wrap_html("AgentsX Replay / Fork Diff", header + cards + steps_table)
