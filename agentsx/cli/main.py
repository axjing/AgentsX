"""CLI entry point — typer interactive chat, scripting run, and management commands.

Usage::

    agentsx chat
    agentsx chat --model claude-sonnet-4-20250514 --workspace .
    agentsx run "Summarize README.md"
    git diff | agentsx run "Review these changes" --quiet
    agentsx doctor
    agentsx schedule list
"""

import asyncio
import dataclasses
import json
import logging
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import typer
from prompt_toolkit import PromptSession
from prompt_toolkit.history import InMemoryHistory
from rich.console import Console
from rich.panel import Panel
from rich.status import Status
from rich.syntax import Syntax
from rich.table import Table

import agentsx.bootstrap  # noqa: F401
from agentsx.agent.distiller import SkillDistiller
from agentsx.agent.harness import AgentHarness  # noqa: F401
from agentsx.cli import commands, repl
from agentsx.cli.wizard import run_init_wizard
from agentsx.config import get_settings
from agentsx.discovery import discover_commands
from agentsx.discovery import discover_skills as discover_md_skills
from agentsx.eval import EvalRunner, load_eval_suite
from agentsx.extensions import discover_extensions
from agentsx.protocol.errors import SessionError
from agentsx.protocol.events import (
    AgentEvent,
    ErrorEvent,
    ModelRequestEvent,
    ModelResponseEvent,
    ToolExecutionEvent,
)
from agentsx.protocol.messages import (
    AgentMessage,
    ContentPart,
    Decision,
    MessageRole,
    ToolCall,
)
from agentsx.provider import create_provider
from agentsx.runtime import AgentMode, AgentRuntime, RuntimeConfig, coerce_agent_mode
from agentsx.scheduler import ScheduleStore
from agentsx.scheduler.runner import SchedulerRunner
from agentsx.security.auditor import (
    AuditFinding,
    AuditReport,
    AuditSeverity,
    SecurityAuditor,
)
from agentsx.security.discovery import discover_installed_agent_configs
from agentsx.security.lockfile import (
    DEFAULT_LOCKFILE_REL,
    generate_lockfile,
    verify_lockfile,
)
from agentsx.security.sandbox import detect_sandbox_backend
from agentsx.security.saved_rules import SavedRulesStore
from agentsx.session import create_session_store
from agentsx.testing.cassette import (
    RecordingProvider,
    ReplayProvider,
    StubToolRegistry,
    TrajectoryCassette,
    build_fork_diff,
)
from agentsx.testing.html_report import render_fork_diff_html, render_gate_html
from agentsx.testing.proxy import CassetteProxyServer
from agentsx.tools import ToolRegistry
from agentsx.tools.builtin import ALL_TOOLS
from agentsx.tools.builtin.exec.shell import resolve_shell
from agentsx.tools.builtin.mcp import MCPManager, load_mcp_configs
from agentsx.tools.builtin.mcp.mcp_client import MCPClient, MCPServerConfig
from agentsx.workspace.worktree import WorktreeSession

console = Console()
logger = logging.getLogger(__name__)

app = typer.Typer(
    name="agentsx",
    help="AgentsX — Agent Harness CLI",
    no_args_is_help=True,
)
sessions_app = typer.Typer(help="Manage persisted conversation sessions.")
skills_app = typer.Typer(help="Inspect discovered AgentSkills.")
mcp_app = typer.Typer(help="Inspect and verify configured MCP servers.")
plugins_app = typer.Typer(help="Inspect discovered extensions and plugins.")
schedule_app = typer.Typer(help="Manage scheduled recurring and one-shot tasks.")

app.add_typer(sessions_app, name="sessions")
app.add_typer(skills_app, name="skills")
app.add_typer(mcp_app, name="mcp")
app.add_typer(plugins_app, name="plugins")
app.add_typer(schedule_app, name="schedule")


def _serialize_event(event: AgentEvent) -> str:
    """Serialize an AgentEvent into a single-line JSON string."""
    payload: dict[str, Any] = {"type": type(event).__name__}
    for f in dataclasses.fields(event):
        val = getattr(event, f.name)
        if hasattr(val, "isoformat"):
            payload[f.name] = val.isoformat()
        elif isinstance(val, Exception):
            payload[f.name] = str(val)
        elif dataclasses.is_dataclass(val) and not isinstance(val, type):
            payload[f.name] = dataclasses.asdict(val)
        elif isinstance(val, list):
            payload[f.name] = [
                dataclasses.asdict(x)
                if dataclasses.is_dataclass(x) and not isinstance(x, type)
                else str(x)
                for x in val
            ]
        else:
            payload[f.name] = val
    return json.dumps(payload, ensure_ascii=False, default=str)


def _read_piped_stdin() -> str:
    """Read piped stdin text when stdin is non-interactive."""
    try:
        if sys.stdin is not None and not sys.stdin.isatty():
            return sys.stdin.read().strip()
    except OSError:
        return ""
    return ""


@app.command()
def init(
    workspace: str = typer.Option(
        "",
        "--workspace",
        "-w",
        help="Target workspace directory (defaults to current directory)",
    ),
) -> None:
    """Interactive setup wizard for .env, default model, and AGENTS.md."""
    ws = Path(workspace).resolve() if workspace else Path.cwd()
    run_init_wizard(workspace=ws)


