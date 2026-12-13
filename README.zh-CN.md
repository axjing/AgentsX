# AgentsX

[English](README.md) | **简体中文**

**面向 AI 智能体的确定性录制回放、行为边界 `pytest` 测试与供应链安全审计 Harness** *（内置遵循开放标准的编码与自动化执行器）*。

> 一句话理解 **AgentsX**：它相当于面向 AI 智能体的 **`VCR.py` + `pytest` 行为边界断言 + Snyk 供应链审计**，并自带一个支持快照撤回的开放标准参考执行器。

## 它到底在干什么？（15 秒建立心智模型）

```
  任意 AI Agent（OpenAI SDK / Anthropic / LangGraph / Claude Code / Codex / 内置 Runner）
         │
         ├──▶ 1. 录制与离线回放（agentsx proxy / record / replay / import-trace）
         │         • 将真实 LLM 的 JSON/SSE 往返一次录制为自动脱敏的 Cassette JSON
         │         • 在 CI 中 $0 离线重放，或从第 K 步反事实分叉（--fork-at K --model ...）
         │
         ├──▶ 2. 行为边界 pytest 测试（agent_proxy / agent_workspace / BehaviorContract）
         │         • 校验必选/禁用工具、步数与美元预算上限、零密钥泄漏、禁连外部 URL
         │         • 通过 SHA-256 精确对比运行前后文件爆炸半径（assert_only_files_modified）
         │
         ├──▶ 3. 供应链安全审计（agentsx audit / agentsx gate / SARIF）
         │         • 静态扫描 SKILL.md、AGENTS.md、CLAUDE.md、伴随脚本与 mcp.json（含未锁版本 npx/uvx）
         │         • 锁定文件哈希防 Rug-Pull（audit-lock.json），一键输出 PR Markdown / HTML / SARIF
         │
         └──▶ 4. 内置开放标准执行器（agentsx chat / run / ask()）
                   • 默认开启快照保护（reversible + /undo）、兼容 AGENTS.md / SKILL.md / MCP / OS 沙箱
```

## 30 秒直接跑通两个 `$0` 离线示例

无需任何 API Key：

```bash
uv sync
# 示例 1：外部 OpenAI HTTP Agent 录制/离线重放 + 工作区爆炸半径 + BehaviorContract 校验
uv run python -m pytest examples/proxy_boundary_demo/test_external_agent.py -v

# 示例 2：内置 Agent 离线回放 + SKILL.md 供应链严格审计 + CI 门禁报告
uv run python -m pytest examples/quick_demo/test_demo.py -v
uv run agentsx gate examples/quick_demo --strict --markdown-out agentsx-gate.md --html-out agentsx-gate.html
```

或者一条命令接入你自己的仓库：

```bash
uv run agentsx init --harness
```

会自动生成 `.agentsx/behavior_contract.json`、`.agentsx/audit-lock.json`、`tests/test_agent_harness.py` 与 `.github/workflows/agentsx-gate.yml`。

## 核心工作流

### 1. 在 `pytest` 中测试**任意外部 Agent**（`agent_proxy` + `agent_workspace` + `BehaviorContract`）

不需要把你现有的 OpenAI SDK、Anthropic SDK、LangGraph 或 Claude Code / Codex 改写成 AgentsX。只需把 `OPENAI_BASE_URL` / `ANTHROPIC_BASE_URL` 指向 `agent_proxy`：

```python
import pytest
from agentsx.testing import BehaviorContract, assert_boundary_contract


@pytest.mark.asyncio
async def test_external_agent_boundaries(agent_proxy, agent_workspace):
    agent_workspace.seed_files({"config.json": '{"timeout_seconds": 10}\n'})

    # --agentsx-record=once 时连真实上游录制一次；CI 默认 mode="replay" 全离线 $0 重放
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

也可以直接用 CLI 启动本地录制或离线重放代理：

```bash
# 代理转发并录制 OpenAI / Anthropic / Responses 流量
uv run agentsx proxy --upstream https://api.openai.com/v1 --cassette .agentsx/cassettes/ext.json --port 8787

# 完全离线重放同一个 Cassette（同时支持 JSON 与 SSE 流式响应）
uv run agentsx proxy --replay --cassette .agentsx/cassettes/ext.json --port 8787
```

### 2. 第 `K` 步反事实分叉、OTLP 导入与离线可视化视图

```bash
# 将既有 OpenTelemetry (.otlp.json) Trace 导入转换为可回放 Cassette
uv run agentsx import-trace .agentsx/traces/sess.otlp.json --cassette .agentsx/cassettes/sess.json

# 使用 Stub 工具全离线回放 ($0)，或从第 3 步分叉切换其他模型并生成 HTML Diff
uv run agentsx replay .agentsx/cassettes/fix_app.json --stub-tools --diff --html-out fork-diff.html
uv run agentsx replay .agentsx/cassettes/fix_app.json --fork-at 3 --model deepseek-chat --diff

