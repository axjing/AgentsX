# AgentsX

**English** | [简体中文](README.zh-CN.md)

**The Deterministic Replay, `pytest` Behavioral Testing, and Supply-Chain Security Harness for AI Agents** *(with an open-standards coding & automation runner built in).*

> Think of **AgentsX** as **`VCR.py` + `pytest` Boundary Assertions + Snyk-style Supply-Chain Audit** for AI agents — plus a snapshot-protected reference runner when you want an out-of-the-box coding agent.

## What Problem Does AgentsX Solve? (15-Second Mental Model)

```
  Any AI Agent (OpenAI SDK / Anthropic / LangGraph / Claude Code / Codex / AgentsX Runner)
         │
         ├──▶ 1. Record & Replay (`agentsx proxy` / `record` / `replay` / `import-trace`)
         │         • Capture real LLM JSON/SSE turns once into redacted Cassette JSON
         │         • Replay offline at $0 in CI or fork from Step K (`--fork-at K --model ...`)
         │
         ├──▶ 2. Behavioral Boundary `pytest` Testing (`agent_proxy`, `agent_workspace`, `BehaviorContract`)
         │         • Enforce allowed/forbidden tools, step & USD cost caps, zero secret leaks
         │         • Hash-verify exact filesystem blast radius (`assert_only_files_modified`)
         │
         ├──▶ 3. Supply-Chain Security Audit (`agentsx audit` / `agentsx gate` / SARIF)
         │         • Scan SKILL.md, AGENTS.md, CLAUDE.md, scripts & mcp.json (AST taint + unpinned npx/uvx)
         │         • Pin hashes against rug-pulls (`audit-lock.json`) and emit PR Markdown / HTML / SARIF
         │
         └──▶ 4. Built-in Open-Standards Runner (`agentsx chat` / `run` / `ask()`)
                   • Snapshot-protected `reversible` mode (`/undo`), AGENTS.md, SKILL.md, MCP, OS sandbox
```

## Try Two `$0` Offline Demos in 30 Seconds

No API keys required:

```bash
uv sync
# 1) External HTTP agent (OpenAI JSON/SSE) + workspace blast radius + BehaviorContract
uv run python -m pytest examples/proxy_boundary_demo/test_external_agent.py -v

# 2) Built-in Agent + offline Cassette replay + strict Skill/MCP supply-chain CI gate
uv run python -m pytest examples/quick_demo/test_demo.py -v
uv run agentsx gate examples/quick_demo --strict --markdown-out agentsx-gate.md --html-out agentsx-gate.html
```

Or scaffold AgentsX into any existing repository in one command:

```bash
uv run agentsx init --harness
```

This generates `.agentsx/behavior_contract.json`, `.agentsx/audit-lock.json`, `tests/test_agent_harness.py`, and `.github/workflows/agentsx-gate.yml`.

## Core Workflows

### 1. Test *Any* External Agent in `pytest` (`agent_proxy` + `agent_workspace` + `BehaviorContract`)

You do **not** have to migrate your existing OpenAI SDK, Anthropic SDK, LangGraph, or CLI agent to `AgentsX`. Point its `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` at `agent_proxy`:

```python
import pytest
from agentsx.testing import BehaviorContract, assert_boundary_contract


@pytest.mark.asyncio
async def test_external_agent_boundaries(agent_proxy, agent_workspace):
    agent_workspace.seed_files({"config.json": '{"timeout_seconds": 10}\n'})

    # --agentsx-record=once records live once; default CI mode replays offline at $0
    async with agent_proxy(upstream_url="https://api.openai.com/v1") as proxy:
        await run_your_own_agent(base_url=proxy.url, workspace=agent_workspace.root)

    contract = BehaviorContract(
        required_tools=["edit_config"],
        forbidden_tools=["delete_prod_db", "shell_exec"],
        max_steps=6,
        model_name="gpt-4o-mini",
        max_cost_usd=0.05,
        allowed_modified_globs=["config.json"],
        no_secret_leak=True,
    )
    assert_boundary_contract(proxy.events, contract, changed=agent_workspace)
```

Or run the HTTP proxy standalone from the CLI:

```bash
# Record live OpenAI / Anthropic / Gemini turns once
uv run agentsx proxy --upstream https://api.openai.com/v1 --cassette .agentsx/cassettes/ext.json --port 8787

# Replay that exact cassette offline ($0, JSON or SSE across OpenAI/Responses/Anthropic/Gemini)
uv run agentsx proxy --replay --cassette .agentsx/cassettes/ext.json --port 8787
```

### 2. Time-Travel Forking (`--fork-at K`), Universal Trace Import, & Offline HTML Viewer

```bash
# Auto-detect and import OTLP (.otlp.json), Antigravity transcript.jsonl, or Pi/chat JSONL
uv run agentsx import-trace .agentsx/traces/sess.otlp.json --cassette .agentsx/cassettes/sess.json
uv run agentsx import-trace ~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript.jsonl --cassette .agentsx/cassettes/agy.json

# Replay offline with stubbed side-effect tools, or branch at Step 3 onto another model
uv run agentsx replay .agentsx/cassettes/fix_app.json --stub-tools --diff --html-out fork-diff.html
uv run agentsx replay .agentsx/cassettes/fix_app.json --fork-at 3 --model deepseek-chat --diff

# Inspect cassettes, OTLP traces, or gate reports in a zero-CDN offline HTML viewer
uv run agentsx view .agentsx/cassettes/fix_app.json --open
```