@app.command()
def chat(  # noqa: B008
    model: str = typer.Option(
        "",
        "--model",
        "-m",
        help="Model identifier (default from AGENTSX_MODEL_NAME)",
    ),
    system: str = typer.Option(
        "",
        "--system",
        "-s",
        help="System prompt override",
    ),
    no_tools: bool = typer.Option(
        False,
        "--no-tools",
        help="Disable all built-in tools",
    ),
    max_steps: int = typer.Option(
        0,
        "--max-steps",
        help="Max tool-calling iterations",
    ),
    allow_all: bool = typer.Option(
        False,
        "--allow-all",
        help="Skip policy checks (ALLOW all tools)",
    ),
    session: str = typer.Option(
        "",
        "--session",
        help="Session ID to resume (creates new if empty)",
    ),
    timeout: float = typer.Option(
        0,
        "--timeout",
        help="Wall-clock timeout for agent loop (seconds, 0=disabled)",
    ),
    workspace: str = typer.Option(
        "",
        "--workspace",
        "-w",
        help="Restrict file tools to this directory",
    ),
    image: list[str] = typer.Option(  # noqa: B008
        [],
        "--image",
        "-i",
        help="Image path(s) to include in the first message",
    ),
    audio: list[str] = typer.Option(  # noqa: B008
        [],
        "--audio",
        "-a",
        help="Audio file path(s) to include in the first message",
    ),
    video: list[str] = typer.Option(  # noqa: B008
        [],
        "--video",
        "-v",
        help="Video file path(s) to include in the first message",
    ),
    backend: str = typer.Option(
        "jsonl",
        "--backend",
        "-b",
        help="Session storage backend (jsonl or sqlite)",
    ),
    mode: str = typer.Option(
        "reversible",
        "--mode",
        help="Security mode: reversible (default), safe, interactive, or auto",
    ),
    continue_latest: bool = typer.Option(
        False,
        "--continue",
        "-c",
        help="Resume the most recent persisted session",
    ),
    worktree: bool = typer.Option(
        False,
        "--worktree",
        help="Run chat inside an isolated temporary git worktree",
    ),
    auto_verify: bool = typer.Option(
        False,
        "--auto-verify",
        help="Automatically run project verification after code edits",
    ),
    lazy_tools: bool = typer.Option(
        False,
        "--lazy-tools",
        help="Start with read-only tools and load other toolsets on demand",
    ),
    max_budget: float = typer.Option(
        0.0,
        "--max-budget",
        help="Stop execution once estimated cost exceeds USD budget (0=disabled)",
    ),
    sandbox: str = typer.Option(
        "",
        "--sandbox",
        help="OS subprocess sandbox mode: off, auto, or strict",
    ),
) -> None:
    """Start an interactive chat session with an AI agent."""
    asyncio.run(
        _async_chat(
            model_name=model,
            system_prompt=system,
            no_tools=no_tools,
            max_steps=max_steps,
            allow_all=allow_all,
            session_id=session,
            timeout=timeout,
            workspace=workspace,
            image=image,
            audio=audio,
            video=video,
            backend=backend,
            mode=mode,
            continue_latest=continue_latest,
            worktree=worktree,
            auto_verify=auto_verify,
            lazy_tools=lazy_tools,
            max_budget=max_budget,
            sandbox_mode=sandbox,
        ),
    )


@app.command()
def run(
    prompt: str = typer.Argument("", help="Prompt to execute (or pipe via stdin)"),
    model: str = typer.Option(
        "",
        "--model",
        "-m",
        help="Model identifier",
    ),
    system: str = typer.Option(
        "",
        "--system",
        "-s",
        help="System prompt override",
    ),
    workspace: str = typer.Option(
        "",
        "--workspace",
        "-w",
        help="Restrict file tools to this directory",
    ),
    session: str = typer.Option(
        "",
        "--session",
        help="Session ID to resume or persist under",
    ),
    backend: str = typer.Option(
        "jsonl",
        "--backend",
        "-b",
        help="Session storage backend (jsonl or sqlite)",
    ),
    mode: str = typer.Option(
        "safe",
        "--mode",
        help="Security mode: safe or auto",
    ),
    no_tools: bool = typer.Option(
        False,
        "--no-tools",
        help="Disable all built-in tools",
    ),
    max_steps: int = typer.Option(
        0,
        "--max-steps",
        help="Max tool-calling iterations",
    ),
    allow_all: bool = typer.Option(
        False,
        "--allow-all",
        help="Skip policy checks (ALLOW all tools)",
    ),
    timeout: float = typer.Option(
        0,
        "--timeout",
        help="Wall-clock timeout for agent loop (seconds, 0=disabled)",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Emit structured JSONL events to stdout",
    ),
    quiet: bool = typer.Option(
        False,
        "--quiet",
        "-q",
        help="Print only the final response text",
    ),
    max_budget: float = typer.Option(
        0.0,
        "--max-budget",
        help="Stop execution once estimated cost exceeds USD budget (0=disabled)",
    ),
    sandbox: str = typer.Option(
        "",
        "--sandbox",
        help="OS subprocess sandbox mode: off, auto, or strict",
    ),
) -> None:
    """Execute a single prompt (with optional piped stdin) and exit."""
    piped = _read_piped_stdin()
    if piped and prompt:
        effective_prompt = f"{prompt}\n\n{piped}"
    else:
        effective_prompt = prompt or piped

    if not effective_prompt.strip():
        console.print("[red]Error: provide a prompt argument or pipe stdin.[/red]")
        raise typer.Exit(code=1)

    asyncio.run(
        _async_run(
            effective_prompt,
            model,
            no_tools,
            max_steps,
            allow_all,
            timeout,
            workspace=workspace,
            system_prompt=system,
            session_id=session,
            backend=backend,
            mode=mode,
            json_output=json_output,
            quiet=quiet,
            max_budget=max_budget,
            sandbox_mode=sandbox,
        ),
    )


async def _async_run(
    prompt: str,
    model_name: str,
    no_tools: bool,
    max_steps: int,
    allow_all: bool = False,
    timeout: float = 0,
    *,
    workspace: str = "",
    system_prompt: str = "",
    session_id: str = "",
    backend: str = "jsonl",
    mode: str = "",
    json_output: bool = False,
    quiet: bool = False,
    max_budget: float = 0.0,
    sandbox_mode: str = "",
) -> None:
    settings = get_settings()
    resolved_model = model_name or settings.model_name
    provider = create_provider(model_name=resolved_model)
    steps = max_steps or settings.max_steps
    loop_timeout = timeout or settings.loop_timeout
    workspace_path = Path(workspace).resolve() if workspace else None

    if allow_all:
        resolved_mode = AgentMode.AUTO
    elif mode:
        resolved_mode = coerce_agent_mode(mode)
    else:
        resolved_mode = AgentMode.SAFE

    prompt_text = system_prompt or settings.system_prompt
    runtime_cfg = RuntimeConfig(
        model_name=resolved_model,
        system_prompt=prompt_text or None,
        workspace=workspace_path,
        mode=resolved_mode,
        enable_tools=not no_tools,
        enable_mcp=not no_tools,
        enable_skills=not no_tools,
        enable_extensions=True,
        max_steps=steps,
        session_backend=backend,
        session_id=session_id,
        persist_session=bool(session_id),
        inject_workspace_context=workspace_path is not None,
        max_cost_usd=max_budget,
        sandbox_mode=sandbox_mode,
        provider=provider,
    )

    result_parts: list[str] = []
    async with await AgentRuntime.create(runtime_cfg) as runtime:
        if runtime.session_store is not None and runtime.session_id:
            runtime.session_store.append(
                runtime.session_id,
                AgentMessage(role=MessageRole.USER, content=prompt),
            )
        async for event in runtime.prompt(prompt, timeout=loop_timeout):
            if (
                runtime.session_store is not None
                and runtime.session_id
                and isinstance(event, ModelResponseEvent)
                and not event.delta
                and (event.content or event.tool_calls)
            ):
                runtime.session_store.append(
                    runtime.session_id,
                    AgentMessage(
                        role=MessageRole.ASSISTANT,
                        content=event.content,
                        tool_calls=event.tool_calls,
                    ),
                )
            elif (
                runtime.session_store is not None
                and runtime.session_id
                and isinstance(event, ToolExecutionEvent)
            ):
                runtime.session_store.append(
                    runtime.session_id,
                    AgentMessage(
                        role=MessageRole.TOOL,
                        content=event.result.content,
                        tool_call_id=event.result.tool_call_id,
                        name=event.tool_call.name,
                    ),
                )

            if json_output:
                print(_serialize_event(event), flush=True)  # noqa: T201
                continue
            if isinstance(event, ModelResponseEvent) and not event.delta:
                result_parts.append(event.content)
            elif isinstance(event, ToolExecutionEvent) and not quiet:
                tc = event.tool_call
                args_str = ", ".join(f"{k}={v!r}" for k, v in tc.arguments.items())
                console.print(
                    f"[dim]Tool: {tc.name}({args_str})[/dim] "
                    f"{'✓' if not event.result.is_error else '✗'}",
                )
            elif isinstance(event, ErrorEvent):
                console.print(f"[red]Error: {event.error}[/red]")

    if not json_output and result_parts:
        text = "\n".join(result_parts)
        if quiet:
            print(text)  # noqa: T201
        else:
            console.print(text)


