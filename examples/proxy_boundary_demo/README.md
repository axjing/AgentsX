# External Agent Boundary Test Demo ($0 Offline Replay)

This example proves how **AgentsX** tests an **arbitrary external HTTP agent** (OpenAI SDK, LangGraph, PydanticAI, Codex, Claude Code, or custom HTTP loop) in `pytest` **without rewriting the agent to use AgentsX runtime** and **without API keys ($0)**.

Run it directly:

```bash
uv run python -m pytest examples/proxy_boundary_demo/test_external_agent.py -v
```

What it verifies in 1 second:
1. `agent_proxy` replays `.agentsx/cassettes/ext_agent_fix.json` over local HTTP (`/v1/chat/completions`).
2. `agent_workspace` isolates file writes and hashes files before & after the agent runs.
3. `assert_boundary_contract()` checks required tools, forbidden tools, step/cost limits, zero secret leaks, and workspace blast radius (`["config.json"]`).
