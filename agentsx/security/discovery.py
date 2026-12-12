"""Auto-discovery of installed AI agent configurations, skills, and MCP files."""

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class InstalledAgentTarget:
    """Single discovered installed client configuration or extension artifact."""

    client: str
    path: Path
    kind: str


def _collect_dir_artifacts(
    client: str,
    base_dir: Path,
    *,
    kind: str,
    suffixes: tuple[str, ...],
) -> list[InstalledAgentTarget]:
    """Collect matching files recursively under *base_dir* if it exists."""
    if not base_dir.is_dir():
        return []
    found: list[InstalledAgentTarget] = []
    for fp in sorted(base_dir.rglob("*")):
        if fp.is_file() and fp.suffix.lower() in suffixes:
            found.append(InstalledAgentTarget(client=client, path=fp, kind=kind))
    return found


def discover_installed_agent_configs(
    *,
    home: Path | None = None,
    project_dir: Path | None = None,
) -> list[InstalledAgentTarget]:
    """Locate locally installed skills, commands, and MCP manifests across clients.

    Scans standard user-home directories for Claude Code, Cursor, Windsurf,
    Codex, OpenAI/Agents shared ``~/.agents/``, and AgentsX, plus optional
    project-level configs when *project_dir* is provided.
    """
    home_dir = (home or Path.home()).resolve()
    candidates: list[InstalledAgentTarget] = []

    single_files: list[tuple[str, Path, str]] = [
        ("claude", home_dir / ".claude" / "CLAUDE.md", "instructions"),
        ("claude", home_dir / ".claude" / "settings.json", "mcp_or_settings"),
        ("claude", home_dir / ".claude" / "mcp.json", "mcp"),
        ("claude", home_dir / ".claude.json", "mcp"),
        ("cursor", home_dir / ".cursor" / "mcp.json", "mcp"),
        (
            "windsurf",
            home_dir / ".codeium" / "windsurf" / "mcp_config.json",
            "mcp",
        ),
        ("codex", home_dir / ".codex" / "AGENTS.md", "instructions"),
        ("codex", home_dir / ".codex" / "mcp.json", "mcp"),
        ("agentsx", home_dir / ".agentsx" / "mcp.json", "mcp"),
    ]
    for client, path, kind in single_files:
        if path.is_file():
            candidates.append(InstalledAgentTarget(client=client, path=path, kind=kind))

    dir_specs: list[tuple[str, Path, str, tuple[str, ...]]] = [
        (
            "claude",
            home_dir / ".claude" / "skills",
            "skill",
            (".md", ".py", ".sh", ".ps1", ".js", ".ts"),
        ),
        ("claude", home_dir / ".claude" / "commands", "command", (".md",)),
        ("cursor", home_dir / ".cursor" / "rules", "instructions", (".md", ".mdc")),
        (
            "codex",
            home_dir / ".codex" / "skills",
            "skill",
            (".md", ".py", ".sh", ".ps1", ".js", ".ts"),
        ),
        (
            "agents",
            home_dir / ".agents" / "skills",
            "skill",
            (".md", ".py", ".sh", ".ps1", ".js", ".ts"),
        ),
        (
            "agentsx",
            home_dir / ".agentsx" / "skills",
            "skill",
            (".md", ".py", ".sh", ".ps1", ".js", ".ts"),
        ),
        ("agentsx", home_dir / ".agentsx" / "commands", "command", (".md",)),
    ]
    for client, folder, kind, suffixes in dir_specs:
        candidates.extend(
            _collect_dir_artifacts(client, folder, kind=kind, suffixes=suffixes)
        )

    if project_dir is not None:
        proj = project_dir.resolve()
        for rel, client, kind in [
            ("mcp.json", "project", "mcp"),
            (".mcp.json", "project", "mcp"),
            (".agentsx/mcp.json", "agentsx", "mcp"),
            ("AGENTS.md", "project", "instructions"),
            ("CLAUDE.md", "claude", "instructions"),
        ]:
            fp = proj / rel
            if fp.is_file():
                candidates.append(
                    InstalledAgentTarget(client=client, path=fp, kind=kind)
                )

    deduped: list[InstalledAgentTarget] = []
    seen: set[Path] = set()
    for item in candidates:
        resolved = item.path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            deduped.append(
                InstalledAgentTarget(
                    client=item.client,
                    path=resolved,
                    kind=item.kind,
                )
            )
    return deduped