def _build_user_message(
    user_input: str,
    image_paths: list[str],
    audio_paths: list[str] | None = None,
    video_paths: list[str] | None = None,
) -> AgentMessage:
    """Build a user message, optionally with multimodal content parts."""
    has_media = image_paths or audio_paths or video_paths
    if not has_media:
        return AgentMessage(role=MessageRole.USER, content=user_input)

    parts: list[ContentPart] = []
    parts.append(ContentPart.make_text(user_input))
    for img_path in image_paths:
        parts.append(ContentPart.make_image_file(img_path))
    for aud_path in audio_paths or []:
        parts.append(ContentPart.make_audio_file(aud_path))
    for vid_path in video_paths or []:
        parts.append(ContentPart.make_video_file(vid_path))

    return AgentMessage(
        role=MessageRole.USER,
        content=user_input,
        content_parts=parts,
    )


async def _async_chat(
    model_name: str,
    system_prompt: str,
    no_tools: bool,
    max_steps: int,
    allow_all: bool = False,
    session_id: str = "",
    timeout: float = 0,
    workspace: str = "",
    image: list[str] | None = None,
    audio: list[str] | None = None,
    video: list[str] | None = None,
    backend: str = "jsonl",
    *,
    mode: str = "reversible",
    continue_latest: bool = False,
    worktree: bool = False,
    auto_verify: bool = False,
    lazy_tools: bool = False,
    max_budget: float = 0.0,
    sandbox_mode: str = "",
) -> None:
    settings = get_settings()

    resolved_model = model_name or settings.model_name
    provider = create_provider(model_name=resolved_model)

    store = create_session_store(backend=backend)
    target_session_id = session_id
    if not target_session_id and continue_latest:
        existing = store.list_sessions()
        if existing:
            target_session_id = existing[0].id

    if target_session_id:
        try:
            sess = store.get(target_session_id)
            messages = store.get_messages(target_session_id)
            shown_model = sess.model_name
        except SessionError:
            console.print(
                f"[yellow]Session '{target_session_id}' not found, "
                "starting fresh.[/yellow]",
            )
            sess = store.create(model_name=resolved_model)
            messages = []
            shown_model = resolved_model
    else:
        sess = store.create(model_name=resolved_model)
        messages = []
        shown_model = resolved_model

    prompt_text = system_prompt or settings.system_prompt
    steps = max_steps or settings.max_steps
    workspace_path = Path(workspace).resolve() if workspace else None

    wt_session: WorktreeSession | None = None
    if worktree:
        wt_session = WorktreeSession(workspace_path or Path.cwd())
        wt_info = wt_session.enter()
        workspace_path = wt_info.worktree_path
        console.print(
            f"[dim]Isolated git worktree: {wt_info.worktree_path} "
            f"(branch {wt_info.branch_name})[/dim]"
        )

    session = PromptSession[str](history=InMemoryHistory())
    runtime_ref: list[AgentRuntime] = []

    async def _cli_approval_callback(tc: ToolCall) -> bool:
        args_str = ", ".join(f"{k}={v!r}" for k, v in tc.arguments.items())
        if len(args_str) > 100:
            args_str = args_str[:97] + "..."
        console.print(
            f"\n[yellow]Security Policy Approval Required:[/yellow] "
            f"{tc.name}({args_str})"
        )
        diff_preview = repl.render_approval_preview(tc)
        if diff_preview:
            console.print(Syntax(diff_preview, "diff", theme="ansi_dark"))
        try:
            ans = await session.prompt_async(
                "Allow execution? [y] once / [a] always / [n] deny: "
            )
            norm = ans.strip().lower()
            if norm in ("a", "always"):
                resource = str(
                    tc.arguments.get("path")
                    or tc.arguments.get("cwd")
                    or tc.arguments.get("root")
                    or "*"
                )
                rules_store: SavedRulesStore | None = None
                if runtime_ref:
                    rules_store = runtime_ref[0].policy.saved_rules_store
                if rules_store is None:
                    rules_store = SavedRulesStore()
                rules_store.add(
                    tc.name,
                    resource,
                    Decision.ALLOW,
                    note="CLI always-allow",
                )
                console.print(
                    f"[dim]Saved always-allow rule for {tc.name} ({resource})[/dim]"
                )
                return True
            return norm in ("y", "yes")
        except (EOFError, KeyboardInterrupt):
            return False

    resolved_mode = AgentMode.AUTO if allow_all else coerce_agent_mode(mode)
    runtime_cfg = RuntimeConfig(
        model_name=resolved_model,
        system_prompt=prompt_text or None,
        workspace=workspace_path,
        mode=resolved_mode,
        enable_tools=not no_tools,
        enable_mcp=not no_tools,
        enable_skills=not no_tools,
        enable_extensions=True,
        auto_verify=auto_verify,
        lazy_tools=lazy_tools,
        max_cost_usd=max_budget,
        sandbox_mode=sandbox_mode,
        max_steps=steps,
        session_backend=backend,
        session_id=sess.id,
        persist_session=True,
        inject_workspace_context=workspace_path is not None,
        provider=provider,
        session_store=store,
        approval_callback=_cli_approval_callback,
    )

    try:
        async with await AgentRuntime.create(runtime_cfg) as runtime:
            runtime_ref.append(runtime)
            harness = runtime.harness
            if messages:
                harness.load_messages(messages)
            registry = runtime.tools

            if isinstance(PromptSession, type) and isinstance(session, PromptSession):
                plugin_cmds = (
                    list(runtime.extensions.get_registered_commands())
                    if runtime.extensions
                    else []
                )
                session.completer = repl.ReplCompleter(
                    workspace=workspace_path,
                    custom_commands=runtime.commands,
                    plugin_commands=plugin_cmds,
                )

            info = Table.grid(padding=(0, 1))
            info.add_column()
            info.add_row("Model", shown_model)
            info.add_row("Session", f"{sess.id[:12]}  {sess.title}")
            if registry:
                tool_names = ", ".join(t.name for t in registry.list_tools())
                info.add_row("Tools", tool_names)
            info.add_row("Policy", resolved_mode.value)
            console.print(
                Panel.fit(
                    "[bold]AgentsX Chat[/bold]",
                    border_style="blue",
                ),
            )
            console.print(info)
            print()  # noqa: T201

            image_paths = list(image or [])
            audio_paths = list(audio or [])
            video_paths = list(video or [])

            loop_timeout = timeout or settings.loop_timeout

            while True:
                try:
                    user_input = await session.prompt_async(">>> ")
                except (EOFError, KeyboardInterrupt):
                    console.print()
                    break

                user_input = user_input.strip()
                if not user_input:
                    continue
                if user_input.startswith("/"):
                    if await repl.try_plugin_command(user_input, runtime.extensions):
                        continue
                    if user_input.lower().startswith("/distill"):
                        d_parts = user_input.split()[1:]
                        kind = (
                            "command"
                            if "--cmd" in d_parts or "--command" in d_parts
                            else "skill"
                        )
                        scope = "global" if "--global" in d_parts else "project"
                        use_llm = "--llm" in d_parts
                        verify_suite = ""
                        skip_next = False
                        name_args: list[str] = []
                        for idx, token in enumerate(d_parts):
                            if skip_next:
                                skip_next = False
                                continue
                            if token == "--verify" and idx + 1 < len(d_parts):
                                verify_suite = d_parts[idx + 1]
                                skip_next = True
                                continue
                            if token.startswith("--verify="):
                                verify_suite = token.split("=", 1)[1]
                                continue
                            if not token.startswith("--"):
                                name_args.append(token)
                        if use_llm:
                            cand, preview = await commands.cmd_distill_llm_preview(
                                harness.trajectory,
                                harness.messages,
                                provider=harness.provider,
                                name="-".join(name_args),
                                kind=kind,
                                scope=scope,
                                workspace_root=workspace_path,
                            )
                        else:
                            cand, preview = commands.cmd_distill_preview(
                                harness.trajectory,
                                harness.messages,
                                name="-".join(name_args),
                                kind=kind,
                                scope=scope,
                                workspace_root=workspace_path,
                            )
                        console.print(Panel(preview, title="Skill Distillation"))
                        if cand is not None:
                            if verify_suite:
                                s_path = Path(verify_suite)
                                if s_path.is_file():
                                    cases = load_eval_suite(s_path)
                                    ev_runner = EvalRunner(
                                        default_workspace=workspace_path,
                                        default_model=shown_model,
                                    )
                                    reg_res = await ev_runner.compare_with_candidate(
                                        cases, cand.content
                                    )
                                    console.print(
                                        "[cyan]Eval Regression Gate:[/cyan] "
                                        f"approved={reg_res.approved} "
                                        f"({reg_res.reason})"
                                    )
                                else:
                                    console.print(
                                        f"[yellow]Eval suite not found: "
                                        f"{verify_suite}[/yellow]"
                                    )
                            try:
                                confirm = await session.prompt_async(
                                    "Write to local disk? [y/N]: "
                                )
                            except (EOFError, KeyboardInterrupt):
                                confirm = "n"
                            if confirm.strip().lower() in ("y", "yes"):
                                saved_path = SkillDistiller.save_candidate(
                                    cand,
                                    confirmed=True,
                                    workspace_root=workspace_path,
                                )
                                console.print(
                                    f"[green]Saved locally to {saved_path}[/green]"
                                )
                            else:
                                console.print(
                                    "[dim]Cancelled — nothing written to disk.[/dim]"
                                )
                        continue
                    expanded_prompt = repl.resolve_custom_command(
                        user_input,
                        runtime.commands,
                    )
                    if expanded_prompt is not None:
                        user_input = expanded_prompt
                    else:
                        new_id, new_model = repl.handle_command(
                            user_input,
                            harness.messages,
                            store,
                            sess.id,
                            shown_model,
                            token_stats=harness.token_stats,
                            clear_fn=harness.clear_history,
                            snapshot_pop_fn=harness.pop_last_snapshot,
                            skills=runtime.skills,
                            extensions=runtime.extensions,
                            tools=runtime.tools,
                            mcp_manager=runtime.mcp_manager,
                            max_budget=max_budget,
                            workspace_root=workspace_path,
                        )
                        if new_model and new_model != shown_model:
                            try:
                                harness.provider = create_provider(new_model)
                                shown_model = new_model
                                console.print(
                                    f"[dim]Provider switched to {shown_model}[/dim]"
                                )
                            except Exception as exc:  # noqa: BLE001
                                console.print(
                                    f"[red]Failed to switch provider: {exc}[/red]"
                                )
                        if new_id is not None and new_id != sess.id:
                            sess = store.get(new_id)
                            loaded_messages = store.get_messages(new_id)
                            harness.load_messages(loaded_messages)
                            console.print(
                                f"[dim]Loaded session {sess.id[:12]}"
                                f" ({len(loaded_messages)} messages)[/dim]",
                            )
                        continue

                user_msg = _build_user_message(
                    user_input, image_paths, audio_paths, video_paths
                )
                store.append(sess.id, user_msg)
                image_paths = []
                audio_paths = []
                video_paths = []

                content_buffer: list[str] = []
                status_ctx: Status | None = None
                try:
                    async for event in runtime.prompt(user_msg, timeout=loop_timeout):
                        if isinstance(event, ModelRequestEvent):
                            if status_ctx is None:
                                status_ctx = console.status("[dim]Thinking...[/dim]")
                                status_ctx.start()

                        elif isinstance(event, ModelResponseEvent):
                            if status_ctx is not None:
                                status_ctx.stop()
                                status_ctx = None
                            if event.delta:
                                content_buffer.append(event.content)
                                console.print(event.content, end="")
                            else:
                                if event.content or event.tool_calls:
                                    store.append(
                                        sess.id,
                                        AgentMessage(
                                            role=MessageRole.ASSISTANT,
                                            content=event.content,
                                            tool_calls=event.tool_calls,
                                        ),
                                    )
                                console.print()

                        elif isinstance(event, ToolExecutionEvent):
                            if status_ctx is not None:
                                status_ctx.stop()
                                status_ctx = None
                            repl.display_tool_event(event)
                            store.append(
                                sess.id,
                                AgentMessage(
                                    role=MessageRole.TOOL,
                                    content=event.result.content,
                                    tool_call_id=event.result.tool_call_id,
                                    name=event.tool_call.name,
                                ),
                            )

                        elif isinstance(event, ErrorEvent):
                            if status_ctx is not None:
                                status_ctx.stop()
                                status_ctx = None
                            console.print(f"[red]Error: {event.error}[/red]")
                except (KeyboardInterrupt, asyncio.CancelledError):
                    harness.cancel()
                    console.print("\n[yellow]Turn cancelled by user.[/yellow]")
                finally:
                    if status_ctx is not None:
                        status_ctx.stop()

                console.print()
    finally:
        if wt_session is not None and wt_session.info is not None:
            diff_stat = wt_session.get_diff_stat()
            if diff_stat:
                branch = wt_session.info.branch_name
                console.print(
                    f"[yellow]Worktree changes kept on branch '{branch}':[/yellow]\n"
                    f"{diff_stat}"
                )
                wt_session.cleanup(keep_branch=True)
            else:
                wt_session.cleanup(keep_branch=False)


