"""Data-driven auto-discovery & config normalization across AI agent clients.

Reads built-in ecosystem conventions from ``agentsx/security/data/clients.toml``
and overlays user/project definitions from ``~/.agentsx/clients.toml`` and
``<workspace>/.agentsx/clients.toml``.
"""

import json
import os
import sys
from dataclasses import dataclass
from functools import cache
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

_CATALOG_PATH = Path(__file__).parent / "data" / "clients.toml"
_DEFAULT_SUFFIXES: tuple[str, ...] = (".md", ".py", ".sh", ".ps1", ".js", ".ts")
_NATIVE_TAIL_CLIENTS: tuple[str, ...] = ("claude", "agents", "project", "agentsx")
_IGNORED_ARTIFACT_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".cache_bak",
    }
)


@dataclass(frozen=True)
class ClientPathRule:
    """Single relative file or directory discovery entry for a client."""

    path: str
    kind: str
    suffixes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ClientSpec:
    """Declarative AI agent client configuration layout."""

    id: str
    display_name: str = ""
    mcp_schema: str = "standard"
    env_home_vars: tuple[str, ...] = ()
    home_files: tuple[ClientPathRule, ...] = ()
    home_dirs: tuple[ClientPathRule, ...] = ()
    project_files: tuple[ClientPathRule, ...] = ()
    project_dirs: tuple[ClientPathRule, ...] = ()


@dataclass(frozen=True)
class InstalledAgentTarget:
    """Single discovered installed client configuration or extension artifact."""

    client: str
    path: Path
    kind: str


def _parse_rules(
    raw_items: object,
    *,
    default_suffixes: tuple[str, ...] = (),
) -> tuple[ClientPathRule, ...]:
    if not isinstance(raw_items, list):
        return ()
    rules: list[ClientPathRule] = []
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("path", "") or "").strip()
        kind = str(item.get("kind", "") or "").strip()
        if not rel or not kind:
            continue
        raw_suffixes = item.get("suffixes")
        if isinstance(raw_suffixes, list):
            suffixes = tuple(str(s).lower() for s in raw_suffixes if str(s).strip())
        else:
            suffixes = default_suffixes
        rules.append(ClientPathRule(path=rel, kind=kind, suffixes=suffixes))
    return tuple(rules)


def _entries_from_toml(raw: dict[str, object]) -> dict[str, ClientSpec]:
    clients_raw = raw.get("clients")
    if not isinstance(clients_raw, list):
        return {}
    catalog: dict[str, ClientSpec] = {}
    for entry in clients_raw:
        if not isinstance(entry, dict):
            continue
        cid = str(entry.get("id", "") or "").strip().lower()
        if not cid:
            continue
        raw_envs = entry.get("env_home_vars")
        envs = (
            tuple(str(v).strip() for v in raw_envs if str(v).strip())
            if isinstance(raw_envs, list)
            else ()
        )
        catalog[cid] = ClientSpec(
            id=cid,
            display_name=str(entry.get("display_name", cid) or cid),
            mcp_schema=str(entry.get("mcp_schema", "standard") or "standard").lower(),
            env_home_vars=envs,
            home_files=_parse_rules(entry.get("home_files")),
            home_dirs=_parse_rules(
                entry.get("home_dirs"),
                default_suffixes=_DEFAULT_SUFFIXES,
            ),
            project_files=_parse_rules(entry.get("project_files")),
            project_dirs=_parse_rules(
                entry.get("project_dirs"),
                default_suffixes=_DEFAULT_SUFFIXES,
            ),
        )
    return catalog


@cache
def _load_builtin_clients() -> dict[str, ClientSpec]:
    raw = tomllib.loads(_CATALOG_PATH.read_text(encoding="utf-8"))
    return _entries_from_toml(raw)


def _load_overlay_clients(path: Path) -> dict[str, ClientSpec]:
    if not path.is_file():
        return {}
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    return _entries_from_toml(raw)


