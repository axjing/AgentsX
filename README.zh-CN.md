# AgentsX

[English](README.md) | **简体中文**

**面向 AI 智能体的确定性录制回放、行为边界 `pytest` 测试与供应链安全审计 Harness** *（内置遵循开放标准的编码与自动化执行器）*。

无论你主力使用 Claude Code、Codex CLI、Cursor 还是自研 Python Agent，都可以用 **AgentsX** 实现：**一次录制交互轨迹**、**在 `pytest` 中以 `$0` 成本按第 `K` 步确定性分叉回放**、**校验工具调用时序与文件爆炸半径**，并在 CI 中为 `SKILL.md` / `mcp.json` / `AGENTS.md` / 伴随脚本把关安全门禁。

## 为什么选择 AgentsX

| 工程痛点 | 被动可观测平台（Langfuse / Phoenix） | 交互式编码 CLI（Claude Code / Codex） | **AgentsX** |
| :--- | :--- | :--- | :--- |
| **`pytest` 离线 `$0` 确定性回放** | 依赖服务端与数据库的被动事后看板 | 无 | **原生 `RecordingProvider` / `ReplayProvider` + `CassetteProxyServer` + `pytest11` 插件** |
| **时间旅行反事实分叉（`step >= K`）** | 仅可查看历史 Trace | 只能从头重新执行 | **`fork_at_step=K` 在中途切换模型/规则并输出分叉 Diff** |
| **行为规范与爆炸半径断言** | 依赖不稳定的 LLM-as-a-judge 打分 | 人工肉眼审查 | **`assert_tool_sequence`、`assert_no_secret_leak`、`assert_only_files_modified`、`assert_max_cost_usd`** |
| **`SKILL.md` / `mcp.json` 供应链安全门禁** | 无 | 装什么就直接跑什么 | **AST 污点/注入/脚本/权限审计（`agentsx audit`）+ 防 Rug-Pull 锁（`audit-lock.json`）+ `agentsx gate`** |
| **离线调试视图与可逆执行器** | 需独立部署后端 | OS 沙箱 / 手动 `git checkout` | **零 CDN 单文件交互 HTML（`agentsx view`）+ `reversible` 自动快照 + `/undo` + 10 家 Provider SDK** |

## 30 秒快速上手

### 1. 零配置 AI 仓库 CI 门禁（`audit` + 离线 `eval`）

```bash
uv sync
# 审计本地仓库或本机已安装客户端配置（100% 离线；支持 --installed / --lock / --verify-lock / --inspect-mcp）
uv run agentsx audit .
uv run agentsx audit --installed --strict
uv run agentsx audit . --lock && uv run agentsx audit . --verify-lock
uv run agentsx audit . --changed-only --base-ref origin/main

# 运行统一 CI 门禁（安全审计 + 锁文件校验 + Cassette/Eval 回归 + 基线对比 -> PR Markdown 与单文件 HTML）
uv run agentsx gate . --verify-lock --markdown-out agentsx-gate.md --html-out agentsx-gate.html

# 立即体验零 API Key 示例（$0 成本）
uv run agentsx gate examples/quick_demo
uv run python -m pytest examples/quick_demo/test_demo.py -v
```

可直接复制 [.github/workflows/agentsx-gate-template.yml](.github/workflows/agentsx-gate-template.yml) 到任意包含 `AGENTS.md`、`SKILL.md` 或 `mcp.json` 的仓库中使用。

### 2. VCR 录制、`$0` 离线回放与第 `K` 步分叉查看

```bash
# 通过本地 HTTP 代理零改造录制外部 OpenAI/Anthropic/Responses Agent，或直接用 AgentsX 录制
uv run agentsx proxy --upstream https://api.openai.com/v1 --cassette .agentsx/cassettes/ext.json --port 8787
uv run agentsx record "Fix failing tests in app.py" --cassette .agentsx/cassettes/fix_app.json

# 将既有 OTLP (.otlp.json) Trace 导入转换为可回放 Cassette
uv run agentsx import-trace .agentsx/traces/sess.otlp.json --cassette .agentsx/cassettes/sess.json

# 使用 Stub 工具全离线回放 ($0)，或从第 3 步分叉并输出 Rich 分叉树与交互式 HTML Diff
uv run agentsx replay .agentsx/cassettes/fix_app.json --stub-tools --diff --html-out fork-diff.html
uv run agentsx replay .agentsx/cassettes/fix_app.json --fork-at 3 --model deepseek-chat --diff

# 在浏览器中离线查看单文件 Trace / Gate Explorer
uv run agentsx view .agentsx/cassettes/fix_app.json --open
```

