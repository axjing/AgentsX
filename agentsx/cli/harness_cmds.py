"""Harness CLI subcommands: eval, audit, record, replay, gate, proxy, view."""

import asyncio
import dataclasses
import json
import webbrowser
from pathlib import Path
from typing import Any

import typer
from rich.console import Console
from rich.table import Table
from rich.tree import Tree

from agentsx.config import get_settings
from agentsx.eval import EvalRunner, load_eval_suite
from agentsx.protocol.events import AgentEvent, ModelResponseEvent
from agentsx.provider import create_provider
from agentsx.runtime import AgentRuntime, RuntimeConfig, coerce_agent_mode
from agentsx.security.auditor import (
    AuditFinding,
    AuditReport,
    AuditSeverity,
    SecurityAuditor,
)
from agentsx.security.discovery import (
    discover_installed_agent_configs,
    extract_mcp_servers_map,
)
from agentsx.security.lockfile import (
    DEFAULT_LOCKFILE_REL,
    generate_lockfile,
    verify_lockfile,
)
from agentsx.testing.cassette import (
    ForkDiffSummary,
    RecordingProvider,
    ReplayProvider,
    StubToolRegistry,
    TrajectoryCassette,
    build_fork_diff,
    extract_forked_step_views,
)
from agentsx.testing.html_report import render_fork_diff_html, render_gate_html
from agentsx.testing.importers import import_trajectory
from agentsx.testing.proxy import CassetteProxyServer
from agentsx.testing.viewer import load_view_html, serve_view_hub
from agentsx.tools import ToolRegistry
from agentsx.tools.builtin import ALL_TOOLS
from agentsx.tools.builtin.mcp.mcp_client import MCPClient, MCPServerConfig


def _resolved_is_dir(target: Path) -> bool:
    """Return True when *target* resolves to an existing directory."""
    try:
        return target.resolve().is_dir()
    except OSError:
        return False


_INSPECTABLE_MCP_NAMES = frozenset(
    {
        "mcp.json",
        ".mcp.json",
        "mcp_config.json",
        "opencode.json",
        "opencode.jsonc",
        "openclaw.json",
    }
)


async def _inspect_mcp_files(
    mcp_files: list[Path],
    base_dir: Path,
) -> tuple[list[AuditFinding], dict[str, dict[str, object]]]:
    """Connect to configured MCP servers to inspect live tools/list schemas."""
    auditor = SecurityAuditor()
    findings: list[AuditFinding] = []
    discovered_tools: dict[str, dict[str, object]] = {}

    for mf in mcp_files:
        if mf.name not in _INSPECTABLE_MCP_NAMES or not mf.is_file():
            continue
        try:
            rel = mf.resolve().relative_to(base_dir.resolve()).as_posix()
        except ValueError:
            rel = mf.resolve().as_posix()
        try:
            content = mf.read_text(encoding="utf-8")
        except OSError:
            continue
        servers, parse_err = extract_mcp_servers_map(content, mf.name)
        if parse_err is not None or not servers:
            continue

        for name, cfg in servers.items():
            if not isinstance(cfg, dict):
                continue
            command = str(cfg.get("command", "") or "")
            url = str(cfg.get("url", "") or "")
            if not command and not url:
                continue
            raw_args = cfg.get("args")
            raw_env = cfg.get("env")
            raw_headers = cfg.get("headers")
            raw_to = cfg.get("timeout", 15.0)
            timeout_val = (
                float(raw_to) if isinstance(raw_to, (int, float, str)) else 15.0
            )
            server_cfg = MCPServerConfig(
                command=command,
                args=(
                    [str(a) for a in raw_args] if isinstance(raw_args, list) else None
                ),
                env=(
                    {str(k): str(v) for k, v in raw_env.items()}
                    if isinstance(raw_env, dict)
                    else None
                ),
                timeout=timeout_val,
                transport=str(
                    cfg.get("transport", "")
                    or ("http" if url and not command else "stdio")
                ),
                url=url,
                headers=(
                    {str(k): str(v) for k, v in raw_headers.items()}
                    if isinstance(raw_headers, dict)
                    else None
                ),
            )
            client = MCPClient(server_cfg)
            try:
                await client.connect()
                tools = await client.list_tools()
                findings.extend(
                    auditor.audit_mcp_tool_descriptions(name, tools, rel_path=rel)
                )
                for tool_def in tools:
                    t_name = str(tool_def.get("name", "") or "")
                    if t_name:
                        discovered_tools[f"{name}:{t_name}"] = tool_def
            except (OSError, ConnectionError, TimeoutError, ValueError) as exc:
                findings.append(
                    AuditFinding(
                        rule_id="AX-MCP-005",
                        severity=AuditSeverity.MEDIUM,
                        file_path=rel,
                        line=1,
                        message=(f"Unable to inspect live MCP server '{name}': {exc}"),
                        evidence=str(exc)[:100],
                        recommendation="Verify MCP server command/URL is reachable.",
                    )
                )
            finally:
                await client.disconnect()

    return findings, discovered_tools


