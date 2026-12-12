# AgentsX Official Tutorial

[中文](tutorial.md) | **English**

AgentsX is a **deterministic trajectory replay, behavioral assertion, and supply-chain security audit Harness** for AI agents (with a built-in ReAct runner, 10-provider SDK, and cross-platform scheduler).

This guide covers installation, CLI commands, Python APIs, providers, tools, layered security, testing/replay workflows, supply-chain auditing, offline HTML viewers, and environment configuration.

> For internal module design and architecture diagrams, see [Architecture & Technical Specification](architecture.en.md).

## Table of Contents

- [1. Feature Overview](#1-feature-overview)
- [2. Installation & Configuration](#2-installation--configuration)
- [3. CLI Quick Start](#3-cli-quick-start)
- [4. Python API](#4-python-api)
- [5. Provider Ecosystem](#5-provider-ecosystem)
- [6. Tool System](#6-tool-system)
- [7. Security Model](#7-security-model)
- [8. Context Management](#8-context-management)
- [9. Session Management](#9-session-management)
- [10. Extension System](#10-extension-system)
- [11. Subagents & Orchestration](#11-subagents--orchestration)
- [12. Workspace & Skill Discovery](#12-workspace--skill-discovery)
- [13. Events & Error Handling](#13-events--error-handling)
- [14. Configuration Reference](#14-configuration-reference)
- [15. Development & Validation](#15-development--validation)
- [16. Deterministic Replay, Security Audit & Visualization Workflows](#16-deterministic-replay-security-audit--visualization-workflows)

---

## 1. Feature Overview

- **VCR Trajectory Recording & Step-`K` Counterfactual Fork**: `RecordingProvider`, `ReplayProvider`, and framework-agnostic `CassetteProxyServer` (OpenAI Chat Completions / Responses API + Anthropic Messages) capture redacted `.agentsx/cassettes/` JSON files for `$0` offline replay, `StubToolRegistry` execution, and `--fork-at K` model/prompt comparisons.
- **`pytest11` Plugin & Behavioral Assertions**: Exposes `agent_cassette` and `agent_stub_tools` fixtures alongside `assert_tool_called`, `assert_tool_sequence`, `assert_no_secret_leak`, `assert_output_matches_schema`, `assert_max_cost_usd`, and `assert_only_files_modified`.
- **Supply-Chain Security Audit & Rug-Pull Lockfile**: `SecurityAuditor` inspects `SKILL.md`, commands, companion scripts (`.sh`/`.ps1`/`.js`/`.ts`), Python AST taint/obfuscation flows, YAML frontmatter wildcards, and MCP tool descriptions, supporting `--installed` client discovery, `--changed-only` git diffs, `.agentsx/audit-ignore.toml`, SHA-256 `.agentsx/audit-lock.json`, and SARIF 2.1.0.
- **Offline Single-File Visualization & OTel Export**: Zero-CDN HTML Trace / Fork-Diff / Gate Explorer (`--html-out`, `agentsx view`) and zero-heavy-dependency `OTelTraceExtension` exporting `.otlp.json`.
- **ReAct Loop & Reversible Runner**: Pure async generator core; CLI recommends `--mode reversible` (automatic `SessionSnapshot` capture and `/undo` rollback) paired with `SandboxBackend` (`bwrap` / `sandbox-exec` / `env-confined`).
- **Multi-Provider SDK & Built-in Cron**: 10 cataloged providers with token pricing & Anthropic prompt caching, `@tool()` risk-tiered tools, JSONL/SQLite+FTS5 sessions, and a cross-platform Cron daemon.

---

## 2. Installation & Configuration

### 2.1 Requirements
- Python **3.10+** (`uv` recommended)
- At least one LLM API key (only needed for live inference; offline replay, `audit`, `view`, and `examples/quick_demo` run at `$0` with zero keys)

### 2.2 Install

```bash
uv sync                 # core dependencies
uv sync --extra dev     # include ruff, mypy, pytest, pytest-asyncio
uv sync --extra openai --extra anthropic  # optional official SDKs
```

### 2.3 Basic Environment Setup

Copy `.env.example` to `.env` or run `agentsx init`:

```env
AGENTSX_MODEL_NAME=gpt-4o
AGENTSX_OPENAI_API_KEY=sk-...
AGENTSX_SANDBOX_MODE=auto
```

---

## 3. CLI Quick Start

### 3.1 Interactive Chat & Setup

```bash
# Interactive setup wizard & environment health check
agentsx init
agentsx doctor

# Interactive chat (recommended --mode reversible enables pre-edit snapshots & /undo)
agentsx chat --workspace . --mode reversible --sandbox auto --auto-verify

# Explicit model & USD budget cap
agentsx chat --model claude-sonnet-4-20250514 --max-budget 1.0

# Skip confirmations or disable all tools
agentsx chat --allow-all
agentsx chat --no-tools

# Resume session or enforce loop wall-clock timeout (seconds)
agentsx chat --session <session-id> --timeout 120
```

### 3.2 Single-Turn Execution

```bash
agentsx run "Summarize README.md"
agentsx run "Summarize README.md" --model gpt-4o-mini --max-steps 10
```

### 3.3 Core Chat/Run Options

| Flag | Commands | Description |
| :--- | :--- | :--- |
| `--model` / `-m` | `chat`, `run` | Model ID (defaults to `AGENTSX_MODEL_NAME`) |
| `--mode` | `chat`, `run` | `safe` / `reversible` / `auto` / `interactive` |
| `--sandbox` | `chat`, `run` | `off` / `auto` / `strict` subprocess isolation |
| `--system` / `-s` | `chat` | Override system prompt |
| `--no-tools` | `chat`, `run` | Disable all built-in tools |
| `--max-steps` | `chat`, `run` | Max ReAct iterations |
| `--allow-all` | `chat`, `run` | Allow all tool calls without prompt |
| `--timeout` | `chat`, `run` | Overall loop timeout in seconds |
| `--session` | `chat` | Resume existing session ID |
| `--workspace` / `-w` | `chat`, `run` | Bind file/bash tools inside directory |

### 3.4 Slash Commands inside `agentsx chat`

| Command | Description |
| :--- | :--- |
| `/sessions`, `/session show <id>`, `/session switch <id>` | Inspect and switch sessions |
| `/new [title]`, `/delete <id>`, `/branch <id> [title]`, `/title <name>` | Manage and branch conversations |
| `/status`, `/cost`, `/plan`, `/memory`, `/model <name>` | Inspect workspace, cache/USD cost, plan & hot-swap model |
| `/undo`, `/revert`, `/distill`, `/compact [force]` | Roll back edits, crystallize skills, compact context |
| `/clear`, `/help`, `/exit` | Clear history, show help, exit REPL |

---

## 4. Python API

### 4.1 Direct `run_agent_loop` Driver

```python
import asyncio
from agentsx.agent import run_agent_loop
from agentsx.protocol.messages import AgentMessage, MessageRole
from agentsx.provider import create_provider
from agentsx.security import ExecutionPolicy
from agentsx.tools import ToolRegistry
from agentsx.tools.builtin import ALL_TOOLS


async def main() -> None:
    provider = create_provider(model_name="gpt-4o")
    tools = ToolRegistry()
    tools.register_all(*ALL_TOOLS)

    messages = [
        AgentMessage(role=MessageRole.SYSTEM, content="You are a helpful assistant."),
        AgentMessage(role=MessageRole.USER, content="Read README.md and summarize it."),
    ]

    async for event in run_agent_loop(
        provider,
        messages,
        max_steps=10,
        tools=tools,
        policy=ExecutionPolicy.default(),
    ):
        print(event)


asyncio.run(main())
```

### 4.2 High-Level `Agent` & `ask(..., response_model=...)`

```python
from pydantic import BaseModel
from agentsx import Agent, ask


class ReviewResult(BaseModel):
    risk_level: str
    summary: str


async def run_sdk() -> None:
    async with Agent(model_name="gpt-4o", workspace=".", mode="reversible") as agent:
        await agent.run("What is Python?")
        await agent.run("Compare its packaging tools.")

    structured = await ask(
        "Review README.md",
        model_name="gpt-4o-mini",
        workspace=".",
        response_model=ReviewResult,
    )
    print(structured.risk_level)
```

---

## 5. Provider Ecosystem

Built-in providers in `agentsx/provider/data/catalog.toml` (override via `~/.agentsx/catalog.toml`):

| Provider | Default Base URL | Default Model |
| :--- | :--- | :--- |
| `openai` | `https://api.openai.com/v1` | `gpt-4o` |
| `anthropic` | `https://api.anthropic.com/v1` | `claude-sonnet-4-20250514` |
| `gemini` | `https://generativelanguage.googleapis.com/v1beta/openai/` | `gemini-2.0-flash` |
| `deepseek` | `https://api.deepseek.com/v1` | `deepseek-chat` |
| `groq` | `https://api.groq.com/openai/v1` | `llama-3.3-70b-versatile` |
| `openrouter` | `https://openrouter.ai/api/v1` | — |
| `ollama` | `http://localhost:11434/v1` | `llama3` |
| `vllm` | `http://localhost:8000/v1` | — |
| `sglang` | `http://localhost:30000/v1` | — |
| `qwen` | `https://dashscope.aliyuncs.com/compatible-mode/v1` | `qwen-plus` |

`create_provider()` resolves via `catalog.toml` -> slash syntax (`"gemini/gemini-2.0-flash"`) -> prefix match -> `GenericProvider` fallback.

---

## 6. Tool System

Define tools with `@tool()`, register them into `ToolRegistry`, and filter by risk tier (`read`, `write`, `exec`, `web`, `orchestration`, `vision`, `mcp`):

```python
from agentsx.tools import ToolRegistry, tool
from agentsx.tools.builtin import ALL_TOOLS


@tool(description="Compute the sum of two integers", toolset="read")
def tool_add(a: int, b: int) -> int:
    return a + b


registry = ToolRegistry()
registry.register(tool_add)
registry.register_all(*ALL_TOOLS)
registry.enable_toolset("read")
```

Built-in tools in `ALL_TOOLS`: `tool_file_read`, `tool_file_glob`, `tool_file_grep`, `tool_file_write`, `tool_file_edit`, `tool_bash`, `tool_web_fetch`, `tool_web_search`, `spawn_agent`, `tool_mcp_call`.

---

## 7. Security Model

- **`ExecutionPolicy`**: Evaluates fnmatch rules against `"tool_name:{json_args}"` (`ALLOW`, `PROMPT`, `FORBIDDEN`).
- **`PathGuard`**: Enforces workspace containment across `..` traversals, symlinks, Windows reparse/junction points, and hardlinks.
- **`CommandGuard`**: Detects destructive commands (`rm -rf /`, `mkfs`, `dd`), fork bombs, and shell injection chains (`SAFE`, `WARNING`, `DANGEROUS`, `FORBIDDEN`).
- **`SandboxBackend`**: Wraps subprocess commands via `bwrap` (Linux), `sandbox-exec` (macOS), or `env-confined`.
- **`ResourceLimits`**: Caps output (`50,000` chars) using head/tail truncation (`3,000` + `1,000`).
- **`SavedRulesStore`**: Persists approved/denied rules in `~/.agentsx/saved_rules.json`.

---

## 8. Context Management

- **CJK-aware compaction**: `estimate_tokens()` weights CJK (~1.5 chars/token), Latin (~4 chars/token), and whitespace (~8 chars/token); `compact_messages_with_pruning()` runs `ToolPruner` before summarizing older messages.
- **Audit trail**: `CompactionEntry` appends compaction records to `compaction.jsonl` / SQLite without mutating historical logs.
- **Snapshots**: `SessionSnapshot` captures pre-mutation SHA-256 hashes and contents for lossless `/undo` rollback.

---

## 9. Session Management

- **JSONL Backend (Default)**: Zero-dependency file trees under `~/.agentsx/sessions/<id>/` (`meta.json`, `messages.jsonl`, `compaction.jsonl`).
- **SQLite + FTS5 Backend**: Full-text search across sessions via `create_session_store("sqlite")` or `create_sqlite_store(...)`.
- **Branching**: `store.branch(source_id, ...)` forks message history non-destructively.

---

## 10. Extension System

`ExtensionAPI` provides observer (`EVENT_ON_*`) and interceptor (`EVENT_PRE_TOOL_CALL`, `EVENT_POST_TOOL_CALL`, `EVENT_PRE_COMPACT`, `EVENT_SESSION_START`, `EVENT_SESSION_END`) hooks with isolated error handling. Discovers plugins from `entry_points(group="agentsx.extensions")`, `~/.agentsx/extensions/`, `.agentsx/extensions/`, and built-in modules (including `OTelTraceExtension`).

---

## 11. Subagents & Orchestration

`spawn_agent` delegates scoped tasks via `Orchestrator` (`max_active=5`, `max_spawn_depth=2`) using isolated `SubAgentRuntime` instances (`leaf` read-only role vs `orchestrator` role).

---

## 12. Workspace & Skill Discovery

- `WorkspaceManager`, `FileTreeIndex`, `GitWatcher`, `WorktreeSession`, and `ContextProfile` (`coding` vs `general` posture).
- `agentsx.discovery` discovers YAML-frontmatter `.md` commands and `SKILL.md` bundles across `.agentsx/`, `.agents/`, and `.claude/`.

---

## 13. Events & Error Handling

Key `AgentEvent` types: `AgentStartEvent`, `AgentEndEvent`, `TurnStartEvent`, `TurnEndEvent`, `ModelRequestEvent`, `TextDeltaEvent`, `ModelResponseEvent`, `ToolExecutionStartEvent`, `ToolExecutionEvent`, `CompactionEvent`, `PromptEvent`, `RetryEvent`, `ErrorEvent`, `WatchdogEvent`.

`classify_api_error()` maps provider failures to `FailoverReason` + `RecoveryAction` (automatic context compression on overflow, exponential backoff on `429`/`5xx`, fallback hints).

---

## 14. Configuration Reference

Complete `AGENTSX_*` settings from `agentsx/config.py` (`AgentsXSettings`):

| Variable | Default | Description |
| :--- | :--- | :--- |
| `AGENTSX_MODEL_NAME` | `gpt-4o` | Default LLM model |
| `AGENTSX_API_KEY` | empty | Default API key |
| `AGENTSX_API_BASE` | empty | Default API base URL |
| `AGENTSX_MAX_STEPS` | `25` | Max iterations per turn (`1`–`200`) |
| `AGENTSX_COMPACT_MAX_TOKENS` | `80000` | Auto-compaction token budget (`0` = message count only) |
| `AGENTSX_SYSTEM_PROMPT` | Default prompt | Default system instructions |
| `AGENTSX_SESSION_DIR` | empty | Session directory (empty -> `~/.agentsx/sessions/`) |
| `AGENTSX_DISCOVERY_DIR` | empty | Discovery root (empty -> `~/.agentsx/`) |
| `AGENTSX_POLICY_DEFAULT` | `prompt` | Default policy (`allow` / `prompt` / `forbidden`) |
| `AGENTSX_SANDBOX_MODE` | `off` | Subprocess sandbox (`off` / `auto` / `strict`) |
| `AGENTSX_OPENAI_API_KEY` / `_API_BASE` | empty | OpenAI overrides |
| `AGENTSX_ANTHROPIC_API_KEY` / `_API_BASE` | empty | Anthropic overrides |
| `AGENTSX_GEMINI_API_KEY` | empty | Gemini key |
| `AGENTSX_DEEPSEEK_API_KEY` | empty | DeepSeek key |
| `AGENTSX_GROQ_API_KEY` | empty | Groq key |
| `AGENTSX_OPENROUTER_API_KEY` | empty | OpenRouter key |
| `AGENTSX_VLLM_API_KEY` / `_API_BASE` | empty | vLLM overrides |
| `AGENTSX_SGLANG_API_KEY` / `_API_BASE` | empty | SGLang overrides |
| `AGENTSX_QWEN_API_KEY` / `_API_BASE` | empty | Qwen (DashScope) overrides |
| `AGENTSX_TOOL_TIMEOUT` | `30` | Default tool timeout (`1`–`600`s) |
| `AGENTSX_EXEC_TIMEOUT` | `120` | Shell command timeout (`1`–`3600`s) |
| `AGENTSX_SHELL` | empty | Explicit shell override (`pwsh`/`powershell`/`bash`) |
| `AGENTSX_PROVIDER_RETRY_COUNT` | `3` | Retry count (`0`–`10`) |
| `AGENTSX_PROVIDER_RETRY_BASE_DELAY` | `1.0` | Retry base delay (seconds) |
| `AGENTSX_LOOP_TIMEOUT` | `0` | Overall loop wall-clock timeout (`0` = disabled) |
| `AGENTSX_MAX_TOOL_OUTPUT` | `50000` | Max characters per tool output (`0` = unlimited) |
| `AGENTSX_WEB_SEARCH_URL` | DuckDuckGo HTML | Web search URL |
| `AGENTSX_WEB_USER_AGENT` | AgentsX UA | HTTP User-Agent header |
| `AGENTSX_OTLP_ENDPOINT` | empty | Optional OTLP HTTP/JSON endpoint URL |

---

## 15. Development & Validation

```bash
uv sync --extra dev
uv run ruff check agentsx/ tests/ examples/
uv run ruff format --check agentsx/ tests/ examples/
uv run mypy agentsx/ tests/ --strict
uv run python -m pytest -v
uv run python -m pytest examples/quick_demo/test_demo.py -v
uv run agentsx audit . --strict
uv run agentsx gate examples/quick_demo --strict
```

Coding rules (see [AGENTS.md](../AGENTS.md)): Python 3.10+ native unions (`X | Y`, no `from __future__`), `(str, Enum)` instead of `StrEnum`, max 88 chars/line, Google-style docstrings, strict `mypy` annotations.

---

## 16. Deterministic Replay, Security Audit & Visualization Workflows

### 16.1 Recording & Framework-Agnostic Proxy (`record` / `proxy` / `import-trace`)

```bash
# Record an AgentsX run (optionally emitting .agentsx/traces/*.otlp.json)
agentsx record "Fix failing tests" --cassette .agentsx/cassettes/fix.json --trace

# Record any external agent (Claude Code, Codex, OpenAI SDK, LangGraph) via local proxy
agentsx proxy --upstream https://api.openai.com/v1 --cassette .agentsx/cassettes/ext.json --port 8787

# Convert existing OTLP .otlp.json traces into replayable cassettes
agentsx import-trace .agentsx/traces/sess.otlp.json --cassette .agentsx/cassettes/imported.json
```

### 16.2 `$0` Offline Replay, Step-`K` Fork & HTML Viewer (`replay` / `view`)

```bash
# Replay deterministically offline with stubbed tools and Rich fork tree
agentsx replay .agentsx/cassettes/fix.json --stub-tools --diff

# Fork at step 3 with a cheaper model and export side-by-side HTML diff
agentsx replay .agentsx/cassettes/fix.json --fork-at 3 --model deepseek-chat --diff --html-out fork.html

# Inspect any cassette, OTLP trace, or gate JSON offline, or browse workspace hub
agentsx view .agentsx/cassettes/fix.json --open
agentsx view . --serve --port 8765 --open
```

### 16.3 `pytest11` Plugin & Trace Assertions

```python
import pytest
from pydantic import BaseModel
from agentsx import Agent
from agentsx.testing import (
    assert_max_cost_usd,
    assert_no_secret_leak,
    assert_output_matches_schema,
    assert_tool_sequence,
)


class Summary(BaseModel):
    ok: bool


@pytest.mark.asyncio
async def test_workflow(agent_cassette, agent_stub_tools, tmp_path):
    provider = agent_cassette(strict=False)
    tools = agent_stub_tools()
    async with Agent(provider=provider, tools=tools, workspace=tmp_path, mode="safe") as agent:
        events = [ev async for ev in agent.run("Inspect SKILL.md")]

    assert_tool_sequence(events, ["tool_file_read"])
    assert_no_secret_leak(events)
    assert_max_cost_usd(events, "gpt-4o-mini", max_usd=0.05)
```

### 16.4 Supply-Chain Audit, Lockfile & CI Gate (`audit` / `gate`)

```bash
# Audit local workspace or all installed client configs (Claude/Cursor/Windsurf/Codex/AgentsX)
agentsx audit . --strict
agentsx audit --installed --strict

# Incremental git audit; lock & verify SHA-256 baseline against Rug Pulls
agentsx audit . --changed-only --base-ref origin/main
agentsx audit . --lock
agentsx audit . --verify-lock --inspect-mcp

# Unified CI Gate -> Markdown PR summary & interactive HTML report
agentsx gate . --verify-lock --baseline main-gate.json --max-cost-delta-pct 15 \
  --markdown-out agentsx-gate.md --html-out agentsx-gate.html
```
