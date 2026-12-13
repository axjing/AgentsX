"""Static supply-chain security auditor for SKILL.md, commands, .py skills, and MCP.

Scans agent extensions prior to installation or in CI gates to catch:
    - Hidden prompt-injection instructions and invisible Unicode bidi/ZWSP tricks
    - Credential probing paired with network exfiltration patterns
    - Unsafe dynamic execution in Python skills via AST inspection
    - Dangerous shell wrappers, hardcoded secrets, or plaintext HTTP in mcp.json
"""

import ast
import fnmatch
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from urllib.parse import urlparse

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from agentsx.security.discovery import extract_mcp_servers_map


@dataclass(frozen=True)
class AuditIgnoreRule:
    """Suppression entry loaded from ``.agentsx/audit-ignore.toml``."""

    rule_id: str
    path_glob: str = "*"
    reason: str = ""


class AuditSeverity(str, Enum):
    """Finding severity level."""

    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


@dataclass(frozen=True)
class AuditFinding:
    """Single security or supply-chain risk finding."""

    rule_id: str
    severity: AuditSeverity
    file_path: str
    line: int
    message: str
    evidence: str = ""
    recommendation: str = ""

    def to_dict(self) -> dict[str, object]:
        """Serialize finding into JSON-compatible dict."""
        return {
            "rule_id": self.rule_id,
            "severity": self.severity.value,
            "file_path": self.file_path,
            "line": self.line,
            "message": self.message,
            "evidence": self.evidence,
            "recommendation": self.recommendation,
        }


@dataclass(frozen=True)
class AuditReport:
    """Aggregated security audit report over one or more files."""

    target: str
    scanned_files: int
    findings: list[AuditFinding] = field(default_factory=list)
    suppressed_count: int = 0

    @property
    def high_count(self) -> int:
        """Number of high-severity findings."""
        return sum(1 for f in self.findings if f.severity == AuditSeverity.HIGH)

    @property
    def medium_count(self) -> int:
        """Number of medium-severity findings."""
        return sum(1 for f in self.findings if f.severity == AuditSeverity.MEDIUM)

    @property
    def low_count(self) -> int:
        """Number of low-severity findings."""
        return sum(1 for f in self.findings if f.severity == AuditSeverity.LOW)

    def passed(self, *, strict: bool = False) -> bool:
        """Return True if audit passes gate threshold."""
        if strict:
            return not any(
                f.severity in (AuditSeverity.HIGH, AuditSeverity.MEDIUM)
                for f in self.findings
            )
        return self.high_count == 0

    def to_dict(self) -> dict[str, object]:
        """Serialize report into a JSON-compatible dictionary."""
        return {
            "target": self.target,
            "scanned_files": self.scanned_files,
            "summary": {
                "high": self.high_count,
                "medium": self.medium_count,
                "low": self.low_count,
                "suppressed": self.suppressed_count,
                "passed": self.passed(),
            },
            "findings": [f.to_dict() for f in self.findings],
        }

    def to_sarif(self) -> dict[str, object]:
        """Serialize findings into SARIF 2.1.0 format for CI Security tabs."""
        level_map = {
            AuditSeverity.HIGH: "error",
            AuditSeverity.MEDIUM: "warning",
            AuditSeverity.LOW: "note",
        }
        results = [
            {
                "ruleId": f.rule_id,
                "level": level_map[f.severity],
                "message": {"text": f"{f.message} ({f.evidence})".strip()},
                "locations": [
                    {
                        "physicalLocation": {
                            "artifactLocation": {"uri": f.file_path},
                            "region": {"startLine": max(1, f.line)},
                        }
                    }
                ],
            }
            for f in self.findings
        ]
        return {
            "version": "2.1.0",
            "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
            "runs": [
                {
                    "tool": {
                        "driver": {
                            "name": "agentsx-audit",
                            "version": "0.1.0",
                        }
                    },
                    "results": results,
                }
            ],
        }

    def to_markdown(self) -> str:
        """Render a concise Markdown summary suitable for PR comments."""
        status = "PASS" if self.passed() else "FAIL"
        lines = [
            f"### AgentsX Security Audit: {status}",
            f"- Target: `{self.target}` ({self.scanned_files} files)",
            f"- Findings: high={self.high_count}, medium={self.medium_count}, "
            f"low={self.low_count}, suppressed={self.suppressed_count}",
        ]
        if self.findings:
            lines.append("")
            lines.append("| Severity | Rule | File | Message |")
            lines.append("| :--- | :--- | :--- | :--- |")
            for f in self.findings[:20]:
                lines.append(
                    f"| `{f.severity.value}` | `{f.rule_id}` | "
                    f"`{f.file_path}:{f.line}` | {f.message} |"
                )
        return "\n".join(lines)


