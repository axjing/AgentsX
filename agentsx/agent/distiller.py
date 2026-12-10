"""Local correction diff learning, trajectory skill distillation, and FTS5 recall.

All artifacts produced here stay strictly local inside the project
``.agentsx/`` directory or user ``~/.agentsx/`` directory. Generated skills
and custom commands require explicit user confirmation before being written.
"""

import difflib
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from agentsx.agent.crystallizer import append_memory_rule
from agentsx.context.trajectory import Trajectory
from agentsx.protocol.events import TextStreamEvent
from agentsx.protocol.messages import AgentMessage, MessageRole
from agentsx.provider import Provider
from agentsx.security.path_guard import is_subpath
from agentsx.session.protocol import SessionBackend
from agentsx.session.snapshot import SessionSnapshot

logger = logging.getLogger(__name__)
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_QUERY_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{3,}")


def _slugify(raw: str, fallback: str = "distilled-workflow") -> str:
    """Convert raw text to a safe lowercase kebab-case identifier."""
    slug = _SLUG_RE.sub("-", raw.strip().lower()).strip("-")
    return slug[:48] if slug else fallback


class CorrectionLearner:
    """Captures local diffs from reverted/edited attempts as local lessons."""

    def __init__(self, workspace_root: Path | None = None) -> None:
        self._workspace_root = (workspace_root or Path.cwd()).resolve()

    @staticmethod
    def capture_current_contents(snapshot: SessionSnapshot) -> dict[str, str]:
        """Read current on-disk contents for all files tracked in *snapshot*."""
        captured: dict[str, str] = {}
        for path_str in snapshot.to_dict().get("files", {}):
            fp = Path(path_str)
            if fp.is_file():
                try:
                    captured[path_str] = fp.read_text(
                        encoding="utf-8",
                        errors="replace",
                    )
                except OSError:
                    continue
        return captured

    def record_correction_diff(
        self,
        reverted_contents: dict[str, str],
        restored_paths: list[str],
        *,
        reason: str = "",
    ) -> str | None:
        """Compare pre-rollback agent edits with restored files and save locally."""
        for path_str in restored_paths:
            prev_attempt = reverted_contents.get(path_str, "")
            fp = Path(path_str)
            restored_text = (
                fp.read_text(encoding="utf-8", errors="replace") if fp.is_file() else ""
            )
            lesson = self.learn_from_file_diff(
                fp,
                prev_attempt,
                restored_text,
                reason=reason or "user reverted/undid agent file mutation",
            )
            if lesson:
                return lesson
        return None

    def learn_from_file_diff(
        self,
        filepath: Path,
        agent_content: str,
        corrected_content: str,
        *,
        reason: str = "",
    ) -> str | None:
        """Persist a local diff entry and concise rule when content changed."""
        if agent_content == corrected_content:
            return None

        rel_name = self._safe_relative_name(filepath)
        diff_lines = list(
            difflib.unified_diff(
                agent_content.splitlines(),
                corrected_content.splitlines(),
                fromfile=f"agent/{rel_name}",
                tofile=f"corrected/{rel_name}",
                lineterm="",
                n=2,
            )
        )
        compact_diff = "\n".join(diff_lines[:24])
        if not compact_diff:
            return None

        added = sum(
            1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++")
        )
        removed = sum(
            1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---")
        )
        reason_part = f" ({reason.strip()})" if reason.strip() else ""
        rule = (
            f"For '{rel_name}', check human-preferred edits carefully{reason_part}: "
            f"reconciled +{added}/-{removed} lines after prior change."
        )

        # Strict local storage only under <workspace>/.agentsx/
        log_path = self._workspace_root / ".agentsx" / "corrections.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "file": rel_name,
            "reason": reason,
            "diff": compact_diff,
            "rule": rule,
        }
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

        append_memory_rule(
            rule,
            workspace_root=self._workspace_root,
            scope="project",
            source="correction_diff",
        )
        return rule

    def _safe_relative_name(self, filepath: Path) -> str:
        """Format *filepath* cleanly relative to workspace root when possible."""
        try:
            return filepath.resolve().relative_to(self._workspace_root).as_posix()
        except ValueError:
            return filepath.name


@dataclass(frozen=True)
class SkillCandidate:
    """Unsaved candidate distilled locally from an execution trajectory."""

    name: str
    description: str
    content: str
    target_path: Path
    kind: str = "skill"