### 3. Supply-Chain Security Audit & PR CI Gate (`audit` + `gate` + SARIF)

```bash
# Audit local repo or auto-discover 14 installed ecosystems (Antigravity, Pi, OpenCode,
# OpenClaw, Trae, WorkBuddy/CodeBuddy, Doubao, MarsCode, Claude, Cursor, Windsurf, Codex)
uv run agentsx audit . --strict --sarif-out agentsx-audit.sarif
uv run agentsx audit --installed --strict
uv run agentsx audit --installed --client antigravity,pi,opencode --strict
uv run agentsx audit . --lock && uv run agentsx audit . --verify-lock

# Unified CI gate: Audit + Lockfile + Eval regression -> Markdown, HTML & GitHub SARIF
uv run agentsx gate . --verify-lock --strict --markdown-out agentsx-gate.md --html-out agentsx-gate.html --sarif-out agentsx-audit.sarif
```

Detects hidden Unicode Bidi/ZWSP attacks (`AX-UNI-001`), HTML comment & prompt overrides (`AX-INJ-001`/`002`), Markdown image beacon / webhook exfiltration (`AX-EXF-003`), AST Python taint-to-network flows (`AX-PY-004`), hardcoded MCP secrets (`AX-MCP-003`), live MCP tool poisoning (`AX-MCP-004`), unpinned ephemeral `npx`/`uvx` MCP servers (`AX-MCP-005`), and unsafe `hooks.json` shell commands (`AX-HOOK-001`/`002`) across `mcp.json`, `mcp_config.json`, `opencode.json(c)`, `openclaw.json`, `hooks.json`, `AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, and `rules/`. Users can extend client paths declaratively in `~/.agentsx/clients.toml`.

### 4. Built-in Open-Standards Runner & Multi-Model Eval

```bash
# Side-by-side multi-model matrix (pass rate, latency, tokens, USD cost)
uv run agentsx eval eval_suite.json --models gpt-4o-mini,deepseek-chat,qwen-plus --fail-on-error

# Snapshot-protected interactive runner (--mode reversible with /undo, AGENTS.md, SKILL.md, MCP)
uv run agentsx init
uv run agentsx chat --workspace . --auto-verify --sandbox auto --max-budget 1.0
uv run agentsx doctor
```

## CLI Command Map (`agentsx --help`)

| Panel | Commands | Purpose |
| :--- | :--- | :--- |
| **Record & Replay (VCR Harness)** | `record`, `replay`, `proxy`, `import-trace`, `view` | Record LLM calls/HTTP traffic, `$0` replay, step-`K` fork, OTLP import, offline HTML |
| **Behavioral Testing & CI Gate** | `eval`, `gate`, `init --harness` | Multi-model eval, unified PR CI gate, 1-command repo harness scaffold |
| **Supply-Chain Security Audit** | `audit` | Static AST/prompt/MCP scanner, lockfile anti-tamper, `--sarif-out`, `--installed` |
| **Built-in Open-Standards Runner** | `chat`, `run`, `doctor`, `skills`, `mcp`, `plugins`, `sessions`, `schedule` | Reversible coding agent (`AGENTS.md`, `SKILL.md`, MCP), cron daemon, diagnostics |

## Repository Structure

```
agentsx/
├── testing/              # VCR TrajectoryCassette, HTTP record/replay proxy, pytest11 fixtures
│                         # (agent_cassette, agent_proxy, agent_workspace), BehaviorContract, HTML/viewer
├── eval/                 # EvalRunner, multi-model matrix, baseline cost/pass-rate delta gate
├── security/             # SecurityAuditor (AST/prompt/exfil/MCP/unpinned runner), SARIF, lockfile,
│                         # ExecutionPolicy, PathGuard, CommandGuard, OS SandboxBackend
├── agent/, runtime.py    # Reference open-standards coding runner, ContextVar runtime, SubAgent, Distiller
├── provider/, tools/     # 10-provider catalog + pricing, MCP, @tool() schema, shell/web/workspace tools
├── discovery/, session/  # Cross-tool AGENTS.md/SKILL.md discovery, JSONL/SQLite FTS5, SessionSnapshot
└── cli/                  # 4-panel Typer CLI (main.py, harness_cmds.py, wizard.py)
```

## Documentation & Development

- [Tutorial (English)](docs/tutorial.en.md) / [官方教程 (中文)](docs/tutorial.md)
- [Architecture (English)](docs/architecture.en.md) / [架构解析 (中文)](docs/architecture.md)
- [Comparative Analysis (English)](docs/harness-comparative-analysis.en.md) / [多项目对比分析 (中文)](docs/harness-comparative-analysis.md)
- [Contributing Guide](CONTRIBUTING.md)

```bash
uv sync --extra dev
uv run ruff format --check agentsx/ tests/ examples/
uv run ruff check agentsx/ tests/ examples/
uv run mypy agentsx/ tests/ --strict
uv run python -m pytest -v
```

Licensed under **Apache License 2.0** ([LICENSE](LICENSE)).
