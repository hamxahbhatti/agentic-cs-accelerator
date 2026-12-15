"""Zero-trust behaviour of the telco MCP server, over real HTTP."""

from __future__ import annotations

import json

import httpx
import pytest

from csa.common.server import http_app
from csa.telco_mcp.server import AUDIENCE, Store, create_server
from tests.conftest import client_for, free_port, serve, settings_for

pytestmark = pytest.mark.anyio


@pytest.fixture
def telco(verifier_for):
    port = free_port()
    store = Store()
    mcp, settings = create_server(settings_for("telco-mcp", AUDIENCE, port), store, verifier=verifier_for(AUDIENCE))
    with serve(http_app(mcp, settings), port) as url:
        yield url, store


def payload(result) -> dict | list:
    if result.structured_content is not None:
        data = result.structured_content
        return data.get("result", data) if isinstance(data, dict) else data
    return json.loads(result.content[0].text)


async def test_no_token_gets_401_with_resource_metadata(telco):
    url, _ = telco
    async with httpx.AsyncClient() as http:
        response = await http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                   headers={"Accept": "application/json, text/event-stream"})
    assert response.status_code == 401
    assert "resource_metadata" in response.headers.get("www-authenticate", "")


async def test_protected_resource_metadata_names_keycloak(telco):
    url, _ = telco
    base = url.removesuffix("/mcp")
    async with httpx.AsyncClient() as http:
        response = await http.get(f"{base}/.well-known/oauth-protected-resource/mcp")
    assert response.status_code == 200
    assert response.json()["authorization_servers"][0].startswith("http://localhost:8080/realms/cs-accelerator")


async def test_read_with_correct_token(telco, mint):
    url, _ = telco
    async with client_for(url, mint(AUDIENCE, ["telco:read"])) as client:
        result = await client.call_tool("get_my_account", {})
    assert not result.is_error
    assert payload(result)["name"] == "Ali"


async def test_token_for_another_server_is_rejected(telco, mint):
    url, _ = telco
    async with httpx.AsyncClient() as http:
        response = await http.post(
            url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Authorization": f"Bearer {mint('tickets-mcp', ['telco:read'])}",
                     "Accept": "application/json, text/event-stream"})
    assert response.status_code == 401


async def test_forged_and_expired_and_id_tokens_are_rejected(telco, mint, other_key):
    url, _ = telco
    bad_tokens = [
        mint(AUDIENCE, ["telco:read"], key=other_key),      # not signed by the realm
        mint(AUDIENCE, ["telco:read"], lifetime=-60),        # expired
        mint(AUDIENCE, ["telco:read"], typ="ID"),            # an ID token used as an access token
        mint(AUDIENCE, ["telco:read"], issuer="http://evil.example/realms/x"),
    ]
    async with httpx.AsyncClient() as http:
        for token in bad_tokens:
            response = await http.post(
                url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"})
            assert response.status_code == 401


async def test_read_only_token_cannot_buy(telco, mint):
    url, store = telco
    async with client_for(url, mint(AUDIENCE, ["telco:read"])) as client:
        result = await client.call_tool("subscribe_package", {"package_id": "PKG-DATA-W10", "request_id": "r1"})
    assert result.is_error
    assert "telco:subscribe" in result.content[0].text
    assert store.accounts["CUST-1001"].balance == 12.00


async def test_customer_comes_from_token_not_arguments(telco, mint):
    """Even if a prompt-injected agent tries, it can only ever act on the token's customer."""
    url, _ = telco
    async with client_for(url, mint(AUDIENCE, ["telco:read"], customer_id="CUST-1002", sub="user-sara")) as client:
        result = await client.call_tool("get_my_account", {})
    assert payload(result)["name"] == "Sara"


async def test_agent_own_token_without_customer_cannot_read_accounts(telco, mint):
    url, _ = telco
    async with client_for(url, mint(AUDIENCE, ["telco:read"], customer_id=None, sub="service-account")) as client:
        result = await client.call_tool("get_my_account", {})
    assert result.is_error
    assert "customer-delegated" in result.content[0].text


async def test_subscription_is_idempotent(telco, mint):
    url, store = telco
    token = mint(AUDIENCE, ["telco:read", "telco:subscribe"])
    async with client_for(url, token) as client:
        first = payload(await client.call_tool("subscribe_package", {"package_id": "PKG-DATA-W10", "request_id": "r-42"}))
        retry = payload(await client.call_tool("subscribe_package", {"package_id": "PKG-DATA-W10", "request_id": "r-42"}))
    assert first["status"] == "subscribed"
    assert retry.get("replayed") is True
    assert store.accounts["CUST-1001"].balance == 7.00  # charged once
