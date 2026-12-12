# AgentsX Zero-API-Key Quick Demo

**English** | **简体中文**：零 API Key 离线快速演示（`$0` 成本完整体验安全审计、Cassette 回放、交互式 HTML 查看器与 CI 门禁）。

Run an end-to-end security audit, deterministic cassette replay, behavioral assertions, interactive HTML viewer, and CI gate **completely offline** with **$0 API cost** / **完全离线运行以下全链路流程，无需任何 API Key**：

```bash
# 1. Supply-chain security scan over SKILL.md / 供应链安全扫描
uv run agentsx audit examples/quick_demo --strict

# 2. Replay the recorded session offline with StubToolRegistry & Rich Fork Tree / 全离线回放并输出分叉树
uv run agentsx replay examples/quick_demo/.agentsx/cassettes/demo_fix.json --workspace examples/quick_demo --stub-tools --diff

# 3. Unified CI Gate + Interactive HTML Report / 运行统一门禁并生成交互式单文件 HTML 报告
uv run agentsx gate examples/quick_demo --html-out .agentsx/demo-gate.html

# 4. Inspect recorded cassette offline in Trace Explorer / 使用内置 Trace Explorer 离线查看轨迹
uv run agentsx view examples/quick_demo/.agentsx/cassettes/demo_fix.json --out .agentsx/demo-trace.html

# 5. Run pytest trace assertions ($0) / 运行 pytest 轨迹断言
uv run python -m pytest examples/quick_demo/test_demo.py -v
```