def load_client_catalog(
    *,
    home: Path | None = None,
    workspace: Path | None = None,
) -> dict[str, ClientSpec]:
    """Load merged client catalog from built-in TOML and user/project overlays."""
    merged = dict(_load_builtin_clients())
    home_dir = (home or Path.home()).resolve()
    merged.update(_load_overlay_clients(home_dir / ".agentsx" / "clients.toml"))
    if workspace is not None:
        merged.update(
            _load_overlay_clients(workspace.resolve() / ".agentsx" / "clients.toml")
        )
    return merged


def _ordered_specs(catalog: dict[str, ClientSpec]) -> list[ClientSpec]:
    """Return client specs ordered so native/shared overrides come last."""
    third_party = [
        spec for cid, spec in catalog.items() if cid not in _NATIVE_TAIL_CLIENTS
    ]
    tail = [catalog[cid] for cid in _NATIVE_TAIL_CLIENTS if cid in catalog]
    return [*third_party, *tail]


def _resolve_env_paths(spec: ClientSpec, rule: ClientPathRule) -> list[Path]:
    """Resolve client-specific home env var overrides (e.g. PI_CODING_AGENT_DIR)."""
    resolved: list[Path] = []
    rel_name = Path(rule.path).name
    for env_key in spec.env_home_vars:
        raw_dir = os.environ.get(env_key, "").strip()
        if not raw_dir:
            continue
        base = Path(raw_dir).expanduser().resolve()
        resolved.append(base / rel_name)
        resolved.append(base / rule.path)
    return resolved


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
        if not fp.is_file():
            continue
        rel_parts = fp.relative_to(base_dir).parts
        if any(part in _IGNORED_ARTIFACT_DIRS for part in rel_parts):
            continue
        if fp.suffix.lower() in suffixes:
            found.append(InstalledAgentTarget(client=client, path=fp, kind=kind))
    return found


def discover_installed_agent_configs(
    *,
    home: Path | None = None,
    project_dir: Path | None = None,
    clients: list[str] | tuple[str, ...] | None = None,
) -> list[InstalledAgentTarget]:
    """Locate locally installed skills, rules, hooks, and MCP manifests across clients.

    Scans user-home conventions and optional project-local files using
    ``clients.toml`` (builtin + ``~/.agentsx/clients.toml`` overlay). When
    *clients* is provided, restricts discovery to matching client IDs.
    """
    home_dir = (home or Path.home()).resolve()
    catalog = load_client_catalog(home=home_dir, workspace=project_dir)
    selected = {c.strip().lower() for c in clients if c.strip()} if clients else None
    candidates: list[InstalledAgentTarget] = []

    for spec in _ordered_specs(catalog):
        if selected is not None and spec.id not in selected:
            continue
        for rule in spec.home_files:
            for candidate in [home_dir / rule.path, *_resolve_env_paths(spec, rule)]:
                if candidate.is_file():
                    candidates.append(
                        InstalledAgentTarget(
                            client=spec.id,
                            path=candidate,
                            kind=rule.kind,
                        )
                    )
        for rule in spec.home_dirs:
            suffixes = rule.suffixes or _DEFAULT_SUFFIXES
            for candidate in [home_dir / rule.path, *_resolve_env_paths(spec, rule)]:
                candidates.extend(
                    _collect_dir_artifacts(
                        spec.id,
                        candidate,
                        kind=rule.kind,
                        suffixes=suffixes,
                    )
                )

    if project_dir is not None:
        proj = project_dir.resolve()
        for spec in _ordered_specs(catalog):
            if selected is not None and spec.id not in selected:
                continue
            for rule in spec.project_files:
                fp = proj / rule.path
                if fp.is_file():
                    candidates.append(
                        InstalledAgentTarget(client=spec.id, path=fp, kind=rule.kind)
                    )
            for rule in spec.project_dirs:
                suffixes = rule.suffixes or _DEFAULT_SUFFIXES
                candidates.extend(
                    _collect_dir_artifacts(
                        spec.id,
                        proj / rule.path,
                        kind=rule.kind,
                        suffixes=suffixes,
                    )
                )

    deduped: list[InstalledAgentTarget] = []
    seen: set[Path] = set()
    for item in candidates:
        resolved = item.path.resolve()
        if resolved not in seen:
            seen.add(resolved)
            deduped.append(InstalledAgentTarget(item.client, resolved, item.kind))
    return deduped


