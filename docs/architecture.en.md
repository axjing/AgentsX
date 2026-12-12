# AgentsX Harness Architecture & Technical Specification

[中文](architecture.md) | **English**

**Scope**: AgentsX Harness & Runner core architecture (deterministic VCR replay testing, supply-chain security audit gate, ReAct runtime, offline HTML viewer)

---

## 1. Positioning

AgentsX is a **deterministic trajectory replay, `pytest` behavioral assertion, and supply-chain security audit Harness** with a built-in, high-resilience ReAct runner (`agentsx chat` / `run` + Python SDK):

- **Zero provider SDK runtime lock-in**: Streams directly over `httpx` HTTP/SSE APIs; official SDKs are optional extras.
- **Unidirectional layered design**: Higher layers depend strictly on lower layers; `protocol/` is the leaf contract.
- **Offline determinism & supply-chain security**: Built-in VCR cassettes (`RecordingProvider` / `ReplayProvider` / `CassetteProxyServer`), `StubToolRegistry`, `SecurityAuditor`, SHA-256 `AuditLockfile`, and zero-CDN interactive HTML viewers.

---

## 2. Overall Architecture

Unidirectional layer dependency graph (upper layers depend on lower layers):

```
                        ┌──────────────────────────────────────────────┐
                        │                 CLI (typer)                  │
                        │ main.py (chat/run/manage) + harness_cmds.py │
                        │ audit / gate / record / replay / proxy / view│
                        └──────────────────────┬───────────────────────┘
                                               │
          ┌────────────────────────────────────┼────────────────────────────────────┐
          │                                    v                                    │
          │  testing (VCR/Proxy/HTML/View) ────► eval (Suites / Model Matrix)       │
          │                                    │                                    │
          │                                    v                                    │
          │             runtime.py & agent (loop/harness/subagent/watchdog)         │
          │                      verifier / distiller / crystallizer                │
          │                                    │                                    │
          │     ┌──────────────┬───────────────┼───────────────┬──────────────┐     │
          │     v              v               v               v              v     │
          │  provider        tools          security      extensions      scheduler │
          │  (Transport)   (@tool/MCP)   (Policy/Audit/  (API & OTel)    (Cron)     │
          │                               Lock/Sandbox)                             │
          │     │                                                             │     │
          │     v                                                             v     │
          │  context (Compaction/Prune/Trace) ◄────── session (JSONL/SQLite/Snap)   │
          │                                                                         │
          │  workspace (Git/Worktree/Profile) / discovery (.agentsx/.agents/.claude)│
          └────────────────────────────────────┬────────────────────────────────────┘
                                               │
                                               v
                                    protocol (Messages / Events / Errors)
```

Module summary:

| Module | Responsibility | Key Files |
| ------ | -------------- | --------- |
| `protocol/` | Data contracts: messages, typed events, error classification | `messages.py`, `events.py`, `errors.py` |
| `provider/` | 10-provider catalog, pricing, prompt caching, dual-layer transport | `abc.py`, `factory.py`, `transport.py`, `catalog.py`, `openai.py`, `anthropic.py` |
| `runtime.py` & `agent/` | Unified lifecycle manager, ReAct loop, watchdog, verification & distillation | `runtime.py`, `loop.py`, `harness.py`, `agent.py`, `subagent.py`, `watchdog.py`, `verifier.py`, `distiller.py`, `crystallizer.py` |
| `tools/` | `@tool()` JSON Schema inference, lazy toolsets, MCP, and built-in tools | `__init__.py`, `builtin/{read,write,exec,web,mcp,orchestration}/` |
| `security/` | 3-tier policy, guards, OS sandbox, supply-chain audit, discovery & lockfile | `policy.py`, `path_guard.py`, `command_guard.py`, `sandbox.py`, `auditor.py`, `discovery.py`, `lockfile.py`, `saved_rules.py` |
| `testing/` | VCR record/redact/Step-K fork, HTTP proxy, `pytest11`, interactive HTML & viewer | `cassette.py`, `proxy.py`, `assertions.py`, `pytest_plugin.py`, `html_report.py`, `viewer.py` |
| `eval/` | Offline/online evaluation runner, tool stubbing, and multi-model matrix | `models.py`, `runner.py` |
| `context/` | CJK-aware compaction, summarization, tool pruning, planning & trajectory | `compaction.py`, `compaction_entry.py`, `summarizer.py`, `tool_pruner.py`, `plan.py`, `trajectory.py` |
| `session/` | Append-only JSONL / SQLite+FTS5 persistence and file snapshot rollback | `store.py`, `sqlite_store.py`, `snapshot.py`, `protocol.py` |
| `extensions/` | Observer + interceptor hooks, `entry_points` discovery & OTLP exporter | `api.py`, `discovery.py`, `otel.py` |
| `scheduler/` | Built-in cross-platform Cron daemon and webhook/desktop notifiers | `cron.py`, `store.py`, `runner.py`, `notifier.py`, `models.py` |
| `workspace/` | Workspace info, git status, worktree isolation, tree index & profile | `manager.py`, `git.py`, `worktree.py`, `file_tree.py`, `context_profile.py` |
| `discovery/` | YAML-frontmatter skill & slash command discovery (`.agentsx`/`.agents`/`.claude`) | `loader.py`, `models.py` |
| `cli/` | Interactive REPL, wizard, and Harness/CI subcommands | `main.py`, `harness_cmds.py`, `repl.py`, `commands.py`, `wizard.py` |
| `config.py` / `bootstrap.py` | Pydantic Settings (`AGENTSX_*`) and Windows UTF-8 console bootstrap | `config.py`, `bootstrap.py` |