class SkillDistiller:
    """Synthesizes reusable SKILL.md or command templates locally from trajectories."""

    def distill(
        self,
        trajectory: Trajectory,
        messages: list[AgentMessage] | None = None,
        *,
        name: str = "",
        kind: str = "skill",
        scope: str = "project",
        workspace_root: Path | None = None,
    ) -> SkillCandidate | None:
        """Build an unsaved SkillCandidate from *trajectory* without writing disk."""
        calls = trajectory.get_tool_calls()
        results = [e for e in trajectory.entries if e.action == "tool_result"]
        successful = [r for r in results if r.metadata.get("success", True)]
        if len(calls) < 2 or not successful:
            return None

        root = (workspace_root or Path.cwd()).resolve()
        goal = self._extract_goal(messages or [])
        slug = _slugify(name or goal or "distilled-workflow")

        seen_tools: list[str] = []
        for entry in calls:
            if entry.content not in seen_tools:
                seen_tools.append(entry.content)

        step_lines: list[str] = []
        for idx, entry in enumerate(calls[:12], start=1):
            args = entry.metadata.get("arguments", {})
            if isinstance(args, dict) and args:
                arg_summary = ", ".join(
                    f"{k}={str(v)[:40]!r}" for k, v in list(args.items())[:3]
                )
            else:
                arg_summary = ""
            step_lines.append(f"{idx}. `{entry.content}({arg_summary})`")

        desc = (
            f"Reusable workflow distilled from session: {goal[:90]}"
            if goal
            else f"Reusable workflow using {', '.join(seen_tools[:4])}"
        )

        norm_kind = "command" if kind.strip().lower() == "command" else "skill"
        norm_scope = scope.strip().lower()
        base_dir = (
            Path.home() / ".agentsx" if norm_scope == "global" else root / ".agentsx"
        )

        if norm_kind == "command":
            target_path = (base_dir / "commands" / f"{slug}.md").resolve()
            content = "\n".join(
                [
                    "---",
                    f"name: {slug}",
                    f"description: {desc}",
                    "---",
                    "",
                    f"# /{slug}",
                    "",
                    f"Goal: {goal or 'Execute this repeatable local workflow.'}",
                    "",
                    "## Recommended Tool Sequence",
                    *step_lines,
                    "",
                ]
            )
        else:
            target_path = (base_dir / "skills" / slug / "SKILL.md").resolve()
            content = "\n".join(
                [
                    "---",
                    f"name: {slug}",
                    f"description: {desc}",
                    "version: 1.0.0",
                    "---",
                    "",
                    f"# {slug}",
                    "",
                    "Workflow Goal: "
                    f"{goal or 'Repeatable local engineering workflow.'}",
                    "",
                    "## Tool Execution Pattern",
                    *step_lines,
                    "",
                    "## Guardrails",
                    "- Stay within the bound project workspace.",
                    "- Re-run tests or verification checks before completing.",
                    "",
                ]
            )

        return SkillCandidate(
            name=slug,
            description=desc,
            content=content,
            target_path=target_path,
            kind=norm_kind,
        )

    async def distill_with_llm(
        self,
        trajectory: Trajectory,
        messages: list[AgentMessage] | None = None,
        *,
        provider: Provider | None = None,
        name: str = "",
        kind: str = "skill",
        scope: str = "project",
        workspace_root: Path | None = None,
    ) -> SkillCandidate | None:
        """Synthesize semantic SKILL.md / command via *provider* when opted in.

        Never writes to disk. Falls back cleanly to deterministic ``distill()``
        if *provider* is None, produces empty output, or raises an error.
        """
        base_candidate = self.distill(
            trajectory,
            messages,
            name=name,
            kind=kind,
            scope=scope,
            workspace_root=workspace_root,
        )
        if base_candidate is None or provider is None:
            return base_candidate

        goal = self._extract_goal(messages or [])
        trace_lines: list[str] = []
        for entry in trajectory.entries[:20]:
            if entry.action == "tool_call":
                args = entry.metadata.get("arguments", {})
                trace_lines.append(f"- CALL {entry.content}: {str(args)[:120]}")
            elif entry.action == "tool_result":
                status = "OK" if entry.metadata.get("success", True) else "ERR"
                trace_lines.append(
                    f"  -> {status} {entry.metadata.get('tool_name', '')}: "
                    f"{entry.content[:120]}"
                )

        kind_label = (
            "reusable Markdown slash command"
            if base_candidate.kind == "command"
            else "SKILL.md AgentSkill instruction document"
        )
        prompt = (
            f"Distill this verified local session into a concise, reusable "
            f"{kind_label} named '{base_candidate.name}'.\n"
            f"User Goal: {goal or base_candidate.description}\n\n"
            "Trajectory:\n"
            + "\n".join(trace_lines)
            + "\n\nOutput clean Markdown only with YAML frontmatter "
            "(name, description), generalized actionable steps, and edge-case "
            "checks. Do not include secrets or absolute user tokens."
        )
        try:
            chunks: list[str] = []
            async for event in provider.stream(
                [
                    AgentMessage(
                        role=MessageRole.SYSTEM,
                        content=(
                            "You distill verified agent workflows into clean, "
                            "concise local Markdown skills."
                        ),
                    ),
                    AgentMessage(role=MessageRole.USER, content=prompt),
                ]
            ):
                if isinstance(event, TextStreamEvent) and event.text:
                    chunks.append(event.text)
        except Exception as exc:  # noqa: BLE001
            logger.warning("LLM skill distillation failed, falling back: %s", exc)
            return base_candidate

        raw = "".join(chunks).strip()
        if raw.startswith("```"):
            lines = raw.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip().startswith("```"):
                lines = lines[:-1]
            raw = "\n".join(lines).strip()
        if not raw:
            return base_candidate

        if not raw.startswith("---"):
            header = "\n".join(
                [
                    "---",
                    f"name: {base_candidate.name}",
                    f"description: {base_candidate.description}",
                    "---",
                    "",
                ]
            )
            raw = f"{header}{raw}"

        return SkillCandidate(
            name=base_candidate.name,
            description=base_candidate.description,
            content=raw.rstrip() + "\n",
            target_path=base_candidate.target_path,
            kind=base_candidate.kind,
        )

    @staticmethod
    def save_candidate(
        candidate: SkillCandidate,
        *,
        confirmed: bool = False,
        workspace_root: Path | None = None,
    ) -> Path:
        """Write *candidate* to local storage ONLY after explicit confirmation."""
        if not confirmed:
            msg = (
                "Explicit user confirmation is required before writing distilled "
                "skills or commands to disk."
            )
            raise PermissionError(msg)

        resolved = candidate.target_path.resolve()
        allowed_roots = [
            (Path.home() / ".agentsx").resolve(),
            ((workspace_root or Path.cwd()) / ".agentsx").resolve(),
        ]
        if not any(is_subpath(resolved, root) for root in allowed_roots):
            msg = f"Target path escapes allowed local .agentsx storage: {resolved}"
            raise PermissionError(msg)

        resolved.parent.mkdir(parents=True, exist_ok=True)
        resolved.write_text(candidate.content, encoding="utf-8")
        return resolved

    @staticmethod
    def _extract_goal(messages: list[AgentMessage]) -> str:
        """Return the first non-empty user message as workflow goal text."""
        for msg in messages:
            if msg.role == MessageRole.USER and msg.content.strip():
                first_line = msg.content.strip().splitlines()[0]
                return first_line[:120]
        return ""