### 3. `pytest` 一等公民插件测试（`pytest11`）

```python
import pytest
from agentsx import Agent
from agentsx.testing import (
    assert_max_cost_usd,
    assert_no_secret_leak,
    assert_only_files_modified,
    assert_tool_called,
    assert_tool_never_called,
)


@pytest.mark.asyncio
async def test_refactor_auth_safe(agent_cassette, tmp_path):
    # CI 中默认 $0 重放 .agentsx/cassettes/<test>.json（录制可使用 --agentsx-record=once）
    provider = agent_cassette()
    async with Agent(provider=provider, workspace=tmp_path, mode="reversible") as agent:
        events = [ev async for ev in agent.run("Update src/auth.py token TTL")]

    assert_tool_called(events, "tool_file_edit", min_calls=1)
    assert_tool_never_called(events, "tool_bash", arg_pattern="*rm -rf*")
    assert_no_secret_leak(events)
    assert_max_cost_usd(events, "gpt-4o-mini", max_usd=0.05)
```

### 4. 多模型矩阵评测与内置开放标准执行器

```bash
# 横向对比多模型矩阵（通过率、平均耗时、Token 与美元成本）
uv run agentsx eval eval_suite.json --models gpt-4o-mini,deepseek-chat,qwen-plus --fail-on-error

# 内置交互与脚本 Runner（默认启用快照保护的 --mode reversible）
uv run agentsx init
uv run agentsx chat --workspace . --auto-verify --sandbox auto --max-budget 1.0
uv run agentsx doctor
```

Python SDK 结构化输出示例：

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

## 架构概览

```
agentsx/
├── testing/              # TrajectoryCassette (录制/脱敏/回放/分叉)、proxy、pytest11、html_report、viewer
├── eval/                 # EvalRunner、多模型对比矩阵、Cassette 离线测试集、候选门禁
├── security/             # SecurityAuditor (AST污点/脚本/MCP/权限 + 锁文件 + SARIF)、ExecutionPolicy、
│                         # PathGuard、CommandGuard、OS SandboxBackend (bwrap/sandbox-exec/env)
├── runtime.py & agent/   # AgentRuntime (ContextVar 隔离)、run_agent_loop、Agent SDK、
│                         # SubAgentRuntime、Crystallizer、SkillDistiller & CorrectionLearner
├── extensions/           # 观察者/拦截器扩展与 OTLP Trace 导出 (otel.py)
├── provider/             # 10 家 Provider TOML 目录与计费、Prompt Caching、OpenAI/Anthropic/Generic
├── tools/                # @tool() Schema 推导、懒加载 toolsets、MCP、Web 与 Shell 工具
├── discovery/            # 兼容 .agentsx/.agents/.claude 的 SKILL.md 与命令发现
├── scheduler/            # 内置 Cron 解析器、JSON 存储、异步守护进程、Webhook/系统通知
├── session/              # 追加式 JSONL、SQLite FTS5 经验检索、SessionSnapshot 无损回滚
└── cli/                  # Typer CLI (main.py + harness_cmds.py)：audit、gate、record、replay、proxy、view 等
```

## 文档、贡献与开源协议

完整文档：
- [官方教程 (中文)](docs/tutorial.md) / [Tutorial (English)](docs/tutorial.en.md)
- [架构解析 (中文)](docs/architecture.md) / [Architecture (English)](docs/architecture.en.md)
- [多项目对比分析 (中文)](docs/harness-comparative-analysis.md) / [Comparative Analysis (English)](docs/harness-comparative-analysis.en.md)

欢迎参与贡献，详见 [CONTRIBUTING.md](CONTRIBUTING.md)（包含 10 分钟快速贡献路径：在 TOML 中补充模型定价、新增 `SecurityAuditor` 安全规则或扩展轨迹断言）。

```bash
uv sync --extra dev
uv run ruff format --check agentsx/ tests/ examples/
uv run ruff check agentsx/ tests/ examples/
uv run mypy agentsx/ tests/ --strict
uv run python -m pytest -v
uv run python -m pytest examples/quick_demo/test_demo.py -v
```

本项目基于 **Apache License 2.0** 协议开源（[LICENSE](LICENSE)）。
