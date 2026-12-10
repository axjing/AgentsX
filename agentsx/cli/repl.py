"""Interactive REPL for AgentsX chat.

Contains the display and command-handling logic for the
interactive chat session.
"""

import difflib
import inspect
import logging
from collections.abc import Callable, Iterable
from pathlib import Path

from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from rich.console import Console
from rich.panel import Panel

from agentsx.cli import commands
from agentsx.discovery.models import DiscoveredCommand, DiscoveredSkill
from agentsx.extensions.api import ExtensionAPI
from agentsx.protocol.events import ToolExecutionEvent
from agentsx.protocol.messages import AgentMessage, MessageRole, ToolCall
from agentsx.security.path_guard import resolve_workspace_path
from agentsx.session.protocol import SessionBackend
from agentsx.session.snapshot import SessionSnapshot
from agentsx.tools import ToolRegistry
from agentsx.tools.builtin.mcp import MCPManager
from agentsx.workspace.file_tree import FileTreeIndex

console = Console()
logger = logging.getLogger(__name__)

_BUILTIN_SLASH_COMMANDS = (
    "/help",
    "/status",
    "/cost",
    "/model",
    "/compact",
    "/memory",
    "/distill",
    "/plan",
    "/verify",
    "/undo",
    "/revert",
    "/skills",
    "/mcp",
    "/plugins",
    "/tools",
    "/schedule",
    "/search",
    "/export",
    "/sessions",
    "/new",
    "/branch",
    "/title",
    "/clear",
    "/exit",
    "/quit",
)


class ReplCompleter(Completer):
    """Provides slash-command and ``@file`` workspace path completion."""

    def __init__(
        self,
        workspace: Path | None = None,
        custom_commands: list[DiscoveredCommand] | None = None,
        plugin_commands: list[str] | None = None,
    ) -> None:
        self._workspace = workspace or Path.cwd()
        self._commands = sorted(
            set(_BUILTIN_SLASH_COMMANDS)
            | {f"/{c.name}" for c in (custom_commands or [])}
            | {f"/{name}" for name in (plugin_commands or [])}
        )
        self._files_cache: list[str] | None = None

    def _get_files(self) -> list[str]:
        if self._files_cache is None:
            idx = FileTreeIndex(root=self._workspace, max_depth=3)
            raw = idx.find_files("*")
            rels: list[str] = []
            for p_str in raw[:300]:
                try:
                    rels.append(Path(p_str).relative_to(self._workspace).as_posix())
                except ValueError:
                    continue
            self._files_cache = sorted(rels)
        return self._files_cache

    def get_completions(
        self,
        document: Document,
        complete_event: CompleteEvent,
    ) -> Iterable[Completion]:
        text = document.text_before_cursor
        if text.startswith("/") and " " not in text:
            return [
                Completion(cmd, start_position=-len(text))
                for cmd in self._commands
                if cmd.startswith(text.lower())
            ]
        at_idx = text.rfind("@")
        if at_idx != -1 and (at_idx == 0 or text[at_idx - 1].isspace()):
            prefix = text[at_idx + 1 :]
            if " " not in prefix:
                return [
                    Completion(rel, start_position=-len(prefix))
                    for rel in self._get_files()
                    if prefix.lower() in rel.lower()
                ]
        return []


def render_approval_preview(tc: ToolCall, max_lines: int = 30) -> str:
    """Build a unified diff preview for mutating file tool calls."""
    raw_path = tc.arguments.get("path")
    if not isinstance(raw_path, str) or not raw_path:
        return ""
    target = resolve_workspace_path(raw_path)

    if tc.name == "tool_file_edit":
        old_s = str(tc.arguments.get("old_string", ""))
        new_s = str(tc.arguments.get("new_string", ""))
        if target.is_file():
            orig = target.read_text(encoding="utf-8", errors="replace")
            if old_s in orig:
                updated = orig.replace(old_s, new_s, 1)
                diff = list(
                    difflib.unified_diff(
                        orig.splitlines(keepends=True),
                        updated.splitlines(keepends=True),
                        fromfile=f"a/{raw_path}",
                        tofile=f"b/{raw_path}",
                        n=2,
                    )
                )
                return "".join(diff[:max_lines]).strip()
        diff = list(
            difflib.unified_diff(
                old_s.splitlines(keepends=True),
                new_s.splitlines(keepends=True),
                fromfile=f"a/{raw_path}",
                tofile=f"b/{raw_path}",
            )
        )
        return "".join(diff[:max_lines]).strip()

    if tc.name == "tool_file_write":
        new_content = str(tc.arguments.get("content", ""))
        old_lines = (
            target.read_text(encoding="utf-8", errors="replace").splitlines(
                keepends=True
            )
            if target.is_file()
            else []
        )
        diff = list(
            difflib.unified_diff(
                old_lines,
                new_content.splitlines(keepends=True),
                fromfile=f"a/{raw_path}",
                tofile=f"b/{raw_path}",
                n=2,
            )
        )
        return "".join(diff[:max_lines]).strip()

    if tc.name == "tool_file_delete":
        return f"--- {raw_path} (will be deleted)"

    return ""


