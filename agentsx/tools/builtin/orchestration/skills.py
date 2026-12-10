"""Unified AgentSkill system: SKILL.md progressive disclosure and Python tool synthesis.

Supports:
    - Level 1/2/3 progressive disclosure of ``SKILL.md`` bundles discovered
      across ``.agentsx/skills/``, ``.agents/skills/``, and ``.claude/skills/``.
    - Dynamic Python skill synthesis into ``.agentsx/skills/*.py`` and immediate
      registration into the active ``ToolRegistry``.
"""

import ast
import importlib.util
import logging
from contextvars import ContextVar, Token
from pathlib import Path
from types import ModuleType

from agentsx.discovery.models import DiscoveredSkill
from agentsx.security.path_guard import is_subpath
from agentsx.tools import (
    TOOLSET_ORCHESTRATION,
    TOOLSET_READ,
    ToolRegistry,
    ToolSpec,
    get_current_tool_registry,
    tool,
)

logger = logging.getLogger(__name__)

# Module-level fallbacks for legacy callers plus ContextVars for async isolation
_ACTIVE_REGISTRY: ToolRegistry | None = None
_ACTIVE_WORKSPACE: Path | None = None
_ACTIVE_MD_SKILLS: dict[str, DiscoveredSkill] = {}

_ACTIVE_REGISTRY_VAR: ContextVar[ToolRegistry | None] = ContextVar(
    "agentsx_skill_registry",
    default=None,
)
_ACTIVE_WORKSPACE_VAR: ContextVar[Path | None] = ContextVar(
    "agentsx_skill_workspace",
    default=None,
)
_ACTIVE_MD_SKILLS_VAR: ContextVar[dict[str, DiscoveredSkill] | None] = ContextVar(
    "agentsx_skill_md_map",
    default=None,
)


def set_active_registry(registry: ToolRegistry | None) -> None:
    """Set the active ToolRegistry for immediate dynamic tool registration."""
    global _ACTIVE_REGISTRY
    _ACTIVE_REGISTRY = registry


def get_active_registry() -> ToolRegistry | None:
    """Return the currently active ToolRegistry."""
    bound = _ACTIVE_REGISTRY_VAR.get()
    if bound is not None:
        return bound
    ctx_reg = get_current_tool_registry()
    return ctx_reg if ctx_reg is not None else _ACTIVE_REGISTRY


def set_active_skill_workspace(workspace: Path | None) -> None:
    """Bind the active project workspace for project-scoped skill synthesis."""
    global _ACTIVE_WORKSPACE
    _ACTIVE_WORKSPACE = workspace.resolve() if workspace is not None else None


def set_discovered_skills(skills: list[DiscoveredSkill]) -> None:
    """Register discovered SKILL.md entries for progressive loading tools."""
    global _ACTIVE_MD_SKILLS
    _ACTIVE_MD_SKILLS = {sk.name: sk for sk in skills}


def _get_md_skill_map() -> dict[str, DiscoveredSkill]:
    """Return context-local SKILL.md lookup map."""
    bound = _ACTIVE_MD_SKILLS_VAR.get()
    return bound if bound is not None else _ACTIVE_MD_SKILLS


def get_discovered_skills() -> list[DiscoveredSkill]:
    """Return currently registered SKILL.md entries."""
    return list(_get_md_skill_map().values())


def bind_skill_context(
    registry: ToolRegistry | None,
    workspace: Path | None,
    skills: list[DiscoveredSkill] | None,
) -> tuple[
    Token[ToolRegistry | None],
    Token[Path | None],
    Token[dict[str, DiscoveredSkill] | None],
]:
    """Bind skill registry, workspace, and discovered catalog to ContextVars."""
    resolved_ws = workspace.resolve() if workspace is not None else None
    skill_map = {sk.name: sk for sk in (skills or [])}
    return (
        _ACTIVE_REGISTRY_VAR.set(registry),
        _ACTIVE_WORKSPACE_VAR.set(resolved_ws),
        _ACTIVE_MD_SKILLS_VAR.set(skill_map),
    )


