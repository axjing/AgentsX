# AgentsX

A lightweight, strict-typed Python Agent Harness unifying an interactive terminal Copilot and an embeddable Python SDK — built around **reversible autonomy**, **local compound learning**, and **multi-model empirical evaluation**.

## Why AgentsX

- **Dual-Surface Parity (Python SDK + CLI)** -- Embed `agentsx.ask(..., response_model=MySchema)` or `AgentRuntime` directly in Python pipelines while sharing identical tools, policies, skills, MCP servers, and session storage with the CLI.
- **Reversible Autonomy by Default** -- Interactive `agentsx chat` defaults to `--mode reversible`: edits inside the bound workspace capture automatic pre-mutation `SessionSnapshot`s and run without popups, read-only/verification shell commands auto-allow, risky operations show unified diff previews with `[y/a/n]`, and `/undo` rolls back file mutations cleanly without discarding chat history.
- **Multi-Model Cost Governance & Evaluation** -- Supports 10 cataloged providers (`openai`, `anthropic`, `gemini`, `deepseek`, `qwen`, `groq`, `openrouter`, `ollama`, `vllm`, `sglang`), per-1M pricing estimation (`/cost`), `--max-budget` USD circuit breakers, Anthropic `cache_control` prompt caching, `planner_model` / `executor_model` routing, and side-by-side benchmarking via `agentsx eval --models ...`.
- **Local-Only Compound Learning** -- Captures reverted `/undo` & `/revert` diffs locally (`.agentsx/corrections.jsonl`, `.agentsx/memory.md` with provenance & `/memory prune`), recalls solved past sessions via SQLite FTS5, and distills trajectories into `SKILL.md` / `.md` commands via `/distill` (pure deterministic by default, opt-in `--llm`, optional `--verify <suite.json>`, and always requiring explicit `[y/N]` user confirmation before writing locally).
- **Open Standards Ecosystem** -- Compatible with `SKILL.md` Level-1/2/3 bundles across `.agentsx/`, `.agents/`, and `.claude/` (`agentsx skills install|remove`), `stdio` + HTTP/SSE MCP servers (`agentsx mcp add|remove`), plugin extensions (`ExtensionAPI`), cross-platform OS subprocess sandboxing (`--sandbox auto|strict`), and built-in Cron scheduling with webhook/OS notifications (`Feishu`, `DingTalk`, `WeCom`, `Slack`, `Discord`, generic JSON, `file://`, OS desktop alerts).

## Quick Start

### Installation

```bash
uv sync
cp .env.example .env
# Or run the interactive setup wizard:
uv run agentsx init
```

Optional SDK extras:

```bash
uv sync --extra openai
uv sync --extra anthropic
```

### CLI Usage

```bash
# Inspect environment, shell, sandbox, skills, and MCP readiness
uv run agentsx doctor

# Interactive chat (defaults to --mode reversible)
uv run agentsx chat --workspace .
uv run agentsx chat --continue --auto-verify --sandbox auto --max-budget 1.0

# Non-interactive single run & Unix piping
uv run agentsx run "Summarize README.md" --quiet
git diff | uv run agentsx run "Review these changes for bugs" --workspace .

# Side-by-side multi-model regression benchmark
uv run agentsx eval suite.json --models gpt-4o-mini,deepseek-chat,qwen-plus --fail-on-error

# Manage AgentSkills, MCP servers, and scheduled jobs
uv run agentsx skills install https://github.com/org/skill-repo --scope project
uv run agentsx mcp add sqlite uvx --arg mcp-server-sqlite
uv run agentsx schedule add -n nightly -p "Run pytest" -c "0 2 * * *" --notify-os
uv run agentsx schedule daemon
```

### Python SDK

```python
import asyncio
from pydantic import BaseModel
from agentsx import Agent, ask


class ReviewResult(BaseModel):
    summary: str
    risk_level: str


async def main() -> None:
    # One-shot structured output with schema injection and validation retries
    review = await ask(
        "Review agentsx/runtime.py architecture in 2 sentences.",
        model_name="gpt-4o-mini",
        workspace=".",
        response_model=ReviewResult,
    )
    print(review.summary, review.risk_level)

    # Stateful multi-turn session with reversible edits
    async with Agent(model_name="gpt-4o", workspace=".", mode="reversible") as agent:
        print(await agent.ask("Create a hello.py utility and test it."))


asyncio.run(main())
```