def _dedup_paths(paths: list[Path]) -> list[Path]:
    seen: set[Path] = set()
    ordered: list[Path] = []
    for item in paths:
        resolved = item.resolve()
        if resolved not in seen:
            seen.add(resolved)
            ordered.append(resolved)
    return ordered


def iter_client_skill_dirs(
    project_dir: Path | None = None,
    *,
    home: Path | None = None,
) -> list[Path]:
    """Return ordered skill directories across all configured agent clients."""
    home_dir = (home or Path.home()).resolve()
    catalog = load_client_catalog(home=home_dir, workspace=project_dir)
    specs = _ordered_specs(catalog)
    dirs: list[Path] = []

    for spec in specs:
        for rule in spec.home_dirs:
            if rule.kind == "skill":
                dirs.append(home_dir / rule.path)
                dirs.extend(_resolve_env_paths(spec, rule))

    if project_dir is not None:
        proj = project_dir.resolve()
        for spec in specs:
            for rule in spec.project_dirs:
                if rule.kind == "skill":
                    dirs.append(proj / rule.path)

    return _dedup_paths(dirs)


def iter_client_command_dirs(
    project_dir: Path | None = None,
    *,
    home: Path | None = None,
) -> list[Path]:
    """Return ordered markdown command directories across clients."""
    home_dir = (home or Path.home()).resolve()
    catalog = load_client_catalog(home=home_dir, workspace=project_dir)
    specs = _ordered_specs(catalog)
    dirs: list[Path] = []

    for spec in specs:
        for rule in spec.home_dirs:
            if rule.kind == "command":
                dirs.append(home_dir / rule.path)
                dirs.extend(_resolve_env_paths(spec, rule))

    if project_dir is not None:
        proj = project_dir.resolve()
        for spec in specs:
            for rule in spec.project_dirs:
                if rule.kind == "command":
                    dirs.append(proj / rule.path)

    return _dedup_paths(dirs)


def iter_client_mcp_files(
    project_dir: Path | None = None,
    *,
    home: Path | None = None,
) -> list[Path]:
    """Return ordered MCP manifest paths across all configured clients."""
    home_dir = (home or Path.home()).resolve()
    catalog = load_client_catalog(home=home_dir, workspace=project_dir)
    specs = _ordered_specs(catalog)
    files: list[Path] = []

    for spec in specs:
        for rule in spec.home_files:
            if rule.kind in ("mcp", "mcp_or_settings"):
                files.append(home_dir / rule.path)
                files.extend(_resolve_env_paths(spec, rule))

    if project_dir is not None:
        proj = project_dir.resolve()
        for spec in specs:
            for rule in spec.project_files:
                if rule.kind in ("mcp", "mcp_or_settings"):
                    files.append(proj / rule.path)

    return _dedup_paths(files)