def reset_skill_context(
    tokens: tuple[
        Token[ToolRegistry | None],
        Token[Path | None],
        Token[dict[str, DiscoveredSkill] | None],
    ],
) -> None:
    """Restore previous ContextVar bindings returned by :func:`bind_skill_context`."""
    reg_tok, ws_tok, skills_tok = tokens
    _ACTIVE_MD_SKILLS_VAR.reset(skills_tok)
    _ACTIVE_WORKSPACE_VAR.reset(ws_tok)
    _ACTIVE_REGISTRY_VAR.reset(reg_tok)


def format_skills_catalog(skills: list[DiscoveredSkill]) -> str:
    """Format Level-1 metadata catalog for system prompt injection."""
    if not skills:
        return ""
    lines = ["## Available AgentSkills (call tool_use_skill to load instructions):"]
    for sk in skills:
        lines.append(f"- **{sk.name}**: {sk.description}")
    return "\n".join(lines)


def _resolve_skill_dir(scope: str, project_dir: Path | None = None) -> Path:
    """Resolve directory for skills based on scope."""
    if scope.strip().lower() == "global":
        return Path.home() / ".agentsx" / "skills"
    base = project_dir or _ACTIVE_WORKSPACE_VAR.get() or _ACTIVE_WORKSPACE or Path.cwd()
    return base / ".agentsx" / "skills"


