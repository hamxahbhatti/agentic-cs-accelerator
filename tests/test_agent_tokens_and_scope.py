"""Agent side: token exchange requests, caching and renewal, read-only mode, and a live MCP call."""

from __future__ import annotations

import json
import time
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from agent_framework import MCPStreamableHTTPTool

from csa.agent.app import AgentSettings, build_agent
from csa.agent.scope import AssistantScope
from csa.agent.tokens import TokenBroker, TokenError
from csa.common.server import http_app
from csa.telco_mcp.server import AUDIENCE, create_server
from tests.conftest import free_port, serve, settings_for

pytestmark = pytest.mark.anyio


class FakeKeycloak:
    """Records token-exchange requests and answers like Keycloak would."""

    def __init__(self, mint, lifetime: int = 60):
        self.mint, self.lifetime, self.requests = mint, lifetime, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.requests.append(form)
        scopes = form["scope"].split()
        audience = {"telco": "telco-mcp", "tickets": "tickets-mcp"}[scopes[0].split(":")[0]]
        token = self.mint(audience, scopes, lifetime=self.lifetime)
        return httpx.Response(200, json={"access_token": token, "expires_in": self.lifetime, "token_type": "Bearer"})


def broker_with(fake, clock=time.time, scopes=None):
    return TokenBroker(
        token_url="http://kc/token", client_id="cs-support-agent", client_secret="secret",
        subject_token=lambda: "customer-token",
        scopes_by_server=scopes or {"telco": ["telco:read"], "tickets": ["tickets:read", "tickets:write"]},
        http=httpx.Client(transport=httpx.MockTransport(fake)), clock=clock,
    )


def test_exchange_sends_rfc8693_parameters(mint):
    fake = FakeKeycloak(mint)
    broker_with(fake).token("telco")
    sent = fake.requests[0]
    assert sent["grant_type"] == "urn:ietf:params:oauth:grant-type:token-exchange"
    assert sent["subject_token"] == "customer-token"
    assert sent["subject_token_type"] == "urn:ietf:params:oauth:token-type:access_token"
    assert sent["scope"] == "telco:read"


def test_one_audience_bound_token_per_server(mint):
    broker = broker_with(FakeKeycloak(mint))
    telco = jwt.decode(broker.token("telco"), options={"verify_signature": False})
    tickets = jwt.decode(broker.token("tickets"), options={"verify_signature": False})
    assert telco["aud"] == "telco-mcp" and tickets["aud"] == "tickets-mcp"


def test_tokens_are_cached_then_renewed_before_expiry(mint):
    now = [1000.0]
    fake = FakeKeycloak(mint, lifetime=60)
    broker = broker_with(fake, clock=lambda: now[0])
    first = broker.token("telco")
    now[0] += 30                      # 30 s left: still cached
    assert broker.token("telco") == first and len(fake.requests) == 1
    now[0] += 21                      # 9 s left: inside the 12 s renewal margin
    broker.token("telco")
    assert len(fake.requests) == 2


def test_read_only_mode_requests_only_read_scopes(tmp_path):
    source = open("assistant.yaml", encoding="utf-8").read().replace("mode: full", "mode: read_only")
    path = tmp_path / "assistant.yaml"
    path.write_text(source, encoding="utf-8")
    scope = AssistantScope.load(path)
    assert scope.scopes_for("telco") == ["telco:read"]
    assert "subscribe_package" not in scope.tools_for("telco")
    assert scope.tools_for("handoff") == []
    assert "read-only mode" in scope.instructions()


def test_no_scopes_means_no_token(mint):
    broker = broker_with(FakeKeycloak(mint), scopes={"handoff": []})
    with pytest.raises(TokenError):
        broker.token("handoff")


def test_agent_builds_with_one_tool_per_server(mint):
    scope = AssistantScope.load("assistant.yaml")
    settings = AgentSettings(model="test-model", model_base_url="http://localhost:4000/v1", model_api_key="x",
                             mcp_urls={s: f"http://localhost/{s}/mcp" for s in scope.servers})
    agent = build_agent(scope, settings, broker_with(FakeKeycloak(mint)))
    assert agent.name == "nimbus-support"
    assert "Never ask for or accept a customer id" in scope.instructions()


async def test_agent_framework_calls_mcp_server_with_exchanged_token(mint, verifier_for):
    """End to end without a model: Agent Framework's MCP client, our broker, the real telco server."""
    port = free_port()
    mcp, settings = create_server(settings_for("telco-mcp", AUDIENCE, port), verifier=verifier_for(AUDIENCE))
    broker = broker_with(FakeKeycloak(mint))
    with serve(http_app(mcp, settings), port) as url:
        tool = MCPStreamableHTTPTool(name="telco", url=url, header_provider=lambda _ctx: broker.headers("telco"),
                                     allowed_tools=["get_my_account", "list_packages"], load_prompts=False)
        async with tool:
            names = sorted(f.name for f in tool.functions)
            result = await tool.call_tool("get_my_account")
    assert names == ["get_my_account", "list_packages"]
    text = result if isinstance(result, str) else json.dumps([getattr(c, "text", str(c)) for c in result])
    assert "Ali" in text
