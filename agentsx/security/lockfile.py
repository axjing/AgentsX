"""Deterministic SHA-256 lockfile for skill/MCP supply-chain drift detection."""

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from agentsx.security.auditor import AuditFinding, AuditSeverity

LOCKFILE_VERSION = 1
DEFAULT_LOCKFILE_REL = Path(".agentsx") / "audit-lock.json"


def compute_file_sha256(path: Path) -> str:
    """Compute hex SHA-256 digest of *path* bytes."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_mcp_tool_sha256(tool_def: dict[str, object]) -> str:
    """Compute canonical SHA-256 fingerprint for an MCP tool schema/description."""
    canonical = json.dumps(
        {
            "name": str(tool_def.get("name", "")),
            "description": str(tool_def.get("description", "")),
            "inputSchema": tool_def.get("inputSchema") or {},
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AuditLockfile:
    """Pinned hashes for audited extension files and optional MCP tool schemas."""

    version: int = LOCKFILE_VERSION
    generated_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    files: dict[str, str] = field(default_factory=dict)
    mcp_tools: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        """Serialize lockfile to JSON-compatible dictionary."""
        return {
            "version": self.version,
            "generated_at": self.generated_at,
            "files": dict(sorted(self.files.items())),
            "mcp_tools": dict(sorted(self.mcp_tools.items())),
        }

    def save(self, path: Path) -> Path:
        """Write lockfile deterministically to *path*."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.to_dict(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return path

    @classmethod
    def load(cls, path: Path) -> "AuditLockfile":
        """Load AuditLockfile from *path*."""
        raw = json.loads(path.read_text(encoding="utf-8"))
        files_raw = raw.get("files")
        mcp_raw = raw.get("mcp_tools")
        return cls(
            version=int(raw.get("version", LOCKFILE_VERSION)),
            generated_at=str(raw.get("generated_at", "")),
            files={
                str(k): str(v)
                for k, v in (files_raw.items() if isinstance(files_raw, dict) else [])
            },
            mcp_tools={
                str(k): str(v)
                for k, v in (mcp_raw.items() if isinstance(mcp_raw, dict) else [])
            },
        )


def generate_lockfile(
    root: Path,
    files: list[Path],
    *,
    mcp_tools: dict[str, dict[str, object]] | None = None,
) -> AuditLockfile:
    """Build an AuditLockfile pinning *files* and optional *mcp_tools*."""
    resolved_root = root.resolve()
    file_hashes: dict[str, str] = {}
    for fp in sorted(files):
        resolved_fp = fp.resolve()
        try:
            rel = resolved_fp.relative_to(resolved_root).as_posix()
        except ValueError:
            rel = resolved_fp.as_posix()
        file_hashes[rel] = compute_file_sha256(resolved_fp)

    tool_hashes: dict[str, str] = {}
    if mcp_tools:
        for key, schema in sorted(mcp_tools.items()):
            tool_hashes[key] = compute_mcp_tool_sha256(schema)

    return AuditLockfile(files=file_hashes, mcp_tools=tool_hashes)


def verify_lockfile(
    root: Path,
    current_files: list[Path],
    lock_path: Path,
    *,
    mcp_tools: dict[str, dict[str, object]] | None = None,
) -> list[AuditFinding]:
    """Compare *current_files* and *mcp_tools* against saved *lock_path*.

    Emits ``AX-LOCK-001`` HIGH findings when files or MCP tool schemas have
    changed, been added without re-locking, or disappeared ("rug pull").
    """
    if not lock_path.is_file():
        return [
            AuditFinding(
                rule_id="AX-LOCK-001",
                severity=AuditSeverity.HIGH,
                file_path=lock_path.as_posix(),
                line=1,
                message="Audit lockfile missing; cannot verify supply-chain hashes",
                evidence=str(lock_path),
                recommendation="Run 'agentsx audit --lock' to generate lockfile.",
            )
        ]

    expected = AuditLockfile.load(lock_path)
    resolved_root = root.resolve()
    actual_map: dict[str, Path] = {}
    for fp in current_files:
        resolved_fp = fp.resolve()
        try:
            rel = resolved_fp.relative_to(resolved_root).as_posix()
        except ValueError:
            rel = resolved_fp.as_posix()
        actual_map[rel] = resolved_fp

    findings: list[AuditFinding] = []
    for rel, expected_sha in sorted(expected.files.items()):
        fp_or_none = actual_map.get(rel)
        if fp_or_none is None:
            findings.append(
                AuditFinding(
                    rule_id="AX-LOCK-001",
                    severity=AuditSeverity.HIGH,
                    file_path=rel,
                    line=1,
                    message=f"Locked artifact '{rel}' is missing",
                    evidence=expected_sha[:16],
                    recommendation="Verify deletion and refresh lockfile.",
                )
            )
            continue
        actual_sha = compute_file_sha256(fp_or_none)
        if actual_sha != expected_sha:
            findings.append(
                AuditFinding(
                    rule_id="AX-LOCK-001",
                    severity=AuditSeverity.HIGH,
                    file_path=rel,
                    line=1,
                    message=(
                        f"Supply-chain drift detected in '{rel}' vs audit-lock.json"
                    ),
                    evidence=f"{expected_sha[:12]} -> {actual_sha[:12]}",
                    recommendation=(
                        "Review diff and re-lock via 'agentsx audit --lock'."
                    ),
                )
            )

    for rel in sorted(set(actual_map) - set(expected.files)):
        findings.append(
            AuditFinding(
                rule_id="AX-LOCK-001",
                severity=AuditSeverity.HIGH,
                file_path=rel,
                line=1,
                message=f"Unlocked extension artifact '{rel}' added since lock",
                evidence=rel,
                recommendation="Audit new file and update via 'agentsx audit --lock'.",
            )
        )

    if mcp_tools is not None and expected.mcp_tools:
        for key, expected_sha in sorted(expected.mcp_tools.items()):
            tool_def = mcp_tools.get(key)
            if tool_def is None:
                findings.append(
                    AuditFinding(
                        rule_id="AX-LOCK-001",
                        severity=AuditSeverity.HIGH,
                        file_path="mcp.json",
                        line=1,
                        message=f"Locked MCP tool '{key}' disappeared",
                        evidence=key,
                        recommendation="Verify MCP server version and refresh lock.",
                    )
                )
                continue
            actual_sha = compute_mcp_tool_sha256(tool_def)
            if actual_sha != expected_sha:
                findings.append(
                    AuditFinding(
                        rule_id="AX-LOCK-001",
                        severity=AuditSeverity.HIGH,
                        file_path="mcp.json",
                        line=1,
                        message=f"MCP rug-pull drift detected on tool '{key}'",
                        evidence=f"{expected_sha[:12]} -> {actual_sha[:12]}",
                        recommendation=(
                            "Inspect MCP tool description changes before use."
                        ),
                    )
                )

    return findings