def _load_module_from_path(name: str, path: Path) -> ModuleType:
    """Dynamically load a Python module from a file path."""
    spec = importlib.util.spec_from_file_location(f"agentsx_skill_{name}", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load spec from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _register_module_functions(
    registry: ToolRegistry,
    name: str,
    module: ModuleType,
    description: str = "",
) -> bool:
    """Find and register suitable functions from a skill module."""
    target_fn = getattr(module, name, None)
    if target_fn is None or not callable(target_fn):
        for attr_name, attr_val in vars(module).items():
            if not attr_name.startswith("_") and callable(attr_val):
                target_fn = attr_val
                name = attr_name
                break

    if target_fn is None or not callable(target_fn):
        return False

    doc = description or getattr(target_fn, "__doc__", "") or f"Custom skill {name}"
    tool_name = name if name.startswith("skill_") else f"skill_{name}"

    spec = ToolSpec(
        name=tool_name,
        description=doc.strip(),
        fn=target_fn,
        toolset=TOOLSET_ORCHESTRATION,
    )
    registry.register(spec)
    return True


@tool(
    description="Load full instructions and bundled resource list for an AgentSkill.",
    toolset=TOOLSET_READ,
)
def tool_use_skill(name: str) -> str:
    """Load Level-2 instructions for a discovered SKILL.md skill.

    Args:
        name: Skill name from the Available AgentSkills catalog.

    Returns:
        Full skill instructions and list of bundled resource/script files.
    """
    skill_map = _get_md_skill_map()
    skill = skill_map.get(name.strip())
    if skill is None:
        available = ", ".join(sorted(skill_map)) or "(none)"
        return f"Error: skill '{name}' not found. Available skills: {available}"

    skill_root = skill.source_path.parent
    bundled: list[str] = []
    for sub_dir in (skill.resource_dir, skill.scripts_dir):
        if sub_dir is not None and sub_dir.is_dir():
            for file_path in sorted(sub_dir.rglob("*")):
                if file_path.is_file():
                    rel = file_path.relative_to(skill_root).as_posix()
                    bundled.append(rel)

    parts = [
        f"# Skill: {skill.name} (v{skill.version})",
        f"Source: {skill.source_path}",
        "",
        skill.instructions,
    ]
    if bundled:
        parts.extend(
            [
                "",
                "## Bundled Resources (use tool_read_skill_resource to inspect):",
                *[f"- {rel}" for rel in bundled],
            ]
        )
    return "\n".join(parts)


@tool(
    description="Read a reference or script file inside an AgentSkill bundle.",
    toolset=TOOLSET_READ,
)
def tool_read_skill_resource(skill_name: str, resource_path: str) -> str:
    """Load a Level-3 bundled resource file from a skill directory.

    Args:
        skill_name: Name of the skill owning the resource.
        resource_path: Relative path inside the skill folder (e.g.
            ``references/guide.md`` or ``scripts/helper.py``).

    Returns:
        File contents or error message.
    """
    skill = _get_md_skill_map().get(skill_name.strip())
    if skill is None:
        return f"Error: skill '{skill_name}' not found."

    skill_root = skill.source_path.parent.resolve()
    target = (skill_root / resource_path).resolve()
    if not is_subpath(target, skill_root):
        return f"Error: resource path escapes skill directory: {resource_path}"
    if not target.is_file():
        return f"Error: resource not found: {resource_path}"

    try:
        return target.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"Error reading resource '{resource_path}': {exc}"


@tool(
    description="Synthesize a new Python skill and register it as a tool.",
    toolset=TOOLSET_ORCHESTRATION,
)
def tool_create_skill(
    name: str,
    code: str,
    description: str = "",
    scope: str = "project",
) -> str:
    """Synthesize a new Python skill and immediately register it as a tool.

    Args:
        name: Name of the skill (valid Python identifier).
        code: Complete Python source code implementing the skill function.
        description: Brief description of what the skill does.
        scope: Storage scope, either ``"project"`` or ``"global"``.

    Returns:
        Confirmation message with registration status.
    """
    clean_name = name.strip()
    if not clean_name.isidentifier():
        return f"Error: '{name}' is not a valid Python identifier."

    try:
        ast.parse(code, filename=f"<skill_{clean_name}>")
    except SyntaxError as exc:
        return f"Error: Syntax error in skill code: {exc}"

    target_dir = _resolve_skill_dir(scope)
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        file_path = target_dir / f"{clean_name}.py"
        file_path.write_text(code, encoding="utf-8")
    except OSError as exc:
        return f"Error saving skill file: {exc}"

    try:
        module = _load_module_from_path(clean_name, file_path)
    except Exception as exc:  # noqa: BLE001
        return f"Skill file saved to {file_path}, but loading failed: {exc}"

    registered = False
    active_reg = get_active_registry()
    if active_reg is not None:
        registered = _register_module_functions(
            active_reg, clean_name, module, description
        )

    registered_msg = (
        f"and registered as 'skill_{clean_name}'"
        if registered
        else "saved (will load on next restart)"
    )
    return f"Skill '{clean_name}' successfully {registered_msg} at {file_path}."


def discover_skills(
    registry: ToolRegistry,
    project_dir: Path | None = None,
) -> list[str]:
    """Discover custom Python skill modules from project and global directories.

    Args:
        registry: The ToolRegistry to register discovered skills into.
        project_dir: Optional workspace root directory.

    Returns:
        List of registered skill tool names.
    """
    set_active_registry(registry)
    set_active_skill_workspace(project_dir)
    dirs_to_scan = [
        _resolve_skill_dir("global"),
        _resolve_skill_dir("project", project_dir),
    ]

    discovered: list[str] = []
    for s_dir in dirs_to_scan:
        if not s_dir.is_dir():
            continue

        for py_file in sorted(s_dir.glob("*.py")):
            if py_file.name.startswith("_"):
                continue
            skill_name = py_file.stem
            try:
                module = _load_module_from_path(skill_name, py_file)
                if _register_module_functions(registry, skill_name, module):
                    tool_name = (
                        skill_name
                        if skill_name.startswith("skill_")
                        else f"skill_{skill_name}"
                    )
                    discovered.append(tool_name)
                    logger.info("Discovered skill '%s' from %s", tool_name, py_file)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to load skill %s: %s", py_file, exc)

    return discovered
