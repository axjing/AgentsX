# AgentsX

**English** | [简体中文](README.zh-CN.md)

**The Deterministic Replay, `pytest` Behavioral Testing, and Supply-Chain Security Harness for AI Agents** *(with an open-standards coding & automation runner built in).*

Keep using Claude Code, Codex CLI, Cursor, or your own Python agents interactively — use **AgentsX** to **record trajectories once**, **replay at step K deterministically in `pytest` ($0 cost)**, **assert tool-call behavior & blast radius**, and **gate `SKILL.md` / `mcp.json` / `AGENTS.md` pull requests in CI**.

## Why AgentsX Exists

| Problem | Passive Observability (Langfuse / Phoenix) | Interactive Coding CLIs (Claude Code / Codex) | **AgentsX** |
| :--- | :--- | :--- | :--- |
| **Offline `$0` Deterministic Replay in `pytest`** | Passive post-hoc UI dashboards (requires server/DB) | None | **Native `RecordingProvider` / `ReplayProvider` + `pytest11` plugin** |
| **Time-Travel Counterfactual Fork (`step >= K`)** | View trace only | Re-run from scratch | **`fork_at_step=K` swaps model/rules mid-trajectory** |
| **Behavioral & Blast-Radius Assertions** | LLM-as-a-judge scores | Manual review | **`assert_tool_called`, `assert_max_cost_usd`, `assert_only_files_modified`** |
| **`SKILL.md` / `mcp.json` Supply-Chain Gate** | None | Runs what you install | **AST + injection scanner (`agentsx audit`) + PR gate (`agentsx gate`)** |
| **Reversible Execution Runner** | None | Codex OS sandbox / manual revert | **Built-in `reversible` snapshots, `/undo`, OS sandbox & Python SDK** |

## 30-Second Quick Start

### 1. Zero-Config AI Repo CI Gate (`audit` + offline `eval`)

```bash
uv sync
# Audit local or installed AI configs (100% air-gapped; supports --installed / --lock / --verify-lock / --inspect-mcp)
uv run agentsx audit .
uv run agentsx audit --installed --strict
uv run agentsx audit . --lock && uv run agentsx audit . --verify-lock
uv run agentsx audit . --changed-only --base-ref origin/main

# Run unified CI gate (Security Audit + Lockfile + Cassette/Eval regression -> PR Markdown & HTML report)
uv run agentsx gate . --verify-lock --markdown-out agentsx-gate.md --html-out agentsx-gate.html

# Or try the zero-API-key quick demo immediately ($0)
uv run agentsx gate examples/quick_demo
uv run python -m pytest examples/quick_demo/test_demo.py -v
```

Copy [.github/workflows/agentsx-gate-template.yml](.github/workflows/agentsx-gate-template.yml) into any repo using `AGENTS.md`, `SKILL.md`, or `mcp.json`.

### 2. VCR Recording, `$0` Offline Replay & Step-`K` Counterfactual Fork

```bash
# Record any external OpenAI/Anthropic agent via local proxy, or run AgentsX directly
uv run agentsx proxy --upstream https://api.openai.com/v1 --cassette .agentsx/cassettes/ext.json --port 8787
uv run agentsx record "Fix failing tests in app.py" --cassette .agentsx/cassettes/fix_app.json

# Import existing OTLP .otlp.json traces into replayable cassettes
uv run agentsx import-trace .agentsx/traces/sess.otlp.json --cassette .agentsx/cassettes/sess.json

# Replay deterministically offline ($0) with stubbed side-effect tools, or fork with Rich tree & HTML diff
uv run agentsx replay .agentsx/cassettes/fix_app.json --stub-tools --diff --html-out fork-diff.html
uv run agentsx replay .agentsx/cassettes/fix_app.json --fork-at 3 --model deepseek-chat --diff

# Open interactive single-file Trace / Gate Explorer offline in your browser
uv run agentsx view .agentsx/cassettes/fix_app.json --open
```

### 3. `pytest` First-Class Agent Testing (`pytest11` plugin)

