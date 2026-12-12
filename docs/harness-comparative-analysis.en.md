# AgentsX Harness Design — Multi-Project Comparative Analysis

[中文](harness-comparative-analysis.md) | **English**

**Status**: Synchronized to Wave 8 (VCR recording proxy, Step-K fork, supply-chain security audit & lockfile, interactive offline HTML viewer)  
**Scope**: Sections 1–12 compare runtime kernel design across Pi, Tau, Hermes-Agent, OpenCode, and AgentsX; Section 13 benchmarks 2025–2026 deterministic testing, replay, and supply-chain security competitors.

---

## 1. Executive Summary

| Dimension | Pi (TypeScript) | Tau (Python) | Hermes-Agent (Python) | OpenCode (TypeScript) | AgentsX (Python) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Agent Loop** | Finite State Machine (FSM) | Event-driven | Event-driven | Effect functional system | Pure async generator (ReAct) |
| **Message Model** | Typed Message struct | JSONL append-only | `AgentMessage` dataclass | Protocol Message | `AgentMessage` dataclass |
| **Context Mgmt** | Branch-summarize | Token-budget compaction | `ContextCompressor` | Window manager | CJK-aware compaction + `ToolPruner` |
| **Tool System** | TS struct + sandbox | `ToolRegistry` + Schema | `ToolSpec` + plugins | Config + Effect dispatch | `@tool()` decorator + risk tiers |
| **Provider Layer** | Multi-provider interface | Factory + retry | Multi-LLM adapters | Config-driven | Dual-layer Transport/Provider |
| **Persistence** | File-tree sessions | JSONL append-only | In-memory + optional | SQLite | Dual JSONL + SQLite FTS5 |
| **Security** | Sandbox (`bubblewrap`) | Policy engine | ExecutionPolicy | Per-tool tiers | Policy + Guards + OS Sandbox + Audit/Lockfile |
| **Recovery** | Retry + fallback | Retry + auto-compact | Retry w/ backoff | Retry loops | Classified error recovery actions |
| **Extensibility** | Skills | Event listeners | Plugin hooks | Plugin Effect hooks | Observer/Interceptor API + `entry_points` + OTel |

---

## 2. Agent Loop Kernel Comparison

- **Pi (FSM)**: Explicit entry/exit transitions (`UserInput -> ContextLoad -> LLMRequest -> ToolExecute -> ContextUpdate`), predictable state traceability, linux `bubblewrap` isolation; less flexible for mid-turn steering.
- **Tau (Event-Driven)**: Concurrent LLM streams via async channels + parallel queued tool calls, strict unidirectional `tau_ai -> tau_agent -> tau_coding` layers; higher channel complexity.
- **Hermes-Agent (Event Bus)**: Central `ContextManager` + lifecycle event bus decoupling tool/plugin hooks; additional bus dispatch overhead.
- **OpenCode (Functional Effects)**: Pure intent-to-effect dispatch in TypeScript with strong side-effect isolation and rich TUI; steeper TypeScript learning curve.
- **AgentsX (Pure Async Generator)**: `run_agent_loop()` holds zero mutable internal state, yields typed `AgentEvent` items, supports mid-loop `steer_queue` interruption, post-loop `follow_up` queueing, per-step timeouts, and stateful `AgentHarness` / `AgentRuntime` orchestration.

---

## 3. Message & Context Management

AgentsX uniquely estimates mixed CJK/Latin token budgets (`estimate_tokens`: ~1.5 chars/token for CJK, ~4 for Latin, ~8 for whitespace), prunes bulky tool logs via `ToolPruner` prior to structured compaction, records immutable `CompactionEntry` audit records, and supports pre-mutation `SessionSnapshot` rollback.

---

## 4. Tool System Design

Compared with manual schemas or configuration-driven mappings, AgentsX's `@tool()` decorator derives OpenAI/Anthropic JSON Schemas directly from Python type hints (`X | Y`, `Optional`, `Literal`, `Enum`, `list[]`, `dict[]`), groups tools into lazy-loadable risk-tiered toolsets (`read`, `write`, `exec`, `web`, `orchestration`, `vision`, `mcp`), and applies head/tail output truncation (`ResourceLimits`).

---

## 5. Provider / LLM Layer

AgentsX cleanly separates retry/credentials/streaming orchestration (`Provider` ABC) from wire serialization and SSE delta reconstruction (`ProviderTransport` ABC), backed by a TOML model/pricing catalog covering 10 providers plus `GenericProvider` for arbitrary OpenAI-compatible servers.

---

## 6. Security Model & 7. Error Recovery