def display_tool_event(event: ToolExecutionEvent) -> None:
    """Print a tool-execution event to the console."""
    tc = event.tool_call
    tr = event.result
    prefix = "[green]✓[/green]" if not tr.is_error else "[red]✗[/red]"
    args_str = ", ".join(f"{k}={v!r}" for k, v in tc.arguments.items())
    snippet = tr.content[:300]
    if len(tr.content) > 300:
        snippet += " ..."
    console.print(
        Panel(
            f"[dim]{args_str}[/dim]\n{snippet}",
            title=f"{prefix} {tc.name}",
            border_style="green" if not tr.is_error else "red",
        ),
    )


def resolve_custom_command(
    cmd: str,
    discovered_commands: list[DiscoveredCommand],
) -> str | None:
    """Expand a discovered markdown slash command into a prompt, if matched."""
    parts = cmd.strip().split(maxsplit=1)
    if not parts or not parts[0].startswith("/"):
        return None
    name = parts[0][1:].lower()
    args = parts[1].strip() if len(parts) > 1 else ""
    for dc in discovered_commands:
        if dc.name.lower() == name:
            body = dc.instructions
            if "$ARGUMENTS" in body:
                return body.replace("$ARGUMENTS", args)
            if args:
                return f"{body}\n\nArguments: {args}"
            return body
    return None


async def try_plugin_command(
    cmd: str,
    extensions: ExtensionAPI | None,
) -> bool:
    """Invoke a plugin-registered slash command if matched."""
    if extensions is None:
        return False
    parts = cmd.strip().split(maxsplit=1)
    if not parts or not parts[0].startswith("/"):
        return False
    name = parts[0][1:].lower()
    args = parts[1].strip() if len(parts) > 1 else ""
    registered = extensions.get_registered_commands()
    spec = registered.get(name)
    if spec is None:
        return False
    res = spec.handler(args)
    if inspect.isawaitable(res):
        res = await res
    if res:
        console.print(str(res))
    return True


