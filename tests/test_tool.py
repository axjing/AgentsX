import asyncio

from agentsx.agent.loop import run_agent_loop
from agentsx.core.types import (
    AgentMessage,
    MessageRole,
    ModelRequestEvent,
    ModelResponseEvent,
    ToolExecutionEvent,
    PromptEvent,
    ErrorEvent,
)
from agentsx.provider import create_provider
from agentsx.security import ExecutionPolicy
from agentsx.tools import ToolRegistry
from agentsx.tools.builtin import ALL_TOOLS


async def main():
    provider = create_provider(
        model_name="gpt-4o",
        api_key="",
        api_base="",
    )
    tools = ToolRegistry()
    tools.register_all(*ALL_TOOLS)

    messages = [
        AgentMessage(role=MessageRole.SYSTEM, content="You are a helpful assistant."),
        AgentMessage(
            role=MessageRole.USER,
            content="Read the file README.md and summarize it",
        ),
    ]

    async for event in run_agent_loop(
        provider,
        messages,
        tools=tools,
        policy=ExecutionPolicy.default(),
    ):
        if isinstance(event, ModelResponseEvent):
            print(event.content, end="")
        elif isinstance(event, ErrorEvent):
            print(f"[ERROR] {event.error}")
        else:
            print(event)


asyncio.run(main())