def iter_client_instruction_files(
    project_dir: Path | None = None,
    *,
    home: Path | None = None,
) -> list[tuple[Path, str]]:
    """Return ordered instruction/rule files and titles across clients."""
    home_dir = (home or Path.home()).resolve()
    proj = (project_dir or Path.cwd()).resolve()
    catalog = load_client_catalog(home=home_dir, workspace=proj)
    specs = _ordered_specs(catalog)
    results: list[tuple[Path, str]] = []
    seen: set[Path] = set()

    def _add(fp: Path, label: str) -> None:
        if not fp.is_file():
            return
        resolved = fp.resolve()
        if resolved not in seen:
            seen.add(resolved)
            results.append((resolved, label))

    for spec in specs:
        for rule in spec.project_files:
            if rule.kind == "instructions":
                _add(proj / rule.path, f"{spec.display_name} ({rule.path})")
        for rule in spec.project_dirs:
            if rule.kind == "instructions":
                rdir = proj / rule.path
                if rdir.is_dir():
                    suffixes = rule.suffixes or (".md", ".mdc")
                    for fp in sorted(rdir.rglob("*")):
                        if fp.is_file() and fp.suffix.lower() in suffixes:
                            _add(fp, f"{spec.display_name} rule ({fp.name})")
        for rule in spec.home_files:
            if rule.kind == "instructions":
                _add(home_dir / rule.path, f"{spec.display_name} ({rule.path})")
                for env_p in _resolve_env_paths(spec, rule):
                    _add(env_p, f"{spec.display_name} ({env_p.name})")

    return results


def strip_jsonc_comments(text: str) -> str:
    """Strip ``//`` line and ``/* ... */`` block comments outside JSON strings."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_string = False
    escaped = False

    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == "/" and i + 1 < n:
            nxt = text[i + 1]
            if nxt == "/":
                i += 2
                while i < n and text[i] != "\n":
                    i += 1
                continue
            if nxt == "*":
                i += 2
                while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                    if text[i] == "\n":
                        out.append("\n")
                    i += 1
                i += 2
                continue

        out.append(ch)
        i += 1

    return "".join(out)


def extract_mcp_servers_map(
    content: str,
    filename: str = "mcp.json",
) -> tuple[dict[str, dict[str, object]], str | None]:
    """Normalize MCP server tables across mcp.json, opencode.jsonc, and openclaw.json.

    Returns:
        ``(normalized_servers_dict, optional_parse_error)`` where every entry uses
        standard ``command`` / ``args`` / ``url`` / ``env`` / ``headers`` keys.
    """
    cleaned = (
        strip_jsonc_comments(content)
        if filename.lower().endswith(".jsonc") or "opencode" in filename.lower()
        else content
    )
    if not cleaned.strip():
        return {}, None
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        return {}, str(exc)

    if not isinstance(data, dict):
        return {}, None

    raw_servers: dict[str, object] = {}
    if isinstance(data.get("mcpServers"), dict):
        raw_servers.update(data["mcpServers"])

    mcp_section = data.get("mcp")
    if isinstance(mcp_section, dict):
        nested_servers = mcp_section.get("servers")
        if isinstance(nested_servers, dict):
            raw_servers.update(nested_servers)
        else:
            for srv_name, srv_val in mcp_section.items():
                if isinstance(srv_val, dict):
                    raw_servers[str(srv_name)] = srv_val

    normalized: dict[str, dict[str, object]] = {}
    for srv_name, raw_cfg in raw_servers.items():
        if not isinstance(raw_cfg, dict):
            continue
        cfg = dict(raw_cfg)
        # Normalize OpenCode list command: ["npx", "-y", "pkg"] -> command + args
        raw_cmd = cfg.get("command")
        if isinstance(raw_cmd, list) and raw_cmd:
            cfg["command"] = str(raw_cmd[0])
            existing_args = cfg.get("args")
            tail = [str(x) for x in raw_cmd[1:]]
            if isinstance(existing_args, list):
                cfg["args"] = [*tail, *[str(x) for x in existing_args]]
            else:
                cfg["args"] = tail
        # Normalize OpenCode "environment" alias -> "env"
        if "env" not in cfg and isinstance(cfg.get("environment"), dict):
            cfg["env"] = cfg["environment"]
        normalized[str(srv_name)] = cfg

    return normalized, None


__all__ = [
    "ClientPathRule",
    "ClientSpec",
    "InstalledAgentTarget",
    "discover_installed_agent_configs",
    "extract_mcp_servers_map",
    "iter_client_command_dirs",
    "iter_client_instruction_files",
    "iter_client_mcp_files",
    "iter_client_skill_dirs",
    "load_client_catalog",
    "strip_jsonc_comments",
]