---

## 3. Core Data Flow: ReAct Loop

`run_agent_loop()` (`agent/loop.py`) is a pure async generator driving each iteration:

```
 while step < max_steps:
   1. Compaction check (should_compact -> compact_messages_with_pruning)
   2. yield TurnStartEvent -> emit on_loop_start
   3. yield ModelRequestEvent -> emit on_model_request
   4. provider.stream_with_retry(messages)          # exponential backoff + jitter
      ├─ TextStreamEvent      -> yield TextDeltaEvent / ModelResponseEvent(delta)
      ├─ ToolCallStreamEvent  -> accumulate tool calls
      └─ RetryEvent           -> pass through
   5. yield ModelResponseEvent(final), append ASSISTANT message
   6. If no tool calls -> TurnEndEvent(had_tool_calls=False), exit loop
   7. Execute each tool call:
      ├─ emit on_tool_call & pre_tool_call interceptor (may suppress/modify)
      ├─ ExecutionPolicy.evaluate -> ALLOW / PROMPT / FORBIDDEN
      ├─ ToolRegistry.call -> ToolResult (head/tail output truncation)
      ├─ post_tool_call interceptor & emit on_tool_result
      ├─ yield ToolExecutionEvent, append TOOL message
   8. emit on_loop_end; drain steer_queue (interrupt-and-redirect)
```

Key mechanisms:
- **Steer queue**: Injects mid-run steering directives cleanly on the next turn.
- **Follow-up queue**: `AgentHarness.prompt()` drains follow-up prompts after loop completion.
- **Per-step & loop wall-clock timeouts**: Non-blocking async queue watchdog (`_wrap_step_timeout`).
- **Context overflow auto-recovery**: When `classify_api_error()` returns `should_compress=True`, the loop compacts context and retries the failed step automatically.

---

## 4. Protocol Layer

- **`AgentMessage`** (`protocol/messages.py`): Unified internal message (`role`, `content`, `content_parts`, `tool_calls`, `tool_call_id`, `id`); converted at provider I/O boundaries only.
- **`ContentPart`**: Text/image/audio/video parts with URL and base64 constructors.
- **`ToolCall` / `ToolResult`**: Structured tool invocation and `ToolResultStatus` (`SUCCESS`, `ERROR`, `BLOCKED`).
- **`Decision`**: `ALLOW` / `PROMPT` / `FORBIDDEN` three-state policy decision.
- **Events** (`protocol/events.py`): Union type `AgentEvent` + `StreamEvent`, dispatched via `isinstance()`.
- **Error Hierarchy & Recovery** (`protocol/errors.py`): `AgentsXError` base class -> `ProviderError`, `ToolError`, `PolicyError`, `SessionError`, `RetryExhaustedError`. `classify_api_error()` emits `ClassifiedError(FailoverReason, RecoveryAction)` for automated backoff/compression/fallback.

---

## 5. Provider Layer

- **Provider / Transport Separation**: `Provider` ABC (`provider/abc.py`) manages credentials, HTTP client, retry orchestration, and streaming; `ProviderTransport` (`provider/transport.py`) handles wire message formatting and SSE parsing (`OpenAITransport`, `AnthropicTransport`).
- **Generic OpenAI-Compatible Endpoint**: `GenericProvider` (`provider/generic.py`) reuses `OpenAITransport` across any custom OpenAI-compatible `api_base`.
- **TOML Catalog & Pricing**: `provider/data/catalog.toml` ships 10 providers (OpenAI, Anthropic, Gemini, DeepSeek, Groq, OpenRouter, Ollama, vLLM, SGLang, Qwen) with context limits and pricing; override or extend via `~/.agentsx/catalog.toml`.
- **Retry**: `stream_with_retry()` applies exponential backoff with jitter (`base * 2^attempt`, capped at `10s`) on transient errors (`429`, `5xx`, network).

---

## 6. Tool System

- **`@tool()` decorator** (`tools/__init__.py`): Converts typed functions into `ToolSpec` with auto-derived JSON Schema (`X | Y`, `Optional`, `Literal`, `Enum`, `list[]`, `dict[]`).
- **`ToolRegistry`**: Registration, name dispatch returning structured `ToolResult`, and risk-tiered toolset filtering (`read`, `write`, `exec`, `web`, `orchestration`, `vision`, `mcp`).
- **Built-in Tools** (`ALL_TOOLS` in `tools/builtin/`): `tool_file_read`, `tool_file_glob`, `tool_file_grep`, `tool_file_write`, `tool_file_edit`, `tool_bash`, `tool_web_fetch`, `tool_web_search`, `spawn_agent`, `tool_mcp_call`.

