"""Builds the customer service agent (Microsoft Agent Framework).

Model calls go to the model gateway; tool calls go to the tool gateway (or straight
to the MCP servers with TOOL_ROUTE=direct). The agent never holds a long-lived or
broad token: every MCP request carries a short-lived token minted for that server.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from agent_framework import Agent, MCPStreamableHTTPTool
from agent_framework.openai import OpenAIChatClient, OpenAIChatCompletionClient

from csa.agent.scope import AssistantScope
from csa.agent.tokens import TokenBroker


@dataclass(frozen=True)
class AgentSettings:
    model: str
    model_base_url: str
    model_api_key: str
    mcp_urls: dict[str, str] = field(default_factory=dict)
    # chat_completions works with almost every gateway and local model server;
    # responses uses the OpenAI Responses API (Foundry and OpenAI support it).
    model_api: str = "chat_completions"

    @classmethod
    def from_env(cls) -> "AgentSettings":
        route = os.environ.get("TOOL_ROUTE", "gateway")
        if route == "gateway":
            base = os.environ.get("TOOL_GATEWAY_URL", "http://localhost:3000")
            urls = {s: f"{base}/{s}/mcp" for s in ("telco", "tickets", "handoff")}
        else:
            urls = {
                "telco": os.environ.get("TELCO_MCP_URL", "http://localhost:8001/mcp"),
                "tickets": os.environ.get("TICKETS_MCP_URL", "http://localhost:8002/mcp"),
                "handoff": os.environ.get("HANDOFF_MCP_URL", "http://localhost:8003/mcp"),
            }
        return cls(
            model=os.environ["MODEL_NAME"],
            model_base_url=os.environ.get("MODEL_GATEWAY_URL", "http://localhost:4000/v1"),
            # The real provider key lives in the model gateway, not in the agent.
            model_api_key=os.environ.get("MODEL_GATEWAY_KEY", "not-used-by-local-gateway"),
            mcp_urls=urls,
            model_api=os.environ.get("MODEL_API", "chat_completions"),
        )


def build_agent(scope: AssistantScope, settings: AgentSettings, broker: TokenBroker) -> Agent:
    client_class = OpenAIChatClient if settings.model_api == "responses" else OpenAIChatCompletionClient
    chat = client_class(model=settings.model, api_key=settings.model_api_key, base_url=settings.model_base_url)

    def approval(tool) -> str:
        return "always_require" if tool.name in scope.confirm_before else "never_require"

    tools = []
    for server in scope.servers:
        allowed = scope.tools_for(server)
        if not allowed:
            continue
        tools.append(
            MCPStreamableHTTPTool(
                name=server,
                url=settings.mcp_urls[server],
                # Called per request: returns a fresh short-lived token for this server only.
                header_provider=lambda _ctx, s=server: broker.headers(s),
                allowed_tools=allowed,
                approval_mode=approval,
                request_timeout=30,
                load_prompts=False,
            )
        )
    return Agent(chat, instructions=scope.instructions(), name="nimbus-support", tools=tools)