# ── Diagnostics & Management Subcommands ─────────────────────────────────


@app.command()
def doctor(
    workspace: str = typer.Option(
        "",
        "--workspace",
        "-w",
        help="Optional project workspace to inspect",
    ),
) -> None:
    """Inspect AgentsX environment, shell, providers, skills, MCP, and plugins."""
    settings = get_settings()
    ws_path = Path(workspace).resolve() if workspace else Path.cwd()
    shell_exe, shell_flags = resolve_shell()
    sandbox_status = detect_sandbox_backend()
    skills = discover_md_skills(ws_path)
    cmds = discover_commands(ws_path)
    mcp_configs = load_mcp_configs(ws_path)
    exts = discover_extensions(project_dir=ws_path)
    saved_count = len(SavedRulesStore().list())
    sched_count = len(ScheduleStore().list_jobs())

    key_present = any(
        [
            settings.api_key,
            settings.openai_api_key,
            settings.anthropic_api_key,
            settings.gemini_api_key,
            settings.deepseek_api_key,
            settings.groq_api_key,
            settings.openrouter_api_key,
            settings.qwen_api_key,
        ]
    )

    table = Table(title="AgentsX Doctor")
    table.add_column("Component")
    table.add_column("Status")
    table.add_row("Python", sys.version.split()[0])
    table.add_row("Workspace", str(ws_path))
    table.add_row("Default Model", settings.model_name)
    table.add_row(
        "API Key Configured", "yes" if key_present else "no (set AGENTSX_*_API_KEY)"
    )
    table.add_row("Shell", f"{shell_exe} {' '.join(shell_flags)}")
    table.add_row(
        "OS Sandbox",
        f"{sandbox_status.backend} ({sandbox_status.detail})",
    )
    table.add_row("AgentSkills (SKILL.md)", str(len(skills)))
    table.add_row("Custom Commands (.md)", str(len(cmds)))
    table.add_row("MCP Servers Configured", str(len(mcp_configs)))
    table.add_row("Extensions Discovered", str(len(exts)))
    table.add_row("Saved Approval Rules", str(saved_count))
    table.add_row("Scheduled Tasks", str(sched_count))
    console.print(table)


