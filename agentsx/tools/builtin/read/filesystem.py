"""Filesystem read-only tools."""

import ast
import fnmatch
import os
import re
from pathlib import Path

from agentsx.security.path_guard import resolve_workspace_path
from agentsx.tools import tool

IGNORED_GREP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".tox",
}


@tool(description="Read a file from the local filesystem.", toolset="read")
def tool_file_read(path: str, offset: int = 0, limit: int = 0) -> str:
    """Read the contents of a file.

    Args:
        path: Absolute or relative path to the file.
        offset: Line number to start from (1-based). 0 = start.
        limit: Maximum lines to read. 0 = no limit.

    Returns:
        A string with line-number-prefixed content.
    """
    filepath = resolve_workspace_path(path)
    if not filepath.exists():
        return f"Error: file not found: {path}"
    if not filepath.is_file():
        return f"Error: not a file: {path}"

    lines = filepath.read_text(encoding="utf-8", errors="replace").splitlines()
    if offset > 0:
        lines = lines[offset - 1 :]
    if limit > 0:
        lines = lines[:limit]

    start_num = offset if offset > 0 else 1
    return "\n".join(f"{i}: {line}" for i, line in enumerate(lines, start=start_num))


@tool(description="Search for files matching a glob pattern.", toolset="read")
def tool_file_glob(pattern: str, root: str = ".") -> str:
    root_path = resolve_workspace_path(root)
    matches = sorted(root_path.glob(pattern))
    if not matches:
        return f"No files matching {pattern} in {root}"
    return "\n".join(str(m) for m in matches)


@tool(description="Search file contents using a regular expression.", toolset="read")
def tool_file_grep(
    pattern: str,
    include: str = "*.py",
    root: str = ".",
) -> str:
    root_path = resolve_workspace_path(root)
    if not root_path.is_dir():
        return f"Error: not a directory: {root}"
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        return f"Error: invalid regex: {exc}"
    matches: list[str] = []
    total = 0
    for dirpath, dirnames, filenames in os.walk(root_path):
        dirnames[:] = [d for d in dirnames if d not in IGNORED_GREP_DIRS]
        for filename in filenames:
            if not fnmatch.fnmatch(filename, include):
                continue
            filepath = Path(dirpath) / filename
            try:
                text = filepath.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for lineno, line in enumerate(text.splitlines(), start=1):
                if regex.search(line):
                    rel = os.path.relpath(filepath, root)
                    matches.append(f"{rel}:{lineno}:{line}")
                    total += 1
                    if total >= 500:
                        break
            if total >= 500:
                break
        if total >= 500:
            break
    if not matches:
        return f"No matches for '{pattern}'"
    return "\n".join(matches)


def _walk_dir_lines(
    directory: Path,
    prefix: str,
    depth: int,
    max_depth: int,
    lines: list[str],
    limit: int = 200,
) -> None:
    """Recursively collect indented directory tree entries."""
    if depth > max_depth or len(lines) >= limit:
        return
    try:
        entries = sorted(
            directory.iterdir(),
            key=lambda p: (not p.is_dir(), p.name.lower()),
        )
    except OSError:
        return

    for entry in entries:
        if entry.name in IGNORED_GREP_DIRS:
            continue
        if len(lines) >= limit:
            lines.append(f"{prefix}... (truncated)")
            return
        if entry.is_dir():
            lines.append(f"{prefix}{entry.name}/")
            _walk_dir_lines(
                entry,
                prefix + "  ",
                depth + 1,
                max_depth,
                lines,
                limit=limit,
            )
        else:
            lines.append(f"{prefix}{entry.name}")


@tool(description="List directory contents as an indented tree.", toolset="read")
def tool_list_dir(path: str = ".", max_depth: int = 2) -> str:
    """List files and subdirectories under *path*.

    Args:
        path: Directory path to inspect (default current directory).
        max_depth: Maximum recursion depth (1 = immediate children only).

    Returns:
        Formatted directory listing or error message.
    """
    root_path = resolve_workspace_path(path)
    if not root_path.exists():
        return f"Error: directory not found: {path}"
    if not root_path.is_dir():
        return f"Error: not a directory: {path}"

    lines: list[str] = [f"{root_path}/"]
    _walk_dir_lines(root_path, "  ", 1, max(1, max_depth), lines)
    return "\n".join(lines)