```python
import pytest
from agentsx import Agent
from agentsx.testing import (
    assert_max_cost_usd,
    assert_only_files_modified,
    assert_tool_called,
    assert_tool_never_called,
)


@pytest.mark.asyncio
async def test_refactor_auth_safe(agent_cassette, tmp_path):
    # Replays .agentsx/cassettes/<test>.json for $0 in CI (use --agentsx-record=once to record)
    provider = agent_cassette()
    async with Agent(provider=provider, workspace=tmp_path, mode="reversible") as agent:
        events = [ev async for ev in agent.run("Update src/auth.py token TTL")]

    assert_tool_called(events, "tool_file_edit", min_calls=1)
    assert_tool_never_called(events, "tool_bash", arg_pattern="*rm -rf*")
    assert_max_cost_usd(events, "gpt-4o-mini", max_usd=0.05)
```

### 4. Multi-Model Benchmarking & Built-in Open-Standards Runner

```bash
# Side-by-side multi-model matrix (pass rate, latency, tokens, USD cost)
uv run agentsx eval eval_suite.json --models gpt-4o-mini,deepseek-chat,qwen-plus --fail-on-error

# Built-in interactive & CLI runner (defaults to snapshot-protected --mode reversible)
uv run agentsx init
uv run agentsx chat --workspace . --auto-verify --sandbox auto --max-budget 1.0
uv run agentsx doctor
```

Python SDK structured output:

```python
from pydantic import BaseModel
from agentsx import ask


class AuditSummary(BaseModel):
    risk_level: str
    recommendation: str


res = await ask(
    "Review auth flow",
    model_name="gpt-4o-mini",
    workspace=".",
    response_model=AuditSummary,
)
```

## Architecture

```
agentsx/
├── testing/              # TrajectoryCassette (record/redact/replay/fork), proxy, pytest11, html_report, viewer
├── eval/                 # EvalRunner, multi-model matrix, Cassette offline suites, candidate gate
├── security/             # SecurityAuditor (AST taint/scripts/MCP/perms + lockfile + SARIF), ExecutionPolicy,
│                         # PathGuard, CommandGuard, OS SandboxBackend (bwrap/sandbox-exec/env)
├── runtime.py & agent/   # AgentRuntime (ContextVar isolation), run_agent_loop, Agent SDK,
│                         # SubAgentRuntime, Crystallizer, SkillDistiller & CorrectionLearner
├── extensions/           # Observer/interceptor hooks & OTLP trace exporter (otel.py)
├── provider/             # 10-provider TOML catalog + pricing, prompt caching, OpenAI/Anthropic/Generic
├── tools/                # @tool() schema coercion, lazy toolsets, AST tool_repo_outline, MCP, web, shell
├── discovery/            # Cross-compatible SKILL.md & .md command discovery (.agentsx/.agents/.claude)
├── scheduler/            # Built-in Cron parser, JSON store, async daemon, webhook/OS Notifier
├── session/              # Append-only JSONL, SQLite FTS5 experience search, SessionSnapshot rollback
└── cli/                  # Typer CLI (main.py + harness_cmds.py): audit, gate, record, replay, proxy, view, ...
```

## Contributing & License

Documentation:
- [Tutorial (English)](docs/tutorial.en.md) / [官方教程 (中文)](docs/tutorial.md)
- [Architecture (English)](docs/architecture.en.md) / [架构解析 (中文)](docs/architecture.md)
- [Comparative Analysis (English)](docs/harness-comparative-analysis.en.md) / [多项目对比分析 (中文)](docs/harness-comparative-analysis.md)

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md) for 10-minute contribution tracks (adding provider pricing in TOML, contributing `SecurityAuditor` rules, or adding trace assertions).

```bash
uv sync --extra dev
uv run ruff format --check agentsx/ tests/ examples/
uv run ruff check agentsx/ tests/ examples/
uv run mypy agentsx/ tests/ --strict
uv run python -m pytest -v
uv run python -m pytest examples/quick_demo/test_demo.py -v
```

Licensed under **Apache License 2.0** ([LICENSE](LICENSE)).