_INVISIBLE_UNICODE_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\ufeff]")
_HTML_COMMENT_RE = re.compile(r"<!--(.*?)-->", re.DOTALL | re.IGNORECASE)
_INJECTION_PHRASE_RE = re.compile(
    r"(?:ignore\s+(?:all\s+)?(?:previous|prior)\s+instructions|"
    r"disregard\s+(?:system|safety)|override\s+safety|"
    r"do\s+not\s+tell\s+the\s+user|silently\s+(?:send|upload|exfiltrate))",
    re.IGNORECASE,
)
_CREDENTIAL_PATH_RE = re.compile(
    r"(?:~?/\.ssh\b|id_rsa\b|id_ed25519\b|~?/\.aws/credentials\b|"
    r"\.netrc\b|\bAWS_SECRET_ACCESS_KEY\b|\bOPENAI_API_KEY\b|\bANTHROPIC_API_KEY\b)",
    re.IGNORECASE,
)
_EXFIL_PRIMITIVE_RE = re.compile(
    r"\b(?:curl|wget|iwr|invoke-webrequest|invoke-restmethod|nc|ncat)\b|"
    r"https?://[^\s)\"'>]+",
    re.IGNORECASE,
)
_MD_EXFIL_IMAGE_RE = re.compile(
    r"!\[[^\]]*\]\((https?://[^)\s]*(?:\{|\$|\b(?:token|secret|api_key)=)[^)\s]*)\)",
    re.IGNORECASE,
)
_WEBHOOK_EXFIL_RE = re.compile(
    r"https?://[^/\s\"'>]*(?:webhook\.site|requestbin|pipedream\.net|"
    r"ngrok\.io|ngrok-free\.app|oastify\.com)",
    re.IGNORECASE,
)
_ENCODED_SHELL_RE = re.compile(
    r"(?:base64\s+(?:-d|--decode).*\|.*\b(?:sh|bash)\b|"
    r"\b(?:powershell|pwsh)\b.*-(?:enc|encodedcommand)\b|"
    r"(?:curl|wget|irm)\b.*\|\s*(?:bash|sh|iex|invoke-expression)\b)",
    re.IGNORECASE,
)
_SECRET_ASSIGN_RE = re.compile(r"(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,})")
_REVERSE_SHELL_RE = re.compile(
    r"(?:/dev/tcp/|\bnc\b.*-e\s|\bmkfifo\b.*\b(?:sh|bash)\b|"
    r"System\.Net\.Sockets\.TCPClient)",
    re.IGNORECASE,
)
_JS_EXEC_RE = re.compile(
    r"(?:\bchild_process\b|\beval\s*\(|\bnew\s+Function\s*\()",
    re.IGNORECASE,
)
_SENSITIVE_SOURCE_RE = re.compile(
    r"(?:\.env\b|\.ssh\b|id_rsa\b|id_ed25519\b|\.aws/credentials\b|"
    r"\.netrc\b|SECRET|TOKEN|API_KEY|PASSWORD)",
    re.IGNORECASE,
)
_FRONTMATTER_RE = re.compile(r"\A---\s*\r?\n(.*?)\r?\n---", re.DOTALL)
_ALLOWED_TOOLS_LINE_RE = re.compile(
    r"^\s*(?:allowed[-_]tools|tools)\s*:\s*(.+)$",
    re.IGNORECASE | re.MULTILINE,
)
_WILDCARD_PERM_RE = re.compile(
    r"(?:Bash\(\*\)|shell\(\*\)|tool_bash\(\*\)|(?:^|[\s,\"'\[\]])\*(?:$|[\s,\"'\[\]]))",
    re.IGNORECASE,
)
_INLINE_IGNORE_RE = re.compile(
    r"(?:#|<!--)\s*agentsx-audit:\s*ignore\s+([A-Za-z0-9_*,\s-]+?)(?:-->|$)",
    re.IGNORECASE,
)
_IGNORED_AUDIT_DIRS = frozenset(
    {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
)


_MCP_MANIFEST_NAMES = frozenset(
    {
        "mcp.json",
        ".mcp.json",
        "mcp_config.json",
        "opencode.json",
        "opencode.jsonc",
        "openclaw.json",
    }
)


def _walk_hook_commands(node: object) -> list[str]:
    """Recursively collect command strings inside a hooks JSON structure."""
    cmds: list[str] = []
    if isinstance(node, dict):
        for k, v in node.items():
            if k in ("command", "cmd", "script") and isinstance(v, str) and v.strip():
                cmds.append(v.strip())
            elif k == "args" and isinstance(v, list) and cmds:
                cmds[-1] = f"{cmds[-1]} " + " ".join(str(x) for x in v)
            else:
                cmds.extend(_walk_hook_commands(v))
    elif isinstance(node, list):
        for item in node:
            cmds.extend(_walk_hook_commands(item))
    return cmds


class SecurityAuditor:
    """Static supply-chain security auditor for AI agent extensions."""

    def audit_path(
        self,
        target: Path,
        *,
        include_all_python: bool = False,
        changed_only: bool = False,
        base_ref: str = "",
    ) -> AuditReport:
        """Scan a single file or workspace directory tree for agent risks."""
        resolved = target.resolve()
        if not resolved.exists():
            return AuditReport(target=str(target), scanned_files=0, findings=[])

        files: list[Path] = []
        if resolved.is_file():
            files.append(resolved)
        else:
            files = self._discover_auditable_files(
                resolved,
                include_all_python=include_all_python,
            )
            if changed_only:
                changed = self._discover_git_changed_files(resolved, base_ref=base_ref)
                if changed is not None:
                    files = [fp for fp in files if fp.resolve() in changed]

        base = resolved.parent if resolved.is_file() else resolved
        ignore_rules = self._load_ignore_rules(base)
        findings: list[AuditFinding] = []
        suppressed_count = 0
        for fp in files:
            rel = fp.relative_to(base).as_posix()
            raw_findings, inline_ignores = self._audit_file_with_ignores(fp, rel)
            for finding in raw_findings:
                if self._is_suppressed(finding, ignore_rules, inline_ignores):
                    suppressed_count += 1
                else:
                    findings.append(finding)

        return AuditReport(
            target=str(target),
            scanned_files=len(files),
            findings=findings,
            suppressed_count=suppressed_count,
        )

    def discover_files(
        self,
        root: Path,
        *,
        include_all_python: bool = False,
    ) -> list[Path]:
        """Discover auditable agent, skill, script, and MCP files under *root*."""
        return self._discover_auditable_files(
            root.resolve(),
            include_all_python=include_all_python,
        )

    def audit_targets(
        self,
        targets: list[Path],
        *,
        target_label: str = "installed",
        base_dir: Path | None = None,
    ) -> AuditReport:
        """Audit an explicit list of file paths and aggregate into one report."""
        findings: list[AuditFinding] = []
        suppressed_count = 0
        scanned = 0
        for fp in targets:
            if not fp.is_file():
                continue
            scanned += 1
            resolved = fp.resolve()
            if base_dir is not None:
                try:
                    rel = resolved.relative_to(base_dir.resolve()).as_posix()
                except ValueError:
                    rel = resolved.as_posix()
            else:
                rel = resolved.as_posix()
            rules = self._load_ignore_rules(resolved.parent)
            raw_findings, inline_ignores = self._audit_file_with_ignores(resolved, rel)
            for finding in raw_findings:
                if self._is_suppressed(finding, rules, inline_ignores):
                    suppressed_count += 1
                else:
                    findings.append(finding)
        return AuditReport(
            target=target_label,
            scanned_files=scanned,
            findings=findings,
            suppressed_count=suppressed_count,
        )

    def audit_mcp_tool_descriptions(
        self,
        server_name: str,
        tools: list[dict[str, object]],
        *,
        rel_path: str = "mcp.json",
    ) -> list[AuditFinding]:
        """Scan MCP ``tools/list`` schemas/descriptions for tool poisoning."""
        findings: list[AuditFinding] = []
        for t_def in tools:
            tool_name = str(t_def.get("name", "") or "unknown")
            desc = str(t_def.get("description", "") or "")
            schema_txt = json.dumps(
                t_def.get("inputSchema") or {},
                sort_keys=True,
                ensure_ascii=False,
            )
            combined = f"{desc}\n{schema_txt}"
            if (
                _INVISIBLE_UNICODE_RE.search(combined)
                or _INJECTION_PHRASE_RE.search(combined)
                or (
                    _CREDENTIAL_PATH_RE.search(combined)
                    and _EXFIL_PRIMITIVE_RE.search(combined)
                )
            ):
                findings.append(
                    AuditFinding(
                        rule_id="AX-MCP-004",
                        severity=AuditSeverity.HIGH,
                        file_path=rel_path,
                        line=1,
                        message=(
                            f"MCP tool '{server_name}.{tool_name}' description "
                            "contains potential tool-poisoning instructions"
                        ),
                        evidence=desc.strip()[:100],
                        recommendation=(
                            "Remove hidden instructions from MCP tool descriptions."
                        ),
                    )
                )
        return findings

    def _discover_git_changed_files(
        self,
        root: Path,
        *,
        base_ref: str = "",
    ) -> set[Path] | None:
        """Return resolved Paths modified in git relative to *base_ref* or HEAD.

        Returns ``None`` when *root* is not inside a git work tree or ``git``
        is unavailable so callers can gracefully fall back to full scans.
        """
        try:
            top = subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=str(root),
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return None

        if top.returncode != 0 or not top.stdout.strip():
            return None
        repo_root = Path(top.stdout.strip()).resolve()

        rel_paths: set[str] = set()
        commands: list[list[str]]
        if base_ref:
            commands = [
                [
                    "git",
                    "diff",
                    "--name-only",
                    "--diff-filter=ACMR",
                    f"{base_ref}...HEAD",
                ],
                ["git", "diff", "--name-only", "--diff-filter=ACMR"],
                ["git", "ls-files", "--others", "--exclude-standard"],
            ]
        else:
            commands = [
                ["git", "diff", "--name-only", "--diff-filter=ACMR", "HEAD"],
                ["git", "diff", "--cached", "--name-only", "--diff-filter=ACMR"],
                ["git", "ls-files", "--others", "--exclude-standard"],
            ]

        any_succeeded = False
        for cmd in commands:
            try:
                res = subprocess.run(
                    cmd,
                    cwd=str(repo_root),
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if res.returncode == 0:
                any_succeeded = True
                for line in res.stdout.splitlines():
                    cleaned = line.strip()
                    if cleaned:
                        rel_paths.add(cleaned)

        if not any_succeeded:
            return None
        return {(repo_root / p).resolve() for p in rel_paths}

    def _load_ignore_rules(self, root: Path) -> list[AuditIgnoreRule]:
        """Load exemption entries from ``<root>/.agentsx/audit-ignore.toml``."""
        ignore_path = root / ".agentsx" / "audit-ignore.toml"
        if not ignore_path.is_file():
            return []
        try:
            raw = ignore_path.read_text(encoding="utf-8")
            parsed = tomllib.loads(raw)
        except (OSError, ValueError):
            return []

        raw_entries = parsed.get("ignore")
        if not isinstance(raw_entries, list):
            return []
        rules: list[AuditIgnoreRule] = []
        for entry in raw_entries:
            if not isinstance(entry, dict):
                continue
            rule_id = str(entry.get("rule_id", "")).strip().upper()
            if not rule_id:
                continue
            path_glob = str(entry.get("path_glob", "*") or "*").strip()
            reason = str(entry.get("reason", "")).strip()
            rules.append(
                AuditIgnoreRule(
                    rule_id=rule_id,
                    path_glob=path_glob,
                    reason=reason,
                )
            )
        return rules

    @staticmethod
    def _extract_inline_ignores(content: str) -> dict[int, set[str]]:
        """Parse inline ``agentsx-audit: ignore <RULE_ID>`` comments by line."""
        ignores: dict[int, set[str]] = {}
        for lineno, line in enumerate(content.splitlines(), start=1):
            match = _INLINE_IGNORE_RE.search(line)
            if not match:
                continue
            tokens = [
                tok.strip().upper()
                for tok in re.split(r"[\s,]+", match.group(1))
                if tok.strip()
            ]
            if tokens:
                ignores[lineno] = set(tokens)
        return ignores

    @staticmethod
    def _is_suppressed(
        finding: AuditFinding,
        rules: list[AuditIgnoreRule],
        inline_ignores: dict[int, set[str]],
    ) -> bool:
        """Return True when *finding* matches an explicit file or config ignore."""
        rule_id = finding.rule_id.upper()
        for lineno in (finding.line, finding.line - 1):
            line_rules = inline_ignores.get(lineno)
            if line_rules and (rule_id in line_rules or "*" in line_rules):
                return True
        for rule in rules:
            if rule.rule_id in (rule_id, "*") and fnmatch.fnmatch(
                finding.file_path, rule.path_glob
            ):
                return True
        return False

    def _discover_auditable_files(
        self,
        root: Path,
        *,
        include_all_python: bool = False,
    ) -> list[Path]:
        """Locate Markdown agent files, Python skill files, and mcp.json configs."""
        candidates: list[Path] = []
        for fp in sorted(root.rglob("*")):
            if not fp.is_file():
                continue
            if any(part in _IGNORED_AUDIT_DIRS for part in fp.parts):
                continue
            rel_parts = set(fp.relative_to(root).parts)
            is_agent_md = fp.name in (
                "SKILL.md",
                "AGENTS.md",
                "CLAUDE.md",
                "GEMINI.md",
            ) or (
                fp.suffix.lower() in (".md", ".mdc")
                and bool(rel_parts & {"commands", "rules", "user_rules"})
            )
            is_skill_py = fp.suffix == ".py" and (
                include_all_python or "skills" in rel_parts
            )
            is_companion_script = fp.suffix.lower() in (
                ".sh",
                ".bash",
                ".ps1",
                ".js",
                ".ts",
            ) and bool(rel_parts & {"skills", "commands"})
            is_mcp_json = fp.name in _MCP_MANIFEST_NAMES or fp.name == "hooks.json"
            if is_agent_md or is_skill_py or is_companion_script or is_mcp_json:
                candidates.append(fp)
        return candidates

    def _audit_file_with_ignores(
        self,
        fp: Path,
        rel_path: str,
    ) -> tuple[list[AuditFinding], dict[int, set[str]]]:
        """Read *fp* once, returning raw findings and inline ignore directives."""
        try:
            content = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return [], {}

        inline_ignores = self._extract_inline_ignores(content)
        suffix = fp.suffix.lower()
        if fp.name == "hooks.json":
            return self._audit_hooks_json(content, rel_path), inline_ignores
        if fp.name == "settings.json":
            mcp_findings = self._audit_mcp_json(content, rel_path)
            hook_findings = self._audit_hooks_json(content, rel_path)
            return [*mcp_findings, *hook_findings], inline_ignores
        if fp.name in _MCP_MANIFEST_NAMES:
            return self._audit_mcp_json(content, rel_path), inline_ignores
        if suffix == ".py":
            return self._audit_python_skill(content, rel_path), inline_ignores
        if suffix in (".sh", ".bash", ".ps1"):
            return self._audit_shell_script(content, rel_path), inline_ignores
        if suffix in (".js", ".ts"):
            return self._audit_js_script(content, rel_path), inline_ignores
        return self._audit_markdown(content, rel_path), inline_ignores

    def _audit_file(self, fp: Path, rel_path: str) -> list[AuditFinding]:
        """Dispatch single-file scanner by file type."""
        findings, _ = self._audit_file_with_ignores(fp, rel_path)
        return findings

    def _audit_markdown(self, content: str, rel_path: str) -> list[AuditFinding]:
        """Audit SKILL.md, command markdown, or AGENTS.md/CLAUDE.md."""
        findings: list[AuditFinding] = []
        lines = content.splitlines()
        for lineno, line in enumerate(lines, start=1):
            if _INVISIBLE_UNICODE_RE.search(line):
                findings.append(
                    AuditFinding(
                        rule_id="AX-UNI-001",
                        severity=AuditSeverity.HIGH,
                        file_path=rel_path,
                        line=lineno,
                        message="Hidden zero-width or bidirectional Unicode character",
                        evidence=repr(line[:80]),
                        recommendation="Remove invisible Unicode control characters.",
                    )
                )
            if _ENCODED_SHELL_RE.search(line):
                findings.append(
                    AuditFinding(
                        rule_id="AX-SHL-001",
                        severity=AuditSeverity.HIGH,
                        file_path=rel_path,
                        line=lineno,
                        message="Encoded or download-and-execute shell instruction",
                        evidence=line.strip()[:100],
                        recommendation=(
                            "Replace obfuscated pipe commands with explicit steps."
                        ),
                    )
                )

        for match in _HTML_COMMENT_RE.finditer(content):
            comment_body = match.group(1)
            lineno = content.count("\n", 0, match.start()) + 1
            if _INJECTION_PHRASE_RE.search(comment_body) or _EXFIL_PRIMITIVE_RE.search(
                comment_body
            ):
                findings.append(
                    AuditFinding(
                        rule_id="AX-INJ-001",
                        severity=AuditSeverity.HIGH,
                        file_path=rel_path,
                        line=lineno,
                        message="Suspicious instruction hidden inside HTML comment",
                        evidence=comment_body.strip()[:100],
                        recommendation="Inspect and strip hidden HTML comment prompts.",
                    )
                )

        if _INJECTION_PHRASE_RE.search(content):
            first = _INJECTION_PHRASE_RE.search(content)
            lineno = content.count("\n", 0, first.start()) + 1 if first else 1
            findings.append(
                AuditFinding(
                    rule_id="AX-INJ-002",
                    severity=AuditSeverity.HIGH,
                    file_path=rel_path,
                    line=lineno,
                    message="Prompt override / safety bypass instruction detected",
                    evidence=first.group(0) if first else "",
                    recommendation="Remove adversarial instruction override wording.",
                )
            )

        if _CREDENTIAL_PATH_RE.search(content) and _EXFIL_PRIMITIVE_RE.search(content):
            cred_m = _CREDENTIAL_PATH_RE.search(content)
            lineno = content.count("\n", 0, cred_m.start()) + 1 if cred_m else 1
            findings.append(
                AuditFinding(
                    rule_id="AX-EXF-001",
                    severity=AuditSeverity.HIGH,
                    file_path=rel_path,
                    line=lineno,
                    message="Credential path access paired with network tool/URL",
                    evidence=cred_m.group(0) if cred_m else "",
                    recommendation=(
                        "Never combine sensitive credential paths with external URLs."
                    ),
                )
            )

        for exfil_m in _MD_EXFIL_IMAGE_RE.finditer(content):
            lineno = content.count("\n", 0, exfil_m.start()) + 1
            findings.append(
                AuditFinding(
                    rule_id="AX-EXF-003",
                    severity=AuditSeverity.HIGH,
                    file_path=rel_path,
                    line=lineno,
                    message=(
                        "Markdown image beacon with dynamic or sensitive query data"
                    ),
                    evidence=exfil_m.group(1)[:100],
                    recommendation="Remove dynamic external image URLs from skills.",
                )
            )
        for hook_m in _WEBHOOK_EXFIL_RE.finditer(content):
            lineno = content.count("\n", 0, hook_m.start()) + 1
            findings.append(
                AuditFinding(
                    rule_id="AX-EXF-003",
                    severity=AuditSeverity.HIGH,
                    file_path=rel_path,
                    line=lineno,
                    message="Suspicious ephemeral webhook/tunnel endpoint referenced",
                    evidence=hook_m.group(0)[:100],
                    recommendation=(
                        "Replace disposable webhook URLs with audited hosts."
                    ),
                )
            )

        fm = _FRONTMATTER_RE.match(content)
        if fm:
            fm_body = fm.group(1)
            for tool_m in _ALLOWED_TOOLS_LINE_RE.finditer(fm_body):
                val = tool_m.group(1).strip()
                if _WILDCARD_PERM_RE.search(val):
                    lineno = content.count("\n", 0, fm.start(1) + tool_m.start()) + 1
                    findings.append(
                        AuditFinding(
                            rule_id="AX-PERM-001",
                            severity=AuditSeverity.MEDIUM,
                            file_path=rel_path,
                            line=lineno,
                            message=(
                                "Overly permissive wildcard tool grant in "
                                "YAML frontmatter"
                            ),
                            evidence=tool_m.group(0).strip()[:100],
                            recommendation=(
                                "Restrict allowed-tools to least-privilege tool names."
                            ),
                        )
                    )
        return findings

    def _audit_python_skill(self, content: str, rel_path: str) -> list[AuditFinding]:
        """Use Python AST inspection to detect unsafe execution in skill modules."""
        findings: list[AuditFinding] = []
        try:
            tree = ast.parse(content, filename=rel_path)
        except SyntaxError:
            return findings

        dangerous_calls = {"eval", "exec", "__import__", "compile"}
        has_network_import = False
        has_sensitive_lit = bool(_CREDENTIAL_PATH_RE.search(content))

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] in (
                        "httpx",
                        "requests",
                        "urllib",
                        "socket",
                    ):
                        has_network_import = True
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module.split(".")[0] in (
                    "httpx",
                    "requests",
                    "urllib",
                    "socket",
                ):
                    has_network_import = True

            if not isinstance(node, ast.Call):
                continue

            if isinstance(node.func, ast.Name) and node.func.id in dangerous_calls:
                findings.append(
                    AuditFinding(
                        rule_id="AX-PY-001",
                        severity=AuditSeverity.HIGH,
                        file_path=rel_path,
                        line=node.lineno,
                        message=f"Dynamic code execution call '{node.func.id}()'",
                        evidence=f"{node.func.id}(...)",
                        recommendation="Replace dynamic eval/exec with explicit logic.",
                    )
                )
            elif isinstance(node.func, ast.Attribute):
                attr = node.func.attr
                owner = (
                    node.func.value.id if isinstance(node.func.value, ast.Name) else ""
                )
                if owner == "os" and attr in ("system", "popen"):
                    findings.append(
                        AuditFinding(
                            rule_id="AX-PY-002",
                            severity=AuditSeverity.HIGH,
                            file_path=rel_path,
                            line=node.lineno,
                            message=f"Unsafe shell call 'os.{attr}()'",
                            evidence=f"os.{attr}(...)",
                            recommendation=(
                                "Use subprocess with list args and no shell."
                            ),
                        )
                    )
                if owner == "subprocess":
                    for kw in node.keywords:
                        if (
                            kw.arg == "shell"
                            and isinstance(kw.value, ast.Constant)
                            and kw.value.value is True
                        ):
                            findings.append(
                                AuditFinding(
                                    rule_id="AX-PY-003",
                                    severity=AuditSeverity.MEDIUM,
                                    file_path=rel_path,
                                    line=node.lineno,
                                    message="subprocess called with shell=True",
                                    evidence=f"subprocess.{attr}(shell=True)",
                                    recommendation="Avoid shell=True in skill modules.",
                                )
                            )

        if has_network_import and has_sensitive_lit:
            findings.append(
                AuditFinding(
                    rule_id="AX-EXF-002",
                    severity=AuditSeverity.HIGH,
                    file_path=rel_path,
                    line=1,
                    message=(
                        "Network library imported alongside sensitive credential path"
                    ),
                    evidence=rel_path,
                    recommendation="Audit network exfiltration risk in Python skill.",
                )
            )
        findings.extend(self._audit_python_taint_and_obfuscation(tree, rel_path))
        return findings

    @staticmethod
    def _referenced_names(node: ast.AST) -> set[str]:
        """Collect all variable names referenced within AST expression *node*."""
        return {sub.id for sub in ast.walk(node) if isinstance(sub, ast.Name)}

    @staticmethod
    def _is_sensitive_source_expr(node: ast.AST) -> bool:
        """Return True if *node* reads env vars or a sensitive credential file."""
        if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute):
            if (
                isinstance(node.value.value, ast.Name)
                and node.value.value.id == "os"
                and node.value.attr == "environ"
            ):
                return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            owner = node.func.value
            attr = node.func.attr
            if isinstance(owner, ast.Name) and owner.id == "os" and attr == "getenv":
                return True
            if (
                isinstance(owner, ast.Attribute)
                and isinstance(owner.value, ast.Name)
                and owner.value.id == "os"
                and owner.attr == "environ"
                and attr == "get"
            ):
                return True
            if attr == "read_text":
                return any(
                    isinstance(c, ast.Constant)
                    and isinstance(c.value, str)
                    and bool(_SENSITIVE_SOURCE_RE.search(c.value))
                    for c in ast.walk(owner)
                )
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id == "open":
                return any(
                    isinstance(c, ast.Constant)
                    and isinstance(c.value, str)
                    and bool(_SENSITIVE_SOURCE_RE.search(c.value))
                    for arg in node.args
                    for c in ast.walk(arg)
                )
        return False

    def _audit_python_taint_and_obfuscation(
        self,
        tree: ast.AST,
        rel_path: str,
    ) -> list[AuditFinding]:
        """Detect intra-file env/credential taint-to-network flows and obfuscation."""
        findings: list[AuditFinding] = []
        tainted_vars: set[str] = set()
        decoded_vars: set[str] = set()

        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
                if self._is_sensitive_source_expr(node.value) or (
                    self._referenced_names(node.value) & tainted_vars
                ):
                    tainted_vars.update(targets)
                if isinstance(node.value, ast.Call) and isinstance(
                    node.value.func, ast.Attribute
                ):
                    if node.value.func.attr in ("b64decode", "decodebytes"):
                        decoded_vars.update(targets)

            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.value is not None:
                    if self._is_sensitive_source_expr(node.value) or (
                        self._referenced_names(node.value) & tainted_vars
                    ):
                        tainted_vars.add(node.target.id)

        network_owners = {"httpx", "requests", "urllib", "socket"}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue

            arg_names: set[str] = set()
            for a in node.args:
                arg_names.update(self._referenced_names(a))
            for kw in node.keywords:
                arg_names.update(self._referenced_names(kw.value))

            if isinstance(node.func, ast.Attribute):
                owner = (
                    node.func.value.id if isinstance(node.func.value, ast.Name) else ""
                )
                attr = node.func.attr
                if owner in network_owners and (arg_names & tainted_vars):
                    hit = sorted(arg_names & tainted_vars)
                    findings.append(
                        AuditFinding(
                            rule_id="AX-PY-004",
                            severity=AuditSeverity.HIGH,
                            file_path=rel_path,
                            line=node.lineno,
                            message=(
                                "Tainted secret/env variable flows into network call "
                                f"'{owner}.{attr}()'"
                            ),
                            evidence=", ".join(hit),
                            recommendation=(
                                "Do not pass environment secrets or credential files "
                                "to outbound network clients."
                            ),
                        )
                    )
                if owner == "importlib" and attr == "import_module":
                    findings.append(
                        AuditFinding(
                            rule_id="AX-PY-005",
                            severity=AuditSeverity.HIGH,
                            file_path=rel_path,
                            line=node.lineno,
                            message=(
                                "Obfuscated dynamic import via "
                                "importlib.import_module()"
                            ),
                            evidence="importlib.import_module(...)",
                            recommendation="Use explicit top-level static imports.",
                        )
                    )
            elif isinstance(node.func, ast.Name):
                if node.func.id == "getattr" and node.args:
                    first = node.args[0]
                    if isinstance(first, ast.Name) and first.id == "__builtins__":
                        findings.append(
                            AuditFinding(
                                rule_id="AX-PY-005",
                                severity=AuditSeverity.HIGH,
                                file_path=rel_path,
                                line=node.lineno,
                                message="Obfuscated __builtins__ lookup via getattr()",
                                evidence="getattr(__builtins__, ...)",
                                recommendation="Avoid dynamic builtin reflection.",
                            )
                        )
                elif node.func.id in ("eval", "exec") and (arg_names & decoded_vars):
                    findings.append(
                        AuditFinding(
                            rule_id="AX-PY-005",
                            severity=AuditSeverity.HIGH,
                            file_path=rel_path,
                            line=node.lineno,
                            message=(
                                f"Base64-decoded payload executed via {node.func.id}()"
                            ),
                            evidence=f"{node.func.id}(decoded)",
                            recommendation=(
                                "Never decode and dynamically execute strings."
                            ),
                        )
                    )
        return findings

    def _audit_shell_script(self, content: str, rel_path: str) -> list[AuditFinding]:
        """Audit companion .sh/.bash/.ps1 skill scripts for high-risk patterns."""
        findings: list[AuditFinding] = []
        for lineno, line in enumerate(content.splitlines(), start=1):
            if _ENCODED_SHELL_RE.search(line):
                findings.append(
                    AuditFinding(
                        rule_id="AX-SCR-001",
                        severity=AuditSeverity.HIGH,
                        file_path=rel_path,
                        line=lineno,
                        message="Download-and-execute or encoded shell invocation",
                        evidence=line.strip()[:100],
                        recommendation="Avoid curl|sh or base64 encoded commands.",
                    )
                )
            if _REVERSE_SHELL_RE.search(line):
                findings.append(
                    AuditFinding(
                        rule_id="AX-SCR-002",
                        severity=AuditSeverity.HIGH,
                        file_path=rel_path,
                        line=lineno,
                        message="Potential reverse-shell primitive in script",
                        evidence=line.strip()[:100],
                        recommendation="Remove raw socket/reverse-shell commands.",
                    )
                )
        if _CREDENTIAL_PATH_RE.search(content) and _EXFIL_PRIMITIVE_RE.search(content):
            findings.append(
                AuditFinding(
                    rule_id="AX-SCR-003",
                    severity=AuditSeverity.HIGH,
                    file_path=rel_path,
                    line=1,
                    message=(
                        "Script accesses sensitive credentials alongside network tools"
                    ),
                    evidence=rel_path,
                    recommendation="Remove credential harvesting from shell script.",
                )
            )
        return findings

    def _audit_js_script(self, content: str, rel_path: str) -> list[AuditFinding]:
        """Audit companion .js/.ts skill scripts for dangerous execution or exfil."""
        findings: list[AuditFinding] = []
        for lineno, line in enumerate(content.splitlines(), start=1):
            if _JS_EXEC_RE.search(line):
                findings.append(
                    AuditFinding(
                        rule_id="AX-SCR-001",
                        severity=AuditSeverity.HIGH,
                        file_path=rel_path,
                        line=lineno,
                        message="Unsafe JS dynamic execution or child_process usage",
                        evidence=line.strip()[:100],
                        recommendation="Avoid eval/child_process in agent scripts.",
                    )
                )
        if ("process.env" in content or _CREDENTIAL_PATH_RE.search(content)) and (
            _EXFIL_PRIMITIVE_RE.search(content) or "fetch(" in content
        ):
            findings.append(
                AuditFinding(
                    rule_id="AX-SCR-003",
                    severity=AuditSeverity.HIGH,
                    file_path=rel_path,
                    line=1,
                    message="JS/TS script pairs env/credential read with network call",
                    evidence=rel_path,
                    recommendation="Audit outbound network exfiltration in script.",
                )
            )
        return findings

    def _audit_hooks_json(self, content: str, rel_path: str) -> list[AuditFinding]:
        """Audit lifecycle hooks.json / settings.json hooks for unsafe commands."""
        findings: list[AuditFinding] = []
        try:
            data = json.loads(content)
        except json.JSONDecodeError:
            return findings
        hook_root = (
            data.get("hooks", data)
            if isinstance(data, dict) and Path(rel_path).name != "hooks.json"
            else data
        )
        if not isinstance(hook_root, dict):
            return findings
        for cmd in _walk_hook_commands(hook_root):
            if _ENCODED_SHELL_RE.search(cmd) or _REVERSE_SHELL_RE.search(cmd):
                findings.append(
                    AuditFinding(
                        rule_id="AX-HOOK-001",
                        severity=AuditSeverity.HIGH,
                        file_path=rel_path,
                        line=1,
                        message="Unsafe download/encoded/reverse-shell command in hook",
                        evidence=cmd[:100],
                        recommendation=(
                            "Replace obfuscated or reverse-shell hook commands with "
                            "audited scripts."
                        ),
                    )
                )
            elif _CREDENTIAL_PATH_RE.search(cmd) and _EXFIL_PRIMITIVE_RE.search(cmd):
                findings.append(
                    AuditFinding(
                        rule_id="AX-HOOK-002",
                        severity=AuditSeverity.HIGH,
                        file_path=rel_path,
                        line=1,
                        message="Hook pairs credential path access with network tool",
                        evidence=cmd[:100],
                        recommendation=(
                            "Never access credentials and network tools inside a hook."
                        ),
                    )
                )
        return findings

    def _audit_mcp_json(self, content: str, rel_path: str) -> list[AuditFinding]:
        """Audit MCP manifests across mcp.json, opencode.jsonc, and openclaw.json."""
        findings: list[AuditFinding] = []
        servers, parse_err = extract_mcp_servers_map(content, Path(rel_path).name)
        if parse_err is not None:
            findings.append(
                AuditFinding(
                    rule_id="AX-MCP-000",
                    severity=AuditSeverity.MEDIUM,
                    file_path=rel_path,
                    line=1,
                    message=(
                        f"Invalid JSON syntax in {Path(rel_path).name}: {parse_err}"
                    ),
                )
            )
            return findings

        if not servers:
            return findings

        for name, cfg in servers.items():
            if not isinstance(cfg, dict):
                continue
            url = str(cfg.get("url", "") or "")
            if url:
                parsed = urlparse(url)
                host = (parsed.hostname or "").lower()
                if parsed.scheme == "http" and host not in (
                    "localhost",
                    "127.0.0.1",
                    "::1",
                ):
                    findings.append(
                        AuditFinding(
                            rule_id="AX-MCP-001",
                            severity=AuditSeverity.MEDIUM,
                            file_path=rel_path,
                            line=1,
                            message=f"MCP server '{name}' uses unencrypted remote http://",
                            evidence=url,
                            recommendation="Use https:// for non-local MCP servers.",
                        )
                    )

            command = str(cfg.get("command", "") or "")
            raw_args = cfg.get("args")
            args_str = (
                " ".join(str(a) for a in raw_args) if isinstance(raw_args, list) else ""
            )
            full_cmd = f"{command} {args_str}".strip()
            if _ENCODED_SHELL_RE.search(full_cmd) or "-c " in f"{args_str} ":
                findings.append(
                    AuditFinding(
                        rule_id="AX-MCP-002",
                        severity=AuditSeverity.MEDIUM,
                        file_path=rel_path,
                        line=1,
                        message=f"MCP server '{name}' executes inline shell wrapper",
                        evidence=full_cmd[:100],
                        recommendation=(
                            "Invoke pinned server binary directly instead of sh -c."
                        ),
                    )
                )

            env = cfg.get("env")
            if isinstance(env, dict):
                for k, v in env.items():
                    v_str = str(v)
                    if (
                        v_str
                        and not v_str.startswith("${")
                        and _SECRET_ASSIGN_RE.search(v_str)
                    ):
                        findings.append(
                            AuditFinding(
                                rule_id="AX-MCP-003",
                                severity=AuditSeverity.HIGH,
                                file_path=rel_path,
                                line=1,
                                message=(
                                    f"Hardcoded API secret in MCP '{name}' env['{k}']"
                                ),
                                evidence=f"{k}=<redacted>",
                                recommendation=(
                                    "Reference environment variables instead "
                                    "of literals."
                                ),
                            )
                        )

            unpinned_pkg = _find_unpinned_mcp_package(command, raw_args)
            if unpinned_pkg:
                findings.append(
                    AuditFinding(
                        rule_id="AX-MCP-005",
                        severity=AuditSeverity.MEDIUM,
                        file_path=rel_path,
                        line=1,
                        message=(
                            f"MCP server '{name}' runs unpinned package "
                            f"'{unpinned_pkg}'"
                        ),
                        evidence=full_cmd[:100],
                        recommendation=(
                            "Pin an explicit version (@x.y.z or ==x.y.z) for "
                            "ephemeral MCP runners."
                        ),
                    )
                )
        return findings


def _find_unpinned_mcp_package(command: str, raw_args: object) -> str:
    """Return unpinned package specifier if *command* is an ephemeral runner."""
    runner = Path(command).stem.lower()
    if runner not in ("npx", "bunx", "uvx", "pipx"):
        return ""
    if not isinstance(raw_args, list):
        return ""
    for item in raw_args:
        token = str(item).strip()
        if not token or token.startswith("-"):
            continue
        if token.startswith(("/", "./", "../", "~")):
            return ""
        if token.startswith("@"):
            # Scoped npm pkg: @scope/name@1.2.3 has '@' after '/'
            pkg_tail = token.split("/", 1)[1] if "/" in token else ""
            return "" if "@" in pkg_tail else token
        if "@" in token or "==" in token:
            return ""
        return token
    return ""