AgentsX layers:
1. `ExecutionPolicy` (`fnmatch` over `"tool_name:{json_args}"`, `ALLOW` / `PROMPT` / `FORBIDDEN`),
2. `PathGuard` (symlink, Windows junction/reparse, hardlink, `..` checks),
3. `CommandGuard` (pipeline & shell injection defense),
4. `ResourceLimits`,
5. `SandboxBackend` (`bwrap` / `sandbox-exec` / `env-confined`),
6. Static/AST `SecurityAuditor` + `AuditLockfile` for extensions.

Error handling maps provider errors via `classify_api_error()` to explicit `RecoveryAction` flags (`should_retry`, `should_compress`, `should_fallback`, `delay_seconds`).

---

## 8. Extensibility & 9. Persistence

- **Extensions**: `ExtensionAPI` supports both observer hooks (`on_*`) and interceptors (`pre_tool_call`, `post_tool_call`, `pre_compact`, `session_start`, `session_end`) with strict exception isolation, 4-source discovery, and `OTelTraceExtension`.
- **Sessions**: Unified `SessionBackend` over zero-dependency append-only JSONL and optional SQLite FTS5 full-text search with non-destructive branching.

---

## 10–12. Kernel Architecture Summary

AgentsX synthesizes FSM/event clarity with async-generator composability, adding CJK-aware compaction, Transport/Provider separation, ergonomic `@tool()` typing, classified recovery, and multi-layer security. OS sandboxing (`SandboxBackend`), `reversible` file snapshots, and full offline VCR/audit workflows close the prior gaps.

---

## 13. 2025–2026 Replay Testing & Supply-Chain Security Landscape (Wave 5–8)

### 13.1 Deterministic Testing, Replay & Evaluation Track

| Dimension | `pydantic-evals` | `DeepEval` / `Promptfoo` | `Inspect AI` | Braintrust / LangSmith / Phoenix | **AgentsX** |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Core Focus** | Typed eval datasets | `pytest`/YAML metrics & red-teaming | Benchmark sandbox evaluations | SaaS observability & eval dashboards | **Offline VCR replay + `pytest` blast-radius assertions + CI gate** |
| **External Agent Capture** | Logfire / OTel | SDK wrappers | Solver adapters | SDK wrappers / OTel | **`CassetteProxyServer` (OpenAI Chat / Responses / Anthropic) + `from_otlp`** |
| **Step-`K` Counterfactual Fork** | None | None | None | Limited UI replay | **`ReplayProvider(fork_at_step=K)` + `StubToolRegistry` + fork diff** |
| **Workspace Blast-Radius Assertions** | Schema validation | Text / LLM judge scores | Container scorers | Code / LLM scorers | **`assert_tool_sequence`, `assert_no_secret_leak`, `assert_only_files_modified`** |
| **Inspection UI** | Logfire SaaS | Confident / CLI | `inspect view` Web | Hosted Web Dashboard | **Zero-CDN single-file interactive HTML (`html_report.py`) + `agentsx view`** |

### 13.2 `SKILL.md` / `MCP` Supply-Chain Security Track

| Dimension | Snyk Agent Scan (`mcp-scan`) | Cisco `mcp-scanner` / `skill-scanner` | NVIDIA `SkillSpector` | **AgentsX `agentsx audit`** |
| :--- | :--- | :--- | :--- | :--- |
| **Cloud / Token Requirement** | Requires `SNYK_TOKEN` & Snyk API | Offline static + optional LLM/API | Static + optional LLM | **100% Air-gapped offline, zero tokens** |
| **Local Client Auto-Discovery** | Yes (Claude/Cursor/etc.) | Multi-source scans | Package/repo scans | **`--installed` across Claude/Cursor/Windsurf/Codex/Agents/AgentsX** |
| **Static Rules & Taint Tracking** | Regex + cloud LLM | YARA + behavioral analysis | 71 rules + AST taint tracking | **Markdown/Unicode + `.sh`/`.ps1`/`.js`/`.ts` scripts + Python AST `AX-PY-004/005` + YAML `AX-PERM-001`** |
| **MCP Poisoning & Rug Pulls** | Tool poisoning & rug pulls | Rug pulls & over-privileged tools | Least privilege & tool checks | **`--inspect-mcp` (`AX-MCP-004`) + `.agentsx/audit-lock.json` SHA-256 pinning (`AX-LOCK-001`)** |
| **Unified CI Gate** | Standalone scanner CLI | Standalone scanner CLI | SARIF PR gates | **`agentsx gate` combining audit + lockfile + cassette eval regression + baseline cost guard** |