def _run_security_audit(
    target_path: Path,
    *,
    installed: bool = False,
    clients: list[str] | None = None,
    changed_only: bool = False,
    base_ref: str = "",
    inspect_mcp: bool = False,
    lock: bool = False,
    verify_lock: bool = False,
) -> tuple[AuditReport, Path | None, dict[str, int]]:
    """Run SecurityAuditor plus installed discovery, live MCP, and lockfile checks."""
    auditor = SecurityAuditor()
    client_counts: dict[str, int] = {}
    if installed:
        installed_targets = discover_installed_agent_configs(
            project_dir=Path.cwd(),
            clients=clients,
        )
        for item in installed_targets:
            client_counts[item.client] = client_counts.get(item.client, 0) + 1
        target_paths = [t.path for t in installed_targets]
        report = auditor.audit_targets(
            target_paths,
            target_label="installed-clients",
            base_dir=Path.home(),
        )
        scan_root = Path.home()
        discovered_files = target_paths
    else:
        resolved = target_path.resolve()
        report = auditor.audit_path(
            resolved,
            changed_only=changed_only,
            base_ref=base_ref,
        )
        scan_root = resolved.parent if resolved.is_file() else resolved
        discovered_files = (
            [resolved] if resolved.is_file() else auditor.discover_files(resolved)
        )

    extra_findings = list(report.findings)
    mcp_tools: dict[str, dict[str, object]] | None = None
    if inspect_mcp:
        mcp_files = [fp for fp in discovered_files if fp.name in _INSPECTABLE_MCP_NAMES]
        mcp_findings, mcp_tools = asyncio.run(_inspect_mcp_files(mcp_files, scan_root))
        extra_findings.extend(mcp_findings)

    lock_saved_path: Path | None = None
    if not installed and _resolved_is_dir(target_path):
        lock_file = scan_root / DEFAULT_LOCKFILE_REL
        if lock:
            lock_saved_path = generate_lockfile(
                scan_root,
                discovered_files,
                mcp_tools=mcp_tools,
            ).save(lock_file)
        if verify_lock:
            extra_findings.extend(
                verify_lockfile(
                    scan_root,
                    discovered_files,
                    lock_file,
                    mcp_tools=mcp_tools,
                )
            )

    final_report = AuditReport(
        target=report.target,
        scanned_files=report.scanned_files,
        findings=extra_findings,
        suppressed_count=report.suppressed_count,
    )
    return final_report, lock_saved_path, client_counts


def _compare_gate_baseline(
    baseline_path: Path,
    audit_report: AuditReport,
    eval_pass_rate: float | None,
    eval_cost_usd: float,
    max_cost_delta_pct: float,
) -> tuple[bool, dict[str, object], list[str]]:
    """Compare current gate metrics against a saved baseline JSON report."""
    if not baseline_path.is_file():
        return (
            False,
            {"error": f"baseline not found: {baseline_path}"},
            [f"- Baseline error: file not found `{baseline_path}`"],
        )

    raw = json.loads(baseline_path.read_text(encoding="utf-8"))
    delta: dict[str, object] = {"baseline_path": str(baseline_path)}
    lines = ["", "### Baseline Regression Delta"]
    ok = True

    audit_section = raw.get("audit")
    if isinstance(audit_section, dict) and isinstance(
        audit_section.get("summary"), dict
    ):
        base_summary = audit_section["summary"]
        base_issues = int(base_summary.get("high", 0)) + int(
            base_summary.get("medium", 0)
        )
        curr_issues = audit_report.high_count + audit_report.medium_count
        findings_delta = curr_issues - base_issues
        delta["findings_delta"] = findings_delta
        lines.append(f"- Audit findings (high+med) delta: {findings_delta:+d}")
        if findings_delta > 0:
            ok = False

    eval_section = raw.get("eval") if "eval" in raw else raw
    if isinstance(eval_section, dict) and eval_pass_rate is not None:
        if "pass_rate" in eval_section:
            base_rate = float(eval_section.get("pass_rate", 0.0))
            rate_delta = round(eval_pass_rate - base_rate, 6)
            delta["pass_rate_delta"] = rate_delta
            lines.append(f"- Pass rate delta: {rate_delta * 100:+.1f}%")
            if rate_delta < -1e-6:
                ok = False
        if "total_cost_usd" in eval_section:
            base_cost = float(eval_section.get("total_cost_usd", 0.0) or 0.0)
            if base_cost > 0.0:
                cost_delta_pct = round(
                    ((eval_cost_usd - base_cost) / base_cost) * 100.0, 2
                )
            elif eval_cost_usd <= 0.0:
                cost_delta_pct = 0.0
            else:
                cost_delta_pct = 100.0
            delta["cost_delta_pct"] = cost_delta_pct
            lines.append(
                f"- Cost delta: {cost_delta_pct:+.2f}% "
                f"(limit <= {max_cost_delta_pct:.1f}%)"
            )
            if cost_delta_pct > max_cost_delta_pct:
                ok = False

    delta["passed"] = ok
    return ok, delta, lines


