# AgentsX Zero-API-Key Quick Demo

Run an end-to-end security audit, deterministic cassette replay, behavioral assertions, and CI gate **completely offline** with **$0 API cost**:

```bash
# 1. Supply-chain security scan over SKILL.md
uv run agentsx audit examples/quick_demo --strict

# 2. Replay the recorded session offline with ReplayProvider + StubToolRegistry diff
uv run agentsx replay examples/quick_demo/.agentsx/cassettes/demo_fix.json --workspace examples/quick_demo --stub-tools --diff

# 3. Unified CI Gate (Security Audit + Offline Eval Suite)
uv run agentsx gate examples/quick_demo

# 4. Run pytest trace assertions ($0)
uv run python -m pytest examples/quick_demo/test_demo.py -v
```