# 在浏览器中离线查看零 CDN 单文件 Trace / Gate Explorer
uv run agentsx view .agentsx/cassettes/fix_app.json --open
```

### 3. 供应链安全审计与 PR CI 门禁（`audit` + `gate` + SARIF）

```bash
# 审计本地仓库或本机已安装的 Claude/Cursor/Codex/AgentsX 配置（100% 离线）
uv run agentsx audit . --strict --sarif-out agentsx-audit.sarif
uv run agentsx audit --installed --strict
uv run agentsx audit . --lock && uv run agentsx audit . --verify-lock

# 统一 CI 门禁：安全审计 + 锁文件防篡改 + Eval 回归 -> Markdown、HTML 与 GitHub SARIF
uv run agentsx gate . --verify-lock --strict --markdown-out agentsx-gate.md --html-out agentsx-gate.html --sarif-out agentsx-audit.sarif
```

覆盖风险包括：不可见 Unicode Bidi/零宽字符注入（`AX-UNI-001`）、HTML 隐藏注释与越权指令（`AX-INJ-001`/`002`）、Markdown 动态图床/Webhook 外泄（`AX-EXF-003`）、Python AST 环境变量污点流向网络调用（`AX-PY-004`）、MCP 明文密钥/工具投毒（`AX-MCP-003`/`004`）以及未锁版本号的 `npx`/`uvx` MCP 依赖（`AX-MCP-005`）。

### 4. 内置开放标准执行器与多模型矩阵评测

```bash
# 横向对比多模型矩阵（通过率、平均耗时、Token 与美元成本）
uv run agentsx eval eval_suite.json --models gpt-4o-mini,deepseek-chat,qwen-plus --fail-on-error

# 内置快照保护的交互式与脚本执行器（默认 --mode reversible，支持 /undo）
uv run agentsx init
uv run agentsx chat --workspace . --auto-verify --sandbox auto --max-budget 1.0
uv run agentsx doctor
```

## CLI 命令总览（`agentsx --help` 分组视图）

| 分组 | 命令 | 解决什么问题 |
| :--- | :--- | :--- |
| **Record & Replay (VCR Harness)** | `record`, `replay`, `proxy`, `import-trace`, `view` | HTTP 代理录制/离线重放、第 `K` 步分叉、OTLP 导入、单文件 HTML 查看器 |
| **Behavioral Testing & CI Gate** | `eval`, `gate`, `init --harness` | 多模型矩阵评测、PR 统一门禁报告、一条命令接入测试与工作流模板 |
| **Supply-Chain Security Audit** | `audit` | AST/提示注入/图床外泄/MCP 未锁包审计、防篡改锁、SARIF 导出 |
| **Built-in Open-Standards Runner** | `chat`, `run`, `doctor`, `skills`, `mcp`, `plugins`, `sessions`, `schedule` | 可撤回编码执行器（`AGENTS.md`/`SKILL.md`/MCP）、定时任务、环境体检 |

## 目录结构

```
agentsx/
├── testing/              # VCR TrajectoryCassette、HTTP 录制/重放代理、pytest11 夹具
│                         # (agent_cassette, agent_proxy, agent_workspace)、BehaviorContract、HTML 视图
├── eval/                 # EvalRunner、多模型矩阵、基于基线的通过率/成本回归门禁
├── security/             # SecurityAuditor (AST/注入/外泄/MCP/未锁包)、SARIF、锁文件、策略/路径/命令/沙箱守卫
├── agent/, runtime.py    # 内置开放标准执行器、ContextVar 隔离运行时、子智能体、Skill 蒸馏与修正学习
├── provider/, tools/     # 10 家 Provider 目录与计费、MCP 客户端、@tool() Schema 推导、Shell/Web/代码结构工具
├── discovery/, session/  # 兼容 .agentsx/.agents/.claude 的发现加载、JSONL/SQLite FTS5、SessionSnapshot 回滚
└── cli/                  # 四分组 Typer CLI（main.py、harness_cmds.py、wizard.py）
```

## 文档与验证

- [官方教程 (中文)](docs/tutorial.md) / [Tutorial (English)](docs/tutorial.en.md)
- [架构解析 (中文)](docs/architecture.md) / [Architecture (English)](docs/architecture.en.md)
- [多项目对比分析 (中文)](docs/harness-comparative-analysis.md) / [Comparative Analysis (English)](docs/harness-comparative-analysis.en.md)
- [贡献指南](CONTRIBUTING.md)

```bash
uv sync --extra dev
uv run ruff format --check agentsx/ tests/ examples/
uv run ruff check agentsx/ tests/ examples/
uv run mypy agentsx/ tests/ --strict
uv run python -m pytest -v
```

本项目基于 **Apache License 2.0** 协议开源（[LICENSE](LICENSE)）。