def handle_command(
    cmd: str,
    messages: list[AgentMessage],
    store: SessionBackend | None = None,
    session_id: str = "",
    model_name: str = "unknown",
    token_stats: dict[str, int] | None = None,
    clear_fn: Callable[[], None] | None = None,
    snapshot_pop_fn: Callable[[], SessionSnapshot | None] | None = None,
    skills: list[DiscoveredSkill] | None = None,
    extensions: ExtensionAPI | None = None,
    tools: ToolRegistry | None = None,
    mcp_manager: MCPManager | None = None,
    max_budget: float = 0.0,
    workspace_root: Path | None = None,
) -> tuple[str | None, str]:
    """Process a slash command typed by the user.

    Args:
        cmd: The raw command line.
        messages: Current conversation messages (modified in-place for /clear).
        store: SessionStore instance (required for session commands).
        session_id: Current session ID.
        model_name: Current model name (passed to /new for correct session metadata).
        token_stats: Optional cumulative token statistics.
        clear_fn: Optional callback (e.g. ``AgentHarness.clear_history``)
            invoked for ``/clear``.

    Returns:
        (new_session_id, new_model_name) or (None, current_model).
    """
    parts = cmd.split()
    command = parts[0].lower()

    if command in ("/exit", "/quit"):
        raise SystemExit(0)

    if command == "/help":
        console.print(commands.cmd_help())
        return None, model_name

    if command == "/skills":
        if not skills:
            console.print("No AgentSkills discovered.")
        else:
            lines = ["Discovered AgentSkills:"]
            for sk in skills:
                lines.append(f"  - {sk.name}: {sk.description} ({sk.source_path})")
            console.print("\n".join(lines))
        return None, model_name

    if command == "/mcp":
        statuses = mcp_manager.get_statuses() if mcp_manager is not None else []
        if not statuses:
            console.print("No MCP servers configured or connected.")
        else:
            lines = ["MCP Servers:"]
            for st in statuses:
                state = "connected" if st.connected else f"error: {st.error}"
                lines.append(
                    f"  - {st.name} [{st.transport}] ({state}, "
                    f"{len(st.tool_names)} tools)"
                )
            console.print("\n".join(lines))
        return None, model_name

    if command == "/plugins":
        if extensions is None or not extensions.loaded_extensions:
            console.print("No plugins/extensions loaded.")
        else:
            lines = ["Loaded Extensions:"]
            for ext_name in extensions.loaded_extensions:
                lines.append(f"  - {ext_name}")
            ext_cmds = extensions.get_registered_commands()
            if ext_cmds:
                lines.append("Plugin Commands:")
                for cname, cspec in ext_cmds.items():
                    lines.append(f"  /{cname}: {cspec.description}")
            console.print("\n".join(lines))
        return None, model_name

    if command == "/tools":
        if tools is None:
            console.print("Tools disabled.")
        else:
            grouped = tools.list_toolsets()
            lines = ["Active Tools:"]
            for ts_name, ts_list in sorted(grouped.items()):
                names = ", ".join(t.name for t in ts_list)
                lines.append(f"  [{ts_name}] {names}")
            console.print("\n".join(lines))
        return None, model_name

    if command == "/schedule":
        console.print(commands.cmd_schedule_list())
        return None, model_name

    if command == "/export":
        out_path = parts[1].strip() if len(parts) > 1 else ""
        console.print(commands.cmd_export(messages, session_id, out_path))
        return None, model_name

    if command == "/clear":
        if clear_fn is not None:
            clear_fn()
        else:
            messages[:] = [m for m in messages if m.role == MessageRole.SYSTEM]
        console.print("[dim]History cleared.[/dim]")
        return None, model_name

    if command in ("/status", "/info"):
        if token_stats is not None:
            msg = commands.cmd_status(
                session_id=session_id,
                model_name=model_name,
                messages=messages,
                token_stats=token_stats,
            )
        else:
            msg = commands.cmd_status(
                session_id=session_id,
                model_name=model_name,
                messages=messages,
            )
        console.print(msg)
        return None, model_name

    if command == "/cost":
        console.print(commands.cmd_cost(model_name, token_stats, max_budget=max_budget))
        return None, model_name

    if command == "/verify":
        msg = commands.cmd_verify()
        console.print(msg)
        return None, model_name

    if command == "/undo":
        snap = snapshot_pop_fn() if snapshot_pop_fn is not None else None
        console.print(commands.cmd_undo(snap))
        return None, model_name

    if command == "/memory":
        action = parts[1].lower() if len(parts) > 1 else "show"
        msg = (
            commands.cmd_memory(action=action, workspace_root=workspace_root)
            if workspace_root is not None
            else commands.cmd_memory(action=action)
        )
        console.print(msg)
        return None, model_name

    if command == "/plan":
        action = parts[1].lower() if len(parts) > 1 else "view"
        msg = commands.cmd_plan(action=action)
        console.print(msg)
        return None, model_name

    if command == "/model":
        target = parts[1].strip() if len(parts) > 1 else ""
        msg, new_model = commands.cmd_model(model_name, target)
        console.print(msg)
        return None, new_model

    # ── Session commands ─────────────────────────────────────────────
    if store is None:
        console.print("[yellow]Session store not available.[/yellow]")
        return None, model_name

    if command == "/search":
        query = " ".join(parts[1:]) if len(parts) > 1 else ""
        console.print(commands.cmd_search(store, query))
        return None, model_name

    if command in ("/revert", "/rollback"):
        reason = " ".join(parts[1:]) if len(parts) > 1 else ""
        snap = snapshot_pop_fn() if snapshot_pop_fn is not None else None
        msg, new_id = commands.cmd_revert(
            store,
            session_id,
            messages,
            reason=reason,
            snapshot=snap,
        )
        console.print(msg)
        return new_id, model_name

    if command == "/sessions":
        msg, _ = commands.cmd_sessions(store, session_id)
        console.print(msg)
        return None, model_name

    if command == "/session" and len(parts) >= 3 and parts[1] == "show":
        msg, _ = commands.cmd_session_show(store, session_id, parts[2])
        console.print(msg)
        return None, model_name

    if command == "/session" and len(parts) >= 3 and parts[1] == "switch":
        msg, new_id = commands.cmd_session_switch(store, session_id, parts[2])
        console.print(msg)
        return new_id, model_name

    if command == "/new":
        title = " ".join(parts[1:]) if len(parts) > 1 else ""
        msg, new_id = commands.cmd_new(
            store,
            session_id,
            title,
            model_name=model_name,
        )
        console.print(msg)
        return new_id, model_name

    if command == "/delete" and len(parts) >= 2:
        msg, _ = commands.cmd_delete(store, session_id, parts[1])
        console.print(msg)
        return None, model_name

    if command == "/branch" and len(parts) >= 2:
        title = " ".join(parts[2:]) if len(parts) > 2 else ""
        msg, new_id = commands.cmd_branch(store, session_id, parts[1], title)
        console.print(msg)
        return new_id, model_name

    if command == "/title" and len(parts) >= 2:
        title = " ".join(parts[1:])
        msg, _ = commands.cmd_title(store, session_id, title)
        console.print(msg)
        return None, model_name

    if command == "/compact":
        force = len(parts) >= 2 and parts[1].lower() == "force"
        msg, new_count = commands.cmd_compact(store, session_id, messages, force=force)
        console.print(msg)
        return None, model_name

    console.print(f"[yellow]Unknown command: {command}.  Try /help[/yellow]")
    return None, model_name
