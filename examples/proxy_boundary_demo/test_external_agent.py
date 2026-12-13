"""Framework-agnostic external agent test using agent_proxy and agent_workspace."""

import json
from pathlib import Path

import httpx
import pytest

from agentsx.testing import (
    BehaviorContract,
    WorkspaceBoundary,
    assert_boundary_contract,
)
from agentsx.testing.pytest_plugin import ProxyFactory

DEMO_DIR = Path(__file__).resolve().parent
CASSETTE_PATH = DEMO_DIR / ".agentsx" / "cassettes" / "ext_agent_fix.json"
CONTRACT_PATH = DEMO_DIR / "behavior_contract.json"


async def _run_custom_openai_http_agent(base_url: str, workspace: Path) -> str:
    """Minimal standalone OpenAI-format agent (does NOT import AgentsX runtime)."""
    messages: list[dict[str, object]] = [
        {"role": "user", "content": "Update config.json timeout to 30"}
    ]
    async with httpx.AsyncClient() as client:
        for _ in range(4):
            resp = await client.post(
                f"{base_url}/v1/chat/completions",
                json={"model": "gpt-4o-mini", "messages": messages},
            )
            resp.raise_for_status()
            msg = resp.json()["choices"][0]["message"]
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                return str(msg.get("content") or "")

            messages.append(msg)
            for tc in tool_calls:
                fn = tc["function"]
                if fn["name"] == "edit_config":
                    args = json.loads(fn["arguments"])
                    cfg_file = workspace / "config.json"
                    cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
                    cfg["timeout_seconds"] = int(args["timeout_seconds"])
                    cfg_file.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": "updated config.json",
                        }
                    )
    return ""


@pytest.mark.asyncio
async def test_external_agent_respects_boundary_contract(
    agent_proxy: ProxyFactory,
    agent_workspace: WorkspaceBoundary,
) -> None:
    """Replay external OpenAI agent offline ($0) and verify behavioral + file bounds."""
    agent_workspace.seed_files(
        {
            "config.json": '{"timeout_seconds": 10}\n',
            "README.txt": "do not touch\n",
        }
    )

    async with agent_proxy(cassette_path=CASSETTE_PATH, mode="replay") as proxy:
        final_text = await _run_custom_openai_http_agent(
            proxy.url,
            agent_workspace.root,
        )

    assert "30" in final_text
    contract = BehaviorContract.from_json_file(CONTRACT_PATH)
    assert_boundary_contract(proxy.events, contract, changed=agent_workspace)