def _build_fork_tree(
    summary: ForkDiffSummary,
    cassette: TrajectoryCassette,
    events: list[AgentEvent],
) -> Tree:
    """Build a Rich Tree visualizing shared prefix vs counterfactual fork."""
    tree = Tree(
        f"[bold cyan]Trajectory Fork[/bold cyan] "
        f"({summary.original_model} vs {summary.forked_model})"
    )
    fork_views = extract_forked_step_views(events)
    fork_idx = summary.fork_at_step if summary.fork_at_step > 0 else 1

    for idx, step in enumerate(cassette.steps, start=1):
        if idx >= fork_idx:
            break
        tools = ", ".join(str(tc.get("name", "")) for tc in step.tool_calls) or "text"
        tree.add(f"[dim]Step {idx} (shared):[/dim] {tools}")

    orig_branch = tree.add(f"[yellow]Original ({summary.original_model})[/yellow]")
    for idx, step in enumerate(cassette.steps, start=1):
        if idx < fork_idx:
            continue
        tools = ", ".join(str(tc.get("name", "")) for tc in step.tool_calls) or "text"
        orig_branch.add(f"Step {idx}: {tools}")

    fork_branch = tree.add(f"[green]Forked ({summary.forked_model})[/green]")
    for f_step in fork_views:
        step_no = int(str(f_step.get("step", 0) or 0))
        if step_no < fork_idx:
            continue
        raw_tools = f_step.get("tools", [])
        tool_list = raw_tools if isinstance(raw_tools, list) else []
        t_names = (
            ", ".join(str(t.get("name", "")) for t in tool_list if isinstance(t, dict))
            or "text"
        )
        mark = (
            " [red]<-- DIVERGED[/red]"
            if summary.first_divergent_step == step_no
            else ""
        )
        fork_branch.add(f"Step {step_no}: {t_names}{mark}")

    return tree