_OUTLINE_EXTENSIONS = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs"})
_JS_SYMBOL_RE = re.compile(
    r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?"
    r"(?:class|interface|type|function)\s+([A-Za-z_]\w*)"
    r"|^(?:export\s+)?const\s+([A-Za-z_]\w*)\s*=\s*(?:async\s*)?(?:\(|[A-Za-z_]\w*\s*=>)",
    re.MULTILINE,
)
_GO_SYMBOL_RE = re.compile(
    r"^func\s+(?:\([^)]+\)\s+)?([A-Za-z_]\w*)\s*\(|"
    r"^type\s+([A-Za-z_]\w*)\s+(?:struct|interface)\b",
    re.MULTILINE,
)
_RS_SYMBOL_RE = re.compile(
    r"^(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+([A-Za-z_]\w*)|"
    r"^(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait)\s+([A-Za-z_]\w*)",
    re.MULTILINE,
)


def _extract_python_symbols(text: str, limit: int = 25) -> list[str]:
    """Extract top-level classes, methods, and functions via Python AST."""
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return []
    symbols: list[str] = []
    for node in tree.body:
        if len(symbols) >= limit:
            break
        if isinstance(node, ast.ClassDef):
            symbols.append(f"class {node.name} (L{node.lineno})")
            for child in node.body:
                if len(symbols) >= limit:
                    break
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not child.name.startswith("_") or child.name == "__init__":
                        symbols.append(f"{node.name}.{child.name} (L{child.lineno})")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.append(f"def {node.name} (L{node.lineno})")
    return symbols


def _extract_regex_symbols(
    text: str,
    pattern: re.Pattern[str],
    limit: int = 25,
) -> list[str]:
    """Extract top-level symbol names via compiled regex."""
    symbols: list[str] = []
    seen: set[str] = set()
    for match in pattern.finditer(text):
        name = next((g for g in match.groups() if g), "")
        if not name or name in seen:
            continue
        seen.add(name)
        lineno = text.count("\n", 0, match.start()) + 1
        symbols.append(f"{name} (L{lineno})")
        if len(symbols) >= limit:
            break
    return symbols


def _extract_outline_symbols(filepath: Path) -> list[str]:
    """Extract compact symbol signatures for supported source file extensions."""
    try:
        text = filepath.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    suffix = filepath.suffix.lower()
    if suffix == ".py":
        return _extract_python_symbols(text)
    if suffix in (".ts", ".tsx", ".js", ".jsx"):
        return _extract_regex_symbols(text, _JS_SYMBOL_RE)
    if suffix == ".go":
        return _extract_regex_symbols(text, _GO_SYMBOL_RE)
    if suffix == ".rs":
        return _extract_regex_symbols(text, _RS_SYMBOL_RE)
    return []


@tool(
    description=(
        "Build a compact repository symbol map (classes/functions) across source files."
    ),
    toolset="read",
)
def tool_repo_outline(path: str = ".", max_files: int = 50) -> str:
    """Summarize top-level symbols across repository source files.

    Args:
        path: Root file or directory path inside the workspace.
        max_files: Maximum number of source files to inspect (default 50).

    Returns:
        Compact per-file symbol outline string.
    """
    target = resolve_workspace_path(path)
    if not target.exists():
        return f"Error: path not found: {path}"

    cap = max(1, max_files)
    files: list[Path] = []
    if target.is_file():
        files.append(target)
    else:
        for dirpath, dirnames, filenames in os.walk(target):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORED_GREP_DIRS)
            for fname in sorted(filenames):
                fp = Path(dirpath) / fname
                if fp.suffix.lower() in _OUTLINE_EXTENSIONS:
                    files.append(fp)
                    if len(files) >= cap:
                        break
            if len(files) >= cap:
                break

    if not files:
        return f"No supported source files found under {path}."

    base = target.parent if target.is_file() else target
    lines: list[str] = []
    for fp in files:
        rel = fp.relative_to(base).as_posix()
        symbols = _extract_outline_symbols(fp)
        summary = ", ".join(symbols) if symbols else "(no symbols)"
        lines.append(f"{rel}: {summary}")
    return "\n".join(lines)