@sessions_app.command("list")
def sessions_list(
    backend: str = typer.Option("jsonl", "--backend", "-b"),
) -> None:
    """List persisted sessions."""
    store = create_session_store(backend=backend)
    text, _ = commands.cmd_sessions(store, "")
    console.print(text)


@sessions_app.command("show")
def sessions_show(
    session_id: str = typer.Argument(...),
    backend: str = typer.Option("jsonl", "--backend", "-b"),
) -> None:
    """Show details for a session."""
    store = create_session_store(backend=backend)
    text, _ = commands.cmd_session_show(store, "", session_id)
    console.print(text)


@sessions_app.command("search")
def sessions_search(
    query: str = typer.Argument(...),
    backend: str = typer.Option("jsonl", "--backend", "-b"),
) -> None:
    """Search across persisted sessions."""
    store = create_session_store(backend=backend)
    console.print(commands.cmd_search(store, query))


@sessions_app.command("export")
def sessions_export(
    session_id: str = typer.Argument(...),
    output: str = typer.Option("", "--output", "-o"),
    backend: str = typer.Option("jsonl", "--backend", "-b"),
) -> None:
    """Export a session to Markdown or JSON."""
    store = create_session_store(backend=backend)
    try:
        msgs = store.get_messages(session_id)
    except SessionError as exc:
        console.print(f"[red]Error: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    console.print(commands.cmd_export(msgs, session_id, output))


@sessions_app.command("delete")
def sessions_delete(
    session_id: str = typer.Argument(...),
    backend: str = typer.Option("jsonl", "--backend", "-b"),
) -> None:
    """Delete a session."""
    store = create_session_store(backend=backend)
    text, _ = commands.cmd_delete(store, "", session_id)
    console.print(text)


@skills_app.command("list")
def skills_list(
    workspace: str = typer.Option("", "--workspace", "-w"),
) -> None:
    """List discovered SKILL.md AgentSkills."""
    ws = Path(workspace).resolve() if workspace else Path.cwd()
    skills = discover_md_skills(ws)
    if not skills:
        console.print("No AgentSkills discovered.")
        return
    for sk in skills:
        console.print(
            f"- {sk.name} (v{sk.version}): {sk.description} [{sk.source_path}]"
        )


@skills_app.command("inspect")
def skills_inspect(
    name: str = typer.Argument(...),
    workspace: str = typer.Option("", "--workspace", "-w"),
) -> None:
    """Print full details and instructions for a skill."""
    ws = Path(workspace).resolve() if workspace else Path.cwd()
    skills = {s.name: s for s in discover_md_skills(ws)}
    sk = skills.get(name)
    if sk is None:
        console.print(f"[red]Skill '{name}' not found.[/red]")
        raise typer.Exit(code=1)
    console.print(
        f"# {sk.name} (v{sk.version})\nSource: {sk.source_path}\n\n{sk.instructions}"
    )


def _resolve_install_root(scope: str, workspace: str) -> Path:
    """Resolve `.agentsx` directory for project or global scope."""
    if scope.strip().lower() == "global":
        return Path.home() / ".agentsx"
    base = Path(workspace).resolve() if workspace else Path.cwd()
    return base / ".agentsx"


def _check_skill_install_safety(target: Path, *, force: bool) -> None:
    """Audit candidate skill path before copying into local .agentsx/skills."""
    if force:
        return
    report = SecurityAuditor().audit_path(target, include_all_python=True)
    if not report.passed():
        console.print(
            "[red]Security audit blocked installation due to high-risk "
            "patterns (use --force to override):[/red]"
        )
        for finding in report.findings:
            console.print(
                f"  - [{finding.severity.value}] {finding.rule_id} "
                f"{finding.file_path}:{finding.line} — {finding.message}"
            )
        raise typer.Exit(code=1)


@skills_app.command("install")
def skills_install(
    source: str = typer.Argument(..., help="Local folder/file or git repository URL"),
    name: str = typer.Option("", "--name", "-n", help="Target skill name override"),
    scope: str = typer.Option("project", "--scope", help="project or global"),
    workspace: str = typer.Option("", "--workspace", "-w"),
    force: bool = typer.Option(
        False,
        "--force",
        help="Install even if SecurityAuditor detects high-risk patterns",
    ),
) -> None:
    """Install a SKILL.md bundle or Python skill from local path or git URL."""
    dest_base = _resolve_install_root(scope, workspace) / "skills"
    dest_base.mkdir(parents=True, exist_ok=True)

    is_git = source.startswith(("http://", "https://", "git@")) or source.endswith(
        ".git"
    )
    if is_git:
        with tempfile.TemporaryDirectory() as tmp_dir:
            repo_dir = Path(tmp_dir) / "repo"
            proc = subprocess.run(
                ["git", "clone", "--depth", "1", source, str(repo_dir)],
                check=False,
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                console.print(f"[red]Git clone failed: {proc.stderr.strip()}[/red]")
                raise typer.Exit(code=1)
            skill_md = repo_dir / "SKILL.md"
            if skill_md.is_file():
                src_dir = repo_dir
            else:
                candidates = list(repo_dir.glob("*/SKILL.md"))
                if not candidates:
                    console.print("[red]No SKILL.md found in repository.[/red]")
                    raise typer.Exit(code=1)
                src_dir = candidates[0].parent
            _check_skill_install_safety(src_dir, force=force)
            target_name = name.strip() or (
                src_dir.name
                if src_dir != repo_dir
                else Path(source.rstrip("/")).stem or "installed-skill"
            )
            target_dir = dest_base / target_name
            if target_dir.exists():
                shutil.rmtree(target_dir)
            shutil.copytree(
                src_dir,
                target_dir,
                ignore=shutil.ignore_patterns(".git"),
            )
            console.print(f"Installed skill '{target_name}' to {target_dir}")
            return

    src_path = Path(source).expanduser().resolve()
    if not src_path.exists():
        console.print(f"[red]Source path not found: {source}[/red]")
        raise typer.Exit(code=1)

    _check_skill_install_safety(src_path, force=force)

    if src_path.is_dir():
        target_name = name.strip() or src_path.name
        target_dir = dest_base / target_name
        if target_dir.exists():
            shutil.rmtree(target_dir)
        shutil.copytree(src_path, target_dir)
        console.print(f"Installed skill '{target_name}' to {target_dir}")
        return

    if src_path.suffix == ".py":
        target_file = dest_base / (
            f"{name.strip()}.py" if name.strip() else src_path.name
        )
        shutil.copy2(src_path, target_file)
        console.print(f"Installed Python skill to {target_file}")
        return

    target_name = name.strip() or src_path.parent.name or "custom-skill"
    target_dir = dest_base / target_name
    target_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_path, target_dir / "SKILL.md")
    console.print(f"Installed skill '{target_name}' to {target_dir}")


@skills_app.command("remove")
def skills_remove(
    name: str = typer.Argument(...),
    scope: str = typer.Option("project", "--scope", help="project or global"),
    workspace: str = typer.Option("", "--workspace", "-w"),
) -> None:
    """Remove an installed AgentSkill from project or global skills directory."""
    dest_base = _resolve_install_root(scope, workspace) / "skills"
    target_dir = dest_base / name
    target_py = dest_base / f"{name}.py"
    if target_dir.is_dir():
        shutil.rmtree(target_dir)
        console.print(f"Removed skill directory {target_dir}")
        return
    if target_py.is_file():
        target_py.unlink()
        console.print(f"Removed Python skill {target_py}")
        return
    console.print(f"[red]Skill '{name}' not found in {dest_base}[/red]")
    raise typer.Exit(code=1)


@mcp_app.command("list")
def mcp_list(
    workspace: str = typer.Option("", "--workspace", "-w"),
) -> None:
    """List configured MCP servers from global and project mcp.json."""
    ws = Path(workspace).resolve() if workspace else Path.cwd()
    configs = load_mcp_configs(ws)
    if not configs:
        console.print("No MCP servers configured.")
        return
    for name, cfg in configs.items():
        target = (
            cfg.url if cfg.url else f"{cfg.command} {' '.join(cfg.args or [])}".strip()
        )
        console.print(f"- {name} [{cfg.transport}]: {target}")


@mcp_app.command("check")
def mcp_check(
    workspace: str = typer.Option("", "--workspace", "-w"),
) -> None:
    """Connect to configured MCP servers, report tools, and disconnect."""
    ws = Path(workspace).resolve() if workspace else Path.cwd()
    configs = load_mcp_configs(ws)
    if not configs:
        console.print("No MCP servers configured.")
        return

    async def _run_check() -> None:
        mgr = MCPManager()
        reg = ToolRegistry()
        try:
            await mgr.connect_all(reg, configs)
            for st in mgr.get_statuses():
                if st.connected:
                    console.print(
                        f"[green]✓[/green] {st.name} [{st.transport}]: "
                        f"{len(st.tool_names)} tool(s)"
                    )
                else:
                    console.print(
                        f"[red]✗[/red] {st.name} [{st.transport}]: {st.error}"
                    )
        finally:
            await mgr.disconnect_all()

    asyncio.run(_run_check())


@mcp_app.command("add")
def mcp_add(
    name: str = typer.Argument(..., help="Server identifier"),
    target: str = typer.Argument(
        ..., help="Executable command (stdio) or HTTP/SSE URL"
    ),
    args: list[str] | None = typer.Option(  # noqa: B008
        None,
        "--arg",
        "-a",
        help="Command argument (repeatable, stdio transport)",
    ),
    transport: str = typer.Option(
        "stdio", "--transport", "-t", help="stdio, http, or sse"
    ),
    env: list[str] | None = typer.Option(  # noqa: B008
        None,
        "--env",
        "-e",
        help="Environment variable KEY=VALUE (repeatable)",
    ),
    scope: str = typer.Option("project", "--scope", help="project or global"),
    workspace: str = typer.Option("", "--workspace", "-w"),
) -> None:
    """Register an MCP server into `.agentsx/mcp.json`."""
    mcp_path = _resolve_install_root(scope, workspace) / "mcp.json"
    mcp_path.parent.mkdir(parents=True, exist_ok=True)
    data: dict[str, Any] = {"mcpServers": {}}
    if mcp_path.is_file():
        try:
            loaded = json.loads(mcp_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except json.JSONDecodeError:
            data = {"mcpServers": {}}
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        servers = {}
        data["mcpServers"] = servers

    norm_transport = transport.strip().lower()
    if norm_transport in ("http", "sse") or target.startswith(("http://", "https://")):
        entry: dict[str, Any] = {
            "url": target,
            "transport": "sse" if norm_transport == "sse" else "http",
        }
    else:
        entry = {"command": target, "args": list(args or [])}
        if env:
            env_map: dict[str, str] = {}
            for pair in env:
                if "=" in pair:
                    k, v = pair.split("=", 1)
                    env_map[k] = v
            if env_map:
                entry["env"] = env_map

    servers[name] = entry
    mcp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    console.print(f"Added MCP server '{name}' to {mcp_path}")


@mcp_app.command("remove")
def mcp_remove(
    name: str = typer.Argument(...),
    scope: str = typer.Option("project", "--scope", help="project or global"),
    workspace: str = typer.Option("", "--workspace", "-w"),
) -> None:
    """Remove a configured MCP server from `.agentsx/mcp.json`."""
    mcp_path = _resolve_install_root(scope, workspace) / "mcp.json"
    if not mcp_path.is_file():
        console.print(f"[red]No mcp.json found at {mcp_path}[/red]")
        raise typer.Exit(code=1)
    try:
        data = json.loads(mcp_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        console.print(f"[red]Invalid mcp.json: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    servers = data.get("mcpServers", {})
    if not isinstance(servers, dict) or name not in servers:
        console.print(f"[red]MCP server '{name}' not found in {mcp_path}[/red]")
        raise typer.Exit(code=1)
    del servers[name]
    mcp_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    console.print(f"Removed MCP server '{name}' from {mcp_path}")


@plugins_app.command("list")
def plugins_list(
    workspace: str = typer.Option("", "--workspace", "-w"),
) -> None:
    """List discovered extensions and plugins."""
    ws = Path(workspace).resolve() if workspace else Path.cwd()
    exts = discover_extensions(project_dir=ws)
    if not exts:
        console.print("No plugins/extensions discovered.")
        return
    for name in exts:
        console.print(f"- {name}")


@schedule_app.command("list")
def schedule_list() -> None:
    """List scheduled recurring and one-shot tasks."""
    console.print(commands.cmd_schedule_list())


@schedule_app.command("add")
def schedule_add(
    name: str = typer.Option(..., "--name", "-n"),
    prompt: str = typer.Option(..., "--prompt", "-p"),
    cron: str = typer.Option("", "--cron", "-c"),
    delay: int = typer.Option(0, "--delay", "-d"),
    workspace: str = typer.Option("", "--workspace", "-w"),
    model: str = typer.Option("", "--model", "-m"),
    mode: str = typer.Option("safe", "--mode"),
    notify_url: list[str] | None = typer.Option(  # noqa: B008
        None,
        "--notify-url",
        help="Webhook or file:// notification URL (repeatable)",
    ),
    notify_os: bool = typer.Option(
        False,
        "--notify-os",
        help="Send a desktop OS notification on completion",
    ),
) -> None:
    """Add a recurring cron or one-shot delayed scheduled task."""
    store = ScheduleStore()
    ws = str(Path(workspace).resolve()) if workspace else ""
    try:
        job = store.add(
            name=name,
            prompt=prompt,
            cron=cron,
            delay_seconds=delay,
            workspace=ws,
            model_name=model,
            mode=mode,
            notify_urls=list(notify_url or []),
            notify_os=notify_os,
        )
    except ValueError as exc:
        console.print(f"[red]Error: {exc}[/red]")
        raise typer.Exit(code=1) from exc
    console.print(f"Created job {job.id} ({job.name}), next_run_at={job.next_run_at}")


@schedule_app.command("enable")
def schedule_enable(job_id: str = typer.Argument(...)) -> None:
    """Enable a paused scheduled task."""
    job = ScheduleStore().set_enabled(job_id, True)
    if job is None:
        console.print(f"[red]Job '{job_id}' not found.[/red]")
        raise typer.Exit(code=1)
    console.print(f"Enabled {job.id} ({job.name}), next_run_at={job.next_run_at}")


@schedule_app.command("disable")
def schedule_disable(job_id: str = typer.Argument(...)) -> None:
    """Pause a scheduled task."""
    job = ScheduleStore().set_enabled(job_id, False)
    if job is None:
        console.print(f"[red]Job '{job_id}' not found.[/red]")
        raise typer.Exit(code=1)
    console.print(f"Disabled {job.id} ({job.name})")


@schedule_app.command("remove")
def schedule_remove(job_id: str = typer.Argument(...)) -> None:
    """Remove a scheduled task."""
    if not ScheduleStore().remove(job_id):
        console.print(f"[red]Job '{job_id}' not found.[/red]")
        raise typer.Exit(code=1)
    console.print(f"Removed job {job_id}")


@schedule_app.command("run")
def schedule_run(job_id: str = typer.Argument(...)) -> None:
    """Trigger a scheduled task immediately."""
    runner = SchedulerRunner()
    ok, output = asyncio.run(runner.run_job(job_id))
    if not ok:
        console.print(f"[red]Job failed: {output}[/red]")
        raise typer.Exit(code=1)
    console.print(output)


@schedule_app.command("daemon")
def schedule_daemon(
    interval: float = typer.Option(15.0, "--interval", "-i"),
) -> None:
    """Run the cross-platform foreground scheduler daemon."""
    runner = SchedulerRunner()
    console.print(f"Starting AgentsX scheduler daemon (interval={interval}s)...")
    try:
        asyncio.run(runner.run_daemon(poll_interval=interval))
    except KeyboardInterrupt:
        console.print("\nScheduler daemon stopped.")


@app.command("eval")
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
            console.print(f"Recommended best model: [green]{matrix.best_model}[/green]")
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


async def _inspect_mcp_files(
    mcp_files: list[Path],
    base_dir: Path,
) -> tuple[list[AuditFinding], dict[str, dict[str, object]]]:
    """Connect to configured MCP servers to inspect live tools/list schemas."""
    auditor = SecurityAuditor()
    findings: list[AuditFinding] = []
    discovered_tools: dict[str, dict[str, object]] = {}

    for mf in mcp_files:
        if mf.name not in ("mcp.json", ".mcp.json") or not mf.is_file():
            continue
        try:
            rel = mf.resolve().relative_to(base_dir.resolve()).as_posix()
        except ValueError:
            rel = mf.resolve().as_posix()
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        servers = data.get("mcpServers")
        if not isinstance(servers, dict):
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
            server_cfg = MCPServerConfig(
                command=command,
                args=[str(a) for a in raw_args] if isinstance(raw_args, list) else None,
                env=(
                    {str(k): str(v) for k, v in raw_env.items()}
                    if isinstance(raw_env, dict)
                    else None
                ),
                timeout=float(cfg.get("timeout", 15.0)),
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
    changed_only: bool = False,
    base_ref: str = "",
    inspect_mcp: bool = False,
    lock: bool = False,
    verify_lock: bool = False,
) -> tuple[AuditReport, Path | None]:
    """Run SecurityAuditor plus optional installed discovery, live MCP, and lock."""
    auditor = SecurityAuditor()
    installed_targets = []
    if installed:
        installed_targets = discover_installed_agent_configs(project_dir=Path.cwd())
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
        mcp_files = [
            fp for fp in discovered_files if fp.name in ("mcp.json", ".mcp.json")
        ]
        mcp_findings, mcp_tools = asyncio.run(_inspect_mcp_files(mcp_files, scan_root))
        extra_findings.extend(mcp_findings)

    lock_saved_path: Path | None = None
    if not installed and resolved_is_dir(target_path):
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
    return final_report, lock_saved_path


def resolved_is_dir(target: Path) -> bool:
    """Return True when *target* resolves to an existing directory."""
    try:
        return target.resolve().is_dir()
    except OSError:
        return False


@app.command("audit")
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
        help="Auto-discover and audit installed Claude/Cursor/Codex/AgentsX configs",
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
        help="Fail if extension hashes or MCP tool schemas drifted from lockfile",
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
) -> None:
    """Audit SKILL.md, commands, scripts, .py skills, AGENTS.md, and mcp.json."""
    report, lock_path = _run_security_audit(
        Path(target),
        installed=installed,
        changed_only=changed_only,
        base_ref=base_ref,
        inspect_mcp=inspect_mcp,
        lock=lock,
        verify_lock=verify_lock,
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
        if not report.findings:
            suppressed_msg = (
                f" ({report.suppressed_count} suppressed)"
                if report.suppressed_count
                else ""
            )
            console.print(
                f"[green]Audit clean:[/green] scanned {report.scanned_files} file(s), "
                f"0 findings{suppressed_msg}."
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


@app.command("record")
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


@app.command("replay")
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
        help="Write standalone HTML diff report to file",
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
    fork_provider = create_provider(model_name=target_model) if fork_at > 0 else None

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
                if isinstance(ev, ModelResponseEvent) and not ev.delta and ev.content:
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
                render_fork_diff_html(summary, cassette),
                encoding="utf-8",
            )
            console.print(f"[dim]HTML diff report saved to {html_path}[/dim]")
        if diff:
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
                f"${summary.original_cost_usd:.6f} -> ${summary.forked_cost_usd:.6f}",
            )
            console.print(diff_table)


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


@app.command("gate")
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
    json_output: bool = typer.Option(False, "--json", help="Print JSON gate report"),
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
) -> None:
    """Run unified AI-repo CI gate: skill/MCP audit + replay regression eval."""
    ws = Path(workspace).resolve()
    audit_report, _ = _run_security_audit(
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
            matrix_report = asyncio.run(eval_runner.run_matrix(eval_cases, model_list))
            eval_ok = all(
                r.report.passed_cases == r.report.total_cases
                for r in matrix_report.rows
            )
            if matrix_report.rows:
                curr_pass_rate = sum(
                    r.report.pass_rate for r in matrix_report.rows
                ) / len(matrix_report.rows)
                curr_cost_usd = sum(r.report.total_cost_usd for r in matrix_report.rows)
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

    payload: dict[str, Any] = {
        "passed": overall_ok,
        "audit": audit_report.to_dict(),
        "eval": (
            dataclasses.asdict(eval_report)
            if eval_report is not None
            else (
                dataclasses.asdict(matrix_report) if matrix_report is not None else None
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


@app.command("proxy")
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
        help="Destination TrajectoryCassette JSON path",
    ),
    host: str = typer.Option("127.0.0.1", "--host", help="Bind host"),
    port: int = typer.Option(8787, "--port", "-p", help="Local listening port"),
) -> None:
    """Run a local HTTP recording proxy for any external OpenAI/Anthropic agent."""
    save_path = Path(cassette).resolve()

    async def _serve() -> None:
        server = CassetteProxyServer(upstream, save_path, host=host, port=port)
        await server.start()
        console.print(
            f"[green]AgentsX recording proxy listening on {server.url}[/green]"
        )
        console.print(
            f"Set [cyan]OPENAI_BASE_URL={server.url}/v1[/cyan] or "
            f"[cyan]ANTHROPIC_BASE_URL={server.url}[/cyan]"
        )
        console.print(f"[dim]Press Ctrl+C to stop and save {save_path}[/dim]")
        try:
            await asyncio.Event().wait()
        finally:
            await server.stop()

    try:
        asyncio.run(_serve())
    except KeyboardInterrupt:
        console.print(f"[dim]Proxy stopped; cassette saved to {save_path}[/dim]")


@app.command("import-trace")
def import_trace_cmd(
    trace_file: str = typer.Argument(..., help="Path to OTLP .otlp.json trace file"),
    cassette: str = typer.Option(
        ".agentsx/cassettes/imported.json",
        "--cassette",
        "-c",
        help="Destination TrajectoryCassette JSON path",
    ),
) -> None:
    """Convert an OpenTelemetry (.otlp.json) trace into a replayable cassette."""
    src = Path(trace_file)
    if not src.is_file():
        console.print(f"[red]Trace file not found: {trace_file}[/red]")
        raise typer.Exit(code=1)

    payload = json.loads(src.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        console.print("[red]Invalid OTLP JSON root object.[/red]")
        raise typer.Exit(code=1)

    loaded = TrajectoryCassette.from_otlp(payload)
    out_path = loaded.save(Path(cassette))
    console.print(
        f"[green]Imported {len(loaded.steps)} step(s)[/green] "
        f"(model={loaded.model_id}) -> {out_path}"
    )