def register_harness_commands(app: typer.Typer, console: Console) -> None:
    """Attach Harness, Eval, Audit, Replay, Gate, Proxy, and View CLI commands."""

    @app.command("eval", rich_help_panel="Behavioral Testing & CI Gate")
    def eval_suite_cmd(
        suite_file: Path = typer.Argument(  # noqa: B008
            ...,
            help="Path to JSON/JSONL eval suite file",
        ),
        workspace: str = typer.Option("", "--workspace", "-w"),
        model: str = typer.Option("", "--model", "-m"),
        models: str = typer.Option(
            "",
            "--models",
            help="Comma-separated list of models for side-by-side matrix evaluation",
        ),
        fail_on_error: bool = typer.Option(
            False,
            "--fail-on-error",
            help="Exit non-zero if any eval case fails",
        ),
        json_output: bool = typer.Option(
            False,
            "--json",
            help="Output machine-readable JSON evaluation report",
        ),
    ) -> None:
        """Run an offline/regression agent evaluation suite and print metrics."""
        if not suite_file.is_file():
            console.print(f"[red]Eval suite file not found: {suite_file}[/red]")
            raise typer.Exit(code=1)

        cases = load_eval_suite(suite_file)
        if not cases:
            console.print("[yellow]No evaluation cases found in suite.[/yellow]")
            return

        ws = Path(workspace).resolve() if workspace else None
        eval_runner = EvalRunner(default_workspace=ws, default_model=model)

        model_list = [m.strip() for m in models.split(",") if m.strip()]
        if model_list:
            matrix = asyncio.run(eval_runner.run_matrix(cases, model_list))
            any_failed = any(
                r.report.passed_cases < r.report.total_cases for r in matrix.rows
            )
            if json_output:
                print(  # noqa: T201
                    json.dumps(dataclasses.asdict(matrix), indent=2, ensure_ascii=False)
                )
                if fail_on_error and any_failed:
                    raise typer.Exit(code=1)
                return
            m_table = Table(title="AgentsX Multi-Model Evaluation Matrix")
            m_table.add_column("Model", style="cyan")
            m_table.add_column("Pass Rate", justify="right")
            m_table.add_column("Avg Latency", justify="right")
            m_table.add_column("Tokens", justify="right")
            m_table.add_column("Cost ($)", justify="right")
            m_table.add_column("Best")
            for row in matrix.rows:
                best_mark = (
                    "[green]★[/green]" if row.model_name == matrix.best_model else ""
                )
                m_table.add_row(
                    row.model_name,
                    f"{row.report.passed_cases}/{row.report.total_cases} "
                    f"({row.report.pass_rate * 100:.1f}%)",
                    f"{row.avg_latency_seconds:.2f}s",
                    str(row.report.total_tokens),
                    f"${row.report.total_cost_usd:.4f}",
                    best_mark,
                )
            console.print(m_table)
            if matrix.best_model:
                console.print(
                    f"Recommended best model: [green]{matrix.best_model}[/green]"
                )
            if fail_on_error and any_failed:
                raise typer.Exit(code=1)
            return

        report = asyncio.run(eval_runner.run_suite(cases))
        if json_output:
            print(  # noqa: T201
                json.dumps(dataclasses.asdict(report), indent=2, ensure_ascii=False)
            )
            if fail_on_error and report.passed_cases < report.total_cases:
                raise typer.Exit(code=1)
            return

        table = Table(title="AgentsX Evaluation Report")
        table.add_column("Case", style="cyan")
        table.add_column("Result")
        table.add_column("Latency", justify="right")
        table.add_column("Tokens", justify="right")
        table.add_column("Details")
        for res in report.results:
            status = "[green]PASS[/green]" if res.passed else "[red]FAIL[/red]"
            tokens = str(res.prompt_tokens + res.completion_tokens)
            detail = res.failure_reason or "ok"
            table.add_row(
                res.case_id, status, f"{res.latency_seconds:.2f}s", tokens, detail
            )
        console.print(table)
        console.print(
            f"Summary: {report.passed_cases}/{report.total_cases} passed "
            f"({report.pass_rate * 100:.1f}%), "
            f"latency={report.total_latency_seconds:.2f}s, "
            f"tokens={report.total_tokens}, cost=${report.total_cost_usd:.4f}"
        )
        if fail_on_error and report.passed_cases < report.total_cases:
            raise typer.Exit(code=1)

    @app.command("audit", rich_help_panel="Supply-Chain Security Audit")
    def audit_cmd(
        target: str = typer.Argument(".", help="Skill/MCP file or workspace root"),
        strict: bool = typer.Option(
            False,
            "--strict",
            help="Fail on medium-severity findings in addition to high-severity",
        ),
        installed: bool = typer.Option(
            False,
            "--installed",
            help=(
                "Auto-discover installed Antigravity/Pi/OpenCode/OpenClaw/"
                "Trae/Claude/Cursor/Codex configs"
            ),
        ),
        client: str = typer.Option(
            "",
            "--client",
            help=(
                "Filter --installed scan by comma-separated client IDs "
                "(e.g. antigravity,pi)"
            ),
        ),
        inspect_mcp: bool = typer.Option(
            False,
            "--inspect-mcp",
            help="Connect to declared MCP servers to scan live tool descriptions",
        ),
        lock: bool = typer.Option(
            False,
            "--lock",
            help="Generate/update .agentsx/audit-lock.json SHA-256 baseline",
        ),
        verify_lock: bool = typer.Option(
            False,
            "--verify-lock",
            help="Fail if extension hashes or MCP tool schemas drifted",
        ),
        changed_only: bool = typer.Option(
            False,
            "--changed-only",
            help="Only scan files modified in git working tree or vs --base-ref",
        ),
        base_ref: str = typer.Option(
            "",
            "--base-ref",
            help="Git base ref (e.g. origin/main) for incremental --changed-only",
        ),
        fmt: str = typer.Option(
            "table",
            "--format",
            "-f",
            help="Output format: table, json, or sarif",
        ),
        out: str = typer.Option(
            "",
            "--out",
            "-o",
            help="Optional output file path for report",
        ),
        sarif_out: str = typer.Option(
            "",
            "--sarif-out",
            help="Write SARIF 2.1.0 JSON report (e.g. agentsx-audit.sarif)",
        ),
    ) -> None:
        """Audit SKILL.md, rules, hooks, scripts, instruction MDs & MCP configs."""
        client_list = (
            [c.strip().lower() for c in client.split(",") if c.strip()]
            if client.strip()
            else None
        )
        report, lock_path, client_counts = _run_security_audit(
            Path(target),
            installed=installed,
            clients=client_list,
            changed_only=changed_only,
            base_ref=base_ref,
            inspect_mcp=inspect_mcp,
            lock=lock,
            verify_lock=verify_lock,
        )
        if sarif_out:
            s_path = Path(sarif_out)
            s_path.parent.mkdir(parents=True, exist_ok=True)
            s_path.write_text(
                json.dumps(report.to_sarif(), indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        norm_fmt = fmt.strip().lower()
        if norm_fmt == "json":
            rendered = json.dumps(report.to_dict(), indent=2, ensure_ascii=False)
            if out:
                Path(out).write_text(rendered + "\n", encoding="utf-8")
            else:
                print(rendered)  # noqa: T201
        elif norm_fmt == "sarif":
            rendered = json.dumps(report.to_sarif(), indent=2, ensure_ascii=False)
            if out:
                Path(out).write_text(rendered + "\n", encoding="utf-8")
            else:
                print(rendered)  # noqa: T201
        else:
            if out:
                Path(out).write_text(report.to_markdown() + "\n", encoding="utf-8")
            if installed and client_counts:
                breakdown = ", ".join(
                    f"{k}:{v}" for k, v in sorted(client_counts.items())
                )
                console.print(f"[dim]Installed client breakdown: {breakdown}[/dim]")
            if not report.findings:
                suppressed_msg = (
                    f" ({report.suppressed_count} suppressed)"
                    if report.suppressed_count
                    else ""
                )
                console.print(
                    f"[green]Audit clean:[/green] scanned {report.scanned_files} "
                    f"file(s), 0 findings{suppressed_msg}."
                )
            else:
                table = Table(title=f"AgentsX Security Audit ({report.target})")
                table.add_column("Severity")
                table.add_column("Rule", style="cyan")
                table.add_column("Location")
                table.add_column("Message")
                for f in report.findings:
                    sev = f.severity.value.upper()
                    style = "red" if f.severity.value == "high" else "yellow"
                    table.add_row(
                        f"[{style}]{sev}[/{style}]",
                        f.rule_id,
                        f"{f.file_path}:{f.line}",
                        f.message,
                    )
                console.print(table)
                if report.suppressed_count:
                    console.print(
                        f"[dim]Suppressed {report.suppressed_count} finding(s) via "
                        "audit-ignore rules.[/dim]"
                    )

        if not report.passed(strict=strict):
            raise typer.Exit(code=1)
        if lock_path is not None:
            console.print(f"[dim]Audit lockfile written to {lock_path}[/dim]")

    @app.command("record", rich_help_panel="Record & Replay (VCR Harness)")
    def record_cmd(
        prompt: str = typer.Argument(..., help="Prompt to execute and record"),
        cassette: str = typer.Option(
            ".agentsx/cassettes/latest.json",
            "--cassette",
            "-c",
            help="Destination JSON cassette path",
        ),
        model: str = typer.Option("", "--model", "-m"),
        workspace: str = typer.Option("", "--workspace", "-w"),
        mode: str = typer.Option("reversible", "--mode"),
        max_steps: int = typer.Option(0, "--max-steps"),
        trace: bool = typer.Option(
            False,
            "--trace",
            help="Also emit local W3C OTLP JSON spans to .agentsx/traces/",
        ),
    ) -> None:
        """Execute a live run and record steps into a redacted TrajectoryCassette."""
        settings = get_settings()
        resolved_model = model or settings.model_name
        ws = Path(workspace).resolve() if workspace else Path.cwd()
        cass_path = Path(cassette)
        if not cass_path.is_absolute():
            cass_path = ws / cass_path

        async def _run_record() -> str:
            live = create_provider(model_name=resolved_model)
            rec_provider = RecordingProvider(live, save_path=cass_path)
            cfg = RuntimeConfig(
                model_name=resolved_model,
                workspace=ws,
                mode=coerce_agent_mode(mode),
                max_steps=max_steps or settings.max_steps,
                enable_mcp=False,
                enable_otel=trace,
                provider=rec_provider,
            )
            async with await AgentRuntime.create(cfg) as runtime:
                return await runtime.ask(prompt)

        output = asyncio.run(_run_record())
        console.print(output)
        console.print(f"[dim]Recorded cassette saved to {cass_path}[/dim]")

    @app.command("replay", rich_help_panel="Record & Replay (VCR Harness)")
    def replay_cmd(
        cassette_file: str = typer.Argument(..., help="Path to saved cassette JSON"),
        prompt: str = typer.Option(
            "Replay recorded session",
            "--prompt",
            "-p",
            help="Prompt string for execution loop",
        ),
        fork_at: int = typer.Option(
            0,
            "--fork-at",
            help="Step number (>=1) to fork into live --model execution",
        ),
        model: str = typer.Option("", "--model", "-m", help="Fork target model"),
        workspace: str = typer.Option("", "--workspace", "-w"),
        mode: str = typer.Option("reversible", "--mode"),
        strict: bool = typer.Option(
            False,
            "--strict",
            help="Verify request prompt digests match recorded steps",
        ),
        stub_tools: bool = typer.Option(
            False,
            "--stub-tools",
            help="Stub write/shell/web tools with recorded cassette tool_results",
        ),
        diff: bool = typer.Option(
            False,
            "--diff",
            help="Display step-by-step divergence summary against the cassette",
        ),
        html_out: str = typer.Option(
            "",
            "--html-out",
            help="Write standalone interactive HTML diff report to file",
        ),
    ) -> None:
        """Replay a recorded TrajectoryCassette offline or fork at step K."""
        c_path = Path(cassette_file)
        if not c_path.is_file():
            console.print(f"[red]Cassette file not found: {cassette_file}[/red]")
            raise typer.Exit(code=1)

        cassette = TrajectoryCassette.load(c_path)
        ws = Path(workspace).resolve() if workspace else Path.cwd()
        target_model = model or cassette.model_id
        fork_provider = (
            create_provider(model_name=target_model) if fork_at > 0 else None
        )

        async def _run_replay() -> tuple[str, list[AgentEvent]]:
            provider = ReplayProvider(
                cassette,
                strict=strict,
                fork_at_step=fork_at,
                fork_provider=fork_provider,
            )
            tools_registry: ToolRegistry | None = None
            if stub_tools:
                base_tools = ToolRegistry()
                base_tools.register_all(*ALL_TOOLS)
                tools_registry = StubToolRegistry(base_tools, cassette)

            cfg = RuntimeConfig(
                model_name=target_model,
                workspace=ws,
                mode=coerce_agent_mode(mode),
                tools=tools_registry,
                enable_mcp=False,
                provider=provider,
            )
            events: list[AgentEvent] = []
            parts: list[str] = []
            async with await AgentRuntime.create(cfg) as runtime:
                async for ev in runtime.prompt(prompt):
                    events.append(ev)
                    if (
                        isinstance(ev, ModelResponseEvent)
                        and not ev.delta
                        and ev.content
                    ):
                        parts.append(ev.content)
            return "\n".join(parts), events

        output, events = asyncio.run(_run_replay())
        console.print(output)
        if diff or html_out:
            summary = build_fork_diff(
                cassette,
                events,
                fork_at_step=fork_at,
                forked_model=target_model,
            )
            if html_out:
                html_path = Path(html_out)
                html_path.parent.mkdir(parents=True, exist_ok=True)
                html_path.write_text(
                    render_fork_diff_html(summary, cassette, forked_events=events),
                    encoding="utf-8",
                )
                console.print(f"[dim]HTML diff report saved to {html_path}[/dim]")
            if diff:
                console.print(_build_fork_tree(summary, cassette, events))
                diff_table = Table(title="Cassette Replay / Fork Diff")
                diff_table.add_column("Metric", style="cyan")
                diff_table.add_column("Value")
                diff_table.add_row(
                    "Models",
                    f"{summary.original_model} -> {summary.forked_model}",
                )
                diff_table.add_row("Fork Step", str(summary.fork_at_step))
                diff_table.add_row(
                    "Steps",
                    f"{summary.original_steps} -> {summary.forked_steps}",
                )
                diff_table.add_row(
                    "Divergence Step",
                    (
                        str(summary.first_divergent_step)
                        if summary.first_divergent_step is not None
                        else "none"
                    ),
                )
                diff_table.add_row(
                    "Original Tools",
                    ", ".join(summary.original_tools) or "-",
                )
                diff_table.add_row(
                    "Forked Tools",
                    ", ".join(summary.forked_tools) or "-",
                )
                diff_table.add_row(
                    "Tokens / Cost",
                    f"{summary.original_tokens} -> {summary.forked_tokens} tok / "
                    f"${summary.original_cost_usd:.6f} -> "
                    f"${summary.forked_cost_usd:.6f}",
                )
                console.print(diff_table)

    @app.command("gate", rich_help_panel="Behavioral Testing & CI Gate")
    def gate_cmd(
        workspace: str = typer.Argument(".", help="Repository workspace root"),
        suite: str = typer.Option(
            "",
            "--suite",
            "-s",
            help="Optional eval suite JSON/JSONL file",
        ),
        models: str = typer.Option(
            "",
            "--models",
            help="Optional comma-separated models for matrix verification",
        ),
        strict: bool = typer.Option(
            False,
            "--strict",
            help="Fail audit on medium-severity findings as well as high",
        ),
        changed_only: bool = typer.Option(
            False,
            "--changed-only",
            help="Only audit files modified in git working tree or vs --base-ref",
        ),
        base_ref: str = typer.Option(
            "",
            "--base-ref",
            help="Git base ref (e.g. origin/main) for incremental --changed-only",
        ),
        baseline: str = typer.Option(
            "",
            "--baseline",
            help="Optional baseline gate/eval JSON report for regression checks",
        ),
        max_cost_delta_pct: float = typer.Option(
            25.0,
            "--max-cost-delta-pct",
            help="Fail if eval cost rises more than this percentage vs --baseline",
        ),
        verify_lock: bool = typer.Option(
            False,
            "--verify-lock",
            help="Verify files against .agentsx/audit-lock.json to catch drift",
        ),
        inspect_mcp: bool = typer.Option(
            False,
            "--inspect-mcp",
            help="Connect to MCP servers for live tool-description poisoning check",
        ),
        json_output: bool = typer.Option(
            False, "--json", help="Print JSON gate report"
        ),
        markdown_out: str = typer.Option(
            "",
            "--markdown-out",
            help="Write PR-ready Markdown summary to file",
        ),
        html_out: str = typer.Option(
            "",
            "--html-out",
            help="Write standalone self-contained HTML gate report to file",
        ),
        sarif_out: str = typer.Option(
            "",
            "--sarif-out",
            help="Write SARIF 2.1.0 security report for GitHub Code Scanning",
        ),
    ) -> None:
        """Run unified AI-repo CI gate: skill/MCP audit + replay regression eval."""
        ws = Path(workspace).resolve()
        audit_report, _, _ = _run_security_audit(
            ws,
            changed_only=changed_only,
            base_ref=base_ref,
            inspect_mcp=inspect_mcp,
            verify_lock=verify_lock,
        )
        audit_ok = audit_report.passed(strict=strict)

        suite_files: list[Path] = []
        if suite:
            p = Path(suite)
            suite_files.append(p if p.is_absolute() else ws / p)
        else:
            default_suite = ws / "eval_suite.json"
            if default_suite.is_file():
                suite_files.append(default_suite)
            eval_dir = ws / ".agentsx" / "eval"
            if eval_dir.is_dir():
                suite_files.extend(sorted(eval_dir.glob("*.json")))
                suite_files.extend(sorted(eval_dir.glob("*.jsonl")))

        eval_cases = []
        for sf in suite_files:
            if sf.is_file():
                eval_cases.extend(load_eval_suite(sf))

        eval_report = None
        matrix_report = None
        eval_ok = True
        curr_pass_rate: float | None = None
        curr_cost_usd = 0.0
        if eval_cases:
            eval_runner = EvalRunner(default_workspace=ws)
            model_list = [m.strip() for m in models.split(",") if m.strip()]
            if model_list:
                matrix_report = asyncio.run(
                    eval_runner.run_matrix(eval_cases, model_list)
                )
                eval_ok = all(
                    r.report.passed_cases == r.report.total_cases
                    for r in matrix_report.rows
                )
                if matrix_report.rows:
                    curr_pass_rate = sum(
                        r.report.pass_rate for r in matrix_report.rows
                    ) / len(matrix_report.rows)
                    curr_cost_usd = sum(
                        r.report.total_cost_usd for r in matrix_report.rows
                    )
            else:
                eval_report = asyncio.run(eval_runner.run_suite(eval_cases))
                eval_ok = eval_report.passed_cases == eval_report.total_cases
                curr_pass_rate = eval_report.pass_rate
                curr_cost_usd = eval_report.total_cost_usd

        baseline_ok = True
        baseline_delta: dict[str, object] | None = None
        baseline_lines: list[str] = []
        if baseline:
            b_path = Path(baseline)
            if not b_path.is_absolute():
                b_path = ws / b_path
            baseline_ok, baseline_delta, baseline_lines = _compare_gate_baseline(
                b_path,
                audit_report,
                curr_pass_rate,
                curr_cost_usd,
                max_cost_delta_pct,
            )

        overall_ok = audit_ok and eval_ok and baseline_ok
        md_parts = [
            f"## AgentsX CI Gate: {'PASSED' if overall_ok else 'FAILED'}",
            "",
            audit_report.to_markdown(),
        ]
        if eval_report is not None:
            md_parts.extend(
                [
                    "",
                    "### Eval Regression Summary",
                    f"- Cases: {eval_report.passed_cases}/{eval_report.total_cases} "
                    f"({eval_report.pass_rate * 100:.1f}%)",
                    f"- Tokens: {eval_report.total_tokens}, "
                    f"Cost: ${eval_report.total_cost_usd:.4f}",
                ]
            )
        elif matrix_report is not None:
            md_parts.extend(
                [
                    "",
                    "### Multi-Model Matrix",
                    *[
                        f"- `{r.model_name}`: "
                        f"{r.report.passed_cases}/{r.report.total_cases} "
                        f"(${r.report.total_cost_usd:.4f})"
                        for r in matrix_report.rows
                    ],
                ]
            )
        if baseline_lines:
            md_parts.extend(baseline_lines)
        markdown_text = "\n".join(md_parts) + "\n"
        if markdown_out:
            out_path = Path(markdown_out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(markdown_text, encoding="utf-8")
        if html_out:
            h_path = Path(html_out)
            h_path.parent.mkdir(parents=True, exist_ok=True)
            h_path.write_text(
                render_gate_html(
                    passed=overall_ok,
                    audit_report=audit_report,
                    eval_report=eval_report,
                    matrix_report=matrix_report,
                    baseline_delta=baseline_delta,
                ),
                encoding="utf-8",
            )
        if sarif_out:
            s_path = Path(sarif_out)
            s_path.parent.mkdir(parents=True, exist_ok=True)
            s_path.write_text(
                json.dumps(audit_report.to_sarif(), indent=2, ensure_ascii=False)
                + "\n",
                encoding="utf-8",
            )

        payload: dict[str, Any] = {
            "passed": overall_ok,
            "audit": audit_report.to_dict(),
            "eval": (
                dataclasses.asdict(eval_report)
                if eval_report is not None
                else (
                    dataclasses.asdict(matrix_report)
                    if matrix_report is not None
                    else None
                )
            ),
            "baseline_delta": baseline_delta,
        }
        if json_output:
            print(json.dumps(payload, indent=2, ensure_ascii=False))  # noqa: T201
        else:
            console.print(markdown_text)

        if not overall_ok:
            raise typer.Exit(code=1)

    @app.command("proxy", rich_help_panel="Record & Replay (VCR Harness)")
    def proxy_cmd(
        upstream: str = typer.Option(
            "https://api.openai.com/v1",
            "--upstream",
            "-u",
            help="Upstream OpenAI or Anthropic base URL",
        ),
        cassette: str = typer.Option(
            ".agentsx/cassettes/proxy.json",
            "--cassette",
            "-c",
            help="Destination or source TrajectoryCassette JSON path",
        ),
        mode: str = typer.Option(
            "record",
            "--mode",
            help="Proxy mode: 'record', 'replay' (offline $0), or 'auto'",
        ),
        replay: bool = typer.Option(
            False,
            "--replay",
            help="Shortcut for --mode replay (serve recorded cassette offline)",
        ),
        host: str = typer.Option("127.0.0.1", "--host", help="Bind host"),
        port: int = typer.Option(8787, "--port", "-p", help="Local listening port"),
    ) -> None:
        """Run a local HTTP record/replay proxy for external OpenAI/Anthropic agents."""
        save_path = Path(cassette).resolve()
        eff_mode = "replay" if replay else mode

        async def _serve() -> None:
            server = CassetteProxyServer(
                upstream, save_path, mode=eff_mode, host=host, port=port
            )
            await server.start()
            console.print(
                f"[green]AgentsX {server.effective_mode} proxy listening on "
                f"{server.url}[/green]"
            )
            console.print(
                f"Set [cyan]OPENAI_BASE_URL={server.url}/v1[/cyan] or "
                f"[cyan]ANTHROPIC_BASE_URL={server.url}[/cyan]"
            )
            console.print(f"[dim]Press Ctrl+C to stop ({save_path})[/dim]")
            try:
                await asyncio.Event().wait()
            finally:
                await server.stop()

        try:
            asyncio.run(_serve())
        except KeyboardInterrupt:
            console.print(f"[dim]Proxy stopped ({save_path})[/dim]")

    @app.command("import-trace", rich_help_panel="Record & Replay (VCR Harness)")
    def import_trace_cmd(
        trace_file: str = typer.Argument(
            ...,
            help="Path to OTLP .otlp.json, Antigravity transcript.jsonl, or chat JSONL",
        ),
        cassette: str = typer.Option(
            ".agentsx/cassettes/imported.json",
            "--cassette",
            "-c",
            help="Destination TrajectoryCassette JSON path",
        ),
        fmt: str = typer.Option(
            "auto",
            "--format",
            "-f",
            help="Input format: auto, otlp, antigravity, or jsonl",
        ),
    ) -> None:
        """Convert OTLP traces or Antigravity/Pi/OpenAI JSONL logs to a cassette."""
        src = Path(trace_file)
        if not src.is_file():
            console.print(f"[red]Trace file not found: {trace_file}[/red]")
            raise typer.Exit(code=1)

        try:
            loaded = import_trajectory(src, fmt=fmt)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            console.print(f"[red]Failed to import trace: {exc}[/red]")
            raise typer.Exit(code=1) from exc

        out_path = loaded.save(Path(cassette))
        console.print(
            f"[green]Imported {len(loaded.steps)} step(s)[/green] "
            f"(model={loaded.model_id}, provider={loaded.provider_name}) -> {out_path}"
        )

    @app.command("view", rich_help_panel="Record & Replay (VCR Harness)")
    def view_cmd(
        target: str = typer.Argument(
            ".",
            help="Cassette JSON, OTLP trace, Gate JSON, HTML file, or workspace dir",
        ),
        out: str = typer.Option(
            "",
            "--out",
            "-o",
            help="Output HTML file path (defaults to .agentsx/view.html with --open)",
        ),
        open_browser: bool = typer.Option(
            False,
            "--open",
            help="Open rendered trace or local hub in default web browser",
        ),
        serve: bool = typer.Option(
            False,
            "--serve",
            help="Start ephemeral read-only local HTTP viewer server for workspace",
        ),
        host: str = typer.Option("127.0.0.1", "--host", help="Bind host for --serve"),
        port: int = typer.Option(8765, "--port", "-p", help="Port for --serve"),
    ) -> None:
        """Render or browse cassettes, OTLP traces, and CI gate reports offline."""
        t_path = Path(target)
        if not t_path.exists():
            console.print(f"[red]View target not found: {target}[/red]")
            raise typer.Exit(code=1)

        if serve:
            hub_root = t_path.parent if t_path.is_file() else t_path
            console.print(
                f"[green]AgentsX artifact viewer serving http://{host}:{port}/[/green]"
            )
            console.print("[dim]Press Ctrl+C to stop.[/dim]")
            try:
                serve_view_hub(
                    hub_root, host=host, port=port, open_browser=open_browser
                )
            except KeyboardInterrupt:
                console.print("[dim]Artifact viewer stopped.[/dim]")
            return

        title, html_text = load_view_html(t_path)
        dest = Path(out) if out else Path(".agentsx") / "view.html"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(html_text, encoding="utf-8")
        console.print(f"[green]{title}[/green] rendered to {dest.resolve()}")
        if open_browser:
            webbrowser.open(dest.resolve().as_uri())
