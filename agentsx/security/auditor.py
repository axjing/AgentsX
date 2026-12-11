"""Static supply-chain security auditor for SKILL.md, commands, .py skills, and MCP.

Scans agent extensions prior to installation or in CI gates to catch:
    - Hidden prompt-injection instructions and invisible Unicode bidi/ZWSP tricks
    - Credential probing paired with network exfiltration patterns
    - Unsafe dynamic execution in Python skills via AST inspection
    - Dangerous shell wrappers, hardcoded secrets, or plaintext HTTP in mcp.json
"""

import ast
import json
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from urllib.parse import urlparse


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
            f"low={self.low_count}",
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
_ENCODED_SHELL_RE = re.compile(
    r"(?:base64\s+(?:-d|--decode).*\|.*\b(?:sh|bash)\b|"
    r"\b(?:powershell|pwsh)\b.*-(?:enc|encodedcommand)\b|"
    r"(?:curl|wget|irm)\b.*\|\s*(?:bash|sh|iex|invoke-expression)\b)",
    re.IGNORECASE,
)
_SECRET_ASSIGN_RE = re.compile(r"(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,})")
_IGNORED_AUDIT_DIRS = frozenset(
    {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache"}
)


class SecurityAuditor:
    """Static supply-chain security auditor for AI agent extensions."""

    def audit_path(
        self,
        target: Path,
        *,
        include_all_python: bool = False,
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

        base = resolved.parent if resolved.is_file() else resolved
        findings: list[AuditFinding] = []
        for fp in files:
            rel = fp.relative_to(base).as_posix()
            findings.extend(self._audit_file(fp, rel))

        return AuditReport(
            target=str(target),
            scanned_files=len(files),
            findings=findings,
        )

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
            is_agent_md = fp.name in ("SKILL.md", "AGENTS.md", "CLAUDE.md") or (
                fp.suffix == ".md" and "commands" in rel_parts
            )
            is_skill_py = fp.suffix == ".py" and (
                include_all_python or "skills" in rel_parts
            )
            is_mcp_json = fp.name == "mcp.json"
            if is_agent_md or is_skill_py or is_mcp_json:
                candidates.append(fp)
        return candidates

    def _audit_file(self, fp: Path, rel_path: str) -> list[AuditFinding]:
        """Dispatch single-file scanner by file type."""
        try:
            content = fp.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []

        if fp.name == "mcp.json":
            return self._audit_mcp_json(content, rel_path)
        if fp.suffix == ".py":
            return self._audit_python_skill(content, rel_path)
        return self._audit_markdown(content, rel_path)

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
        return findings

    def _audit_mcp_json(self, content: str, rel_path: str) -> list[AuditFinding]:
        """Audit mcp.json server definitions for plaintext secrets and unsafe flags."""
        findings: list[AuditFinding] = []
        try:
            data = json.loads(content)
        except json.JSONDecodeError as exc:
            findings.append(
                AuditFinding(
                    rule_id="AX-MCP-000",
                    severity=AuditSeverity.MEDIUM,
                    file_path=rel_path,
                    line=1,
                    message=f"Invalid JSON syntax in mcp.json: {exc}",
                )
            )
            return findings

        servers = data.get("mcpServers", {})
        if not isinstance(servers, dict):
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
        return findings