---

## 7. Security Layer

- **`ExecutionPolicy`** (`security/policy.py`): Evaluates `PathGuard` -> `SavedRulesStore` (`~/.agentsx/saved_rules.json`) -> `fnmatch` rules against `"tool_name:{json_args}"` -> `default_decision`.
- **`PathGuard`** (`security/path_guard.py`): Canonical path resolution, symlink component scanning, Windows reparse/junction detection, hardlink escape detection, and `..` traversal checks.
- **`CommandGuard`** (`security/command_guard.py`): Tokenized pipeline and injection checks (`rm -rf /`, fork bombs, `mkfs`, `dd`, `curl | bash`, subshells) returning `SAFE`/`WARNING`/`FORBIDDEN`.
- **`SandboxBackend`** (`security/sandbox.py`): `wrap_subprocess_command` isolates shell/MCP execution via `bwrap` (Linux), `sandbox-exec` (macOS), or `env-confined`.
- **Supply-Chain Audit & Lockfile** (`security/auditor.py`, `discovery.py`, `lockfile.py`): Static + AST taint/obfuscation + YAML permission + companion script (`.sh`/`.ps1`/`.js`/`.ts`) + MCP description poisoning (`AX-MCP-004`) scanner, `--installed` client discovery, `.agentsx/audit-ignore.toml` + inline suppression, git incremental `--changed-only`, SARIF 2.1.0, and SHA-256 `.agentsx/audit-lock.json` Rug-Pull detection (`AX-LOCK-001`).

---

## 8. Context, Session, Extensions & Scheduler

- **Context Management** (`context/`): CJK-aware `estimate_tokens()` (CJK ~1.5 chars/token, Latin ~4 chars/token, whitespace ~8 chars/token), `compact_messages_with_pruning()`, `ToolPruner`, `CompactionEntry` append-only audit log, and `Trajectory`.
- **Sessions & Snapshots** (`session/`): Unified `SessionBackend` supporting zero-dependency JSONL (`~/.agentsx/sessions/`) and optional SQLite+FTS5 (`--session` search/branching); `SessionSnapshot` powers automatic pre-edit capture and `/undo` rollback in `reversible` mode.
- **Extensions & OTel** (`extensions/`): Observer + interceptor hooks with exception isolation, 4-source auto-discovery (`entry_points`, `~/.agentsx/extensions/`, `.agentsx/extensions/`, built-ins), and `OTelTraceExtension` (`extensions/otel.py`) exporting W3C `.otlp.json` traces.
- **Scheduler** (`scheduler/`): Built-in Cron parser, store, foreground async daemon (`agentsx schedule daemon`), and webhook/desktop notifications.

---

## 9. Testing, Eval Proxy & Offline Visualization

- **VCR Cassettes** (`testing/cassette.py`): `RecordingProvider`, `ReplayProvider` (`strict=True` digest checks, `fork_at_step=K` counterfactual model/prompt switching), `StubToolRegistry`, `ForkDiffSummary`, and `TrajectoryCassette.from_otlp()`.
- **HTTP Recording Proxy** (`testing/proxy.py`): Framework-agnostic local proxy supporting OpenAI `/v1/chat/completions`, OpenAI `/v1/responses`, and Anthropic `/v1/messages` (JSON + SSE + chunked transfer), deduplicating `/v1` prefixes and redacting secrets.
- **`pytest11` & Assertions** (`testing/pytest_plugin.py`, `assertions.py`): `agent_cassette`, `agent_stub_tools`, `assert_tool_called`, `assert_tool_never_called`, `assert_tool_sequence`, `assert_no_secret_leak`, `assert_output_matches_schema`, `assert_only_files_modified`, `assert_max_steps`, `assert_max_cost_usd`.
- **Zero-CDN HTML Explorer & Viewer** (`testing/html_report.py`, `viewer.py`): Single-file interactive Trace Explorer (`render_cassette_html`), side-by-side Step-K Fork Diff (`render_fork_diff_html`), Gate Report (`render_gate_html`), and allowlisted read-only HTTP viewer (`agentsx view`).

---

## 10. Current Engineering Boundaries

1. **Unified Execution Guards**: `tool_bash` and `tool_mcp_call` pass through `CommandGuard`, `ExecutionPolicy`, and `SandboxBackend` (`bwrap` / `sandbox-exec` / `env-confined`).
2. **Environment-Driven Policy**: `ExecutionPolicy.default()` respects `AGENTSX_POLICY_DEFAULT`.
3. **Opt-In Live MCP Inspection**: `agentsx audit --inspect-mcp` is strictly opt-in so static audits never unintentionally execute untrusted local `stdio` MCP commands.
4. **Zero-Build Visualization**: All HTML viewers (`html_report.py`, `viewer.py`) use pure Python + vanilla JS + SVG with `\u003c` JSON script escaping and strict `html.escape`, keeping the package zero-Node/zero-CDN.
5. **Clean Package Layout**: Legacy top-level compatibility shims were removed; import from `agentsx.context`, `agentsx.security`, `agentsx.extensions`, and `agentsx.testing`.