def recall_relevant_experiences(
    query: str,
    store: SessionBackend | None,
    *,
    current_session_id: str = "",
    limit: int = 3,
) -> str:
    """Query local FTS5 session store for similar solved tasks, returning hints."""
    if store is None or not query.strip() or limit <= 0:
        return ""
    search_fn = getattr(store, "search", None)
    if not callable(search_fn):
        return ""

    tokens = _QUERY_TOKEN_RE.findall(query.lower())
    if not tokens:
        return ""
    deduped = list(dict.fromkeys(tokens[:6]))
    fts_query = " OR ".join(deduped)

    try:
        raw_hits = search_fn(fts_query, limit=limit + 5)
    except Exception:  # noqa: BLE001
        return ""

    if not isinstance(raw_hits, list) or not raw_hits:
        return ""

    snippets: list[str] = []
    seen_sessions: set[str] = set()
    for item in raw_hits:
        if isinstance(item, tuple) and len(item) >= 2:
            sid, snip = str(item[0]), str(item[1])
        elif isinstance(item, dict):
            sid = str(item.get("session_id", ""))
            snip = str(item.get("content", ""))
        else:
            continue
        if not sid or sid == current_session_id or sid in seen_sessions:
            continue
        seen_sessions.add(sid)
        clean_snip = " ".join(snip.split())[:160]
        if clean_snip:
            snippets.append(f"- [session:{sid[:8]}] {clean_snip}")
        if len(snippets) >= limit:
            break

    if not snippets:
        return ""
    return "\n".join(
        [
            "## Relevant Past Local Experiences (from session search):",
            *snippets,
        ]
    )