## Architecture

```
agentsx/
├── __init__.py           # High-level exports (Agent, ask, AgentRuntime, ToolRegistry, ...)
├── runtime.py            # AgentRuntime & RuntimeConfig (ContextVar session isolation)
├── config.py             # Pydantic Settings (AGENTSX_* environment variables)
├── protocol/             # Messages, ToolCall/ToolResult, AgentEvent, errors
├── context/              # CJK-aware compaction, summarizer, TaskPlan, Trajectory
├── provider/             # Catalog (catalog.toml + pricing), Transport, OpenAI/Anthropic/Generic
├── agent/                # run_agent_loop, AgentHarness, Agent SDK, SubAgentRuntime,
│                         # AutonomousCrystallizer, SkillDistiller/CorrectionLearner, Verifier
├── tools/                # @tool(), ToolRegistry (schema coercion & lazy toolsets)
│   └── builtin/          # read (incl. tool_repo_outline), write, exec (pwsh/bash + ProcessManager),
│                         # web, mcp (stdio + HTTP/SSE), orchestration (skills/plan/memory/schedule/subagent)
├── security/             # ExecutionPolicy (safe/reversible/interactive/auto), SavedRulesStore,
│                         # PathGuard, CommandGuard, OS SandboxBackend, ResourceLimits
├── extensions/           # ExtensionAPI lifecycle hooks, interceptors, tool/command registration
├── discovery/            # Multi-path SKILL.md & .md command discovery (.agentsx/.agents/.claude)
├── scheduler/            # Cross-platform Cron parser, JSON store, async daemon, Notifier
├── session/              # Append-only JSONL store, SQLite + FTS5 search, SessionSnapshot rollback
├── eval/                 # EvalRunner, multi-model matrix & candidate regression gate
├── workspace/            # WorkspaceManager, GitWatcher, WorktreeSession, FileTreeIndex
└── cli/                  # Typer CLI, interactive REPL (/undo, /cost, /distill, @file completion), wizard
```

## Security Model

1. **ExecutionPolicy (`reversible` / `safe` / `interactive` / `auto`)**: Three-tier tool gating (`ALLOW` / `PROMPT` / `FORBIDDEN`), persistent `[a] always` saved rules, and automatic `SessionSnapshot` rollback via `/undo`.
2. **PathGuard & CommandGuard**: Workspace confinement (`resolve_workspace_path`), symlink/junction traversal checks, and shell injection detection.
3. **OS Sandbox Adapter (`AGENTSX_SANDBOX_MODE` / `--sandbox`)**: Wraps shell execution with `bwrap` (Linux), `sandbox-exec` SBPL profiles (macOS), or confined workspace environments (`env-confined` on Windows), failing closed under `strict` when kernel isolation is unavailable.
4. **Local Privacy & Confirmation Gate**: Trajectory distillation and diff learning write strictly to local `.agentsx/` / `~/.agentsx/` paths and require explicit `[y/N]` confirmation before saving candidate skills or commands.

## Selected Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `AGENTSX_MODEL_NAME` | `gpt-4o` | Default LLM model ID |
| `AGENTSX_API_KEY` | `""` | Default OpenAI-compatible API key |
| `AGENTSX_OPENAI_API_KEY` / `AGENTSX_ANTHROPIC_API_KEY` | `""` | Provider-specific API keys (plus Gemini, DeepSeek, Groq, Qwen, OpenRouter) |
| `AGENTSX_SHELL` | `""` | Shell override (`pwsh`, `powershell`, `cmd`, `bash`) |
| `AGENTSX_SANDBOX_MODE` | `"off"` | OS subprocess sandbox mode (`off`, `auto`, `strict`) |
| `AGENTSX_POLICY_DEFAULT` | `"prompt"` | Fallback security decision (`allow`, `prompt`, `forbidden`) |
| `AGENTSX_MAX_STEPS` | `25` | Max ReAct iterations per turn |
| `AGENTSX_COMPACT_MAX_TOKENS` | `80000` | Token budget before automatic context compaction |

## Development & Validation

```bash
uv sync --extra dev
uv run ruff format --check agentsx/ tests/
uv run ruff check agentsx/ tests/
uv run mypy agentsx/ tests/ --strict
uv run python -m pytest -v
```

## License

Apache 2.0
