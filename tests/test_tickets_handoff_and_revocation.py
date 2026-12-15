"""Customer isolation on tickets, staff-only handoff console, and fail-closed revocation checks."""

from __future__ import annotations

import json

import httpx
import pytest

from csa.common.auth import Guard, Introspector
from csa.common.server import http_app
from csa.handoff_mcp.server import AUDIENCE as HANDOFF, create_server as create_handoff
from csa.tickets_mcp.server import AUDIENCE as TICKETS, create_server as create_tickets
from tests.conftest import client_for, free_port, serve, settings_for

pytestmark = pytest.mark.anyio


def payload(result):
    if result.structured_content is not None:
        data = result.structured_content
        return data.get("result", data) if isinstance(data, dict) else data
    return json.loads(result.content[0].text)


async def test_customers_cannot_see_each_others_tickets(verifier_for, mint):
    port = free_port()
    mcp, settings = create_tickets(settings_for("tickets-mcp", TICKETS, port), verifier=verifier_for(TICKETS))
    with serve(http_app(mcp, settings), port) as url:
        async with client_for(url, mint(TICKETS, ["tickets:read", "tickets:write"])) as ali:
            created = payload(await ali.call_tool("create_ticket", {
                "category": "network", "severity": "high",
                "summary": "No signal at home", "details": "Since Monday, no 4G in Block C."}))
        sara_token = mint(TICKETS, ["tickets:read"], customer_id="CUST-1002", sub="user-sara")
        async with client_for(url, sara_token) as sara:
            probe = payload(await sara.call_tool("get_ticket", {"ticket_id": created["id"]}))
            mine = payload(await sara.call_tool("list_my_tickets", {}))
    assert created["id"].startswith("TCK-")
    assert "customer_id" not in created
    assert probe == {"error": "ticket not found"}  # same answer as a missing ticket
    assert mine == []


async def test_handoff_console_needs_staff_role_not_just_scope(verifier_for, mint):
    port = free_port()
    mcp, settings = create_handoff(settings_for("handoff-mcp", HANDOFF, port), verifier=verifier_for(HANDOFF))
    with serve(http_app(mcp, settings), port) as url:
        async with client_for(url, mint(HANDOFF, ["handoff:write"])) as customer:
            handoff = payload(await customer.call_tool("request_human_handoff", {
                "reason": "customer_asked", "summary": "Wants a refund for a failed bundle purchase."}))
        no_role = mint(HANDOFF, ["handoff:console"], customer_id=None, sub="someone", azp="cs-console")
        async with client_for(url, no_role) as impostor:
            denied = await impostor.call_tool("list_handoff_queue", {})
        staff = mint(HANDOFF, ["handoff:console"], customer_id=None, sub="staff-1", azp="cs-console",
                     roles=["support-staff"])
        async with client_for(url, staff) as console:
            queue = payload(await console.call_tool("list_handoff_queue", {}))
    assert handoff["queue_position"] == 1
    assert denied.is_error and "support staff" in denied.content[0].text
    assert queue[0]["id"] == handoff["handoff_id"]


async def test_introspection_fails_closed_when_keycloak_is_unreachable():
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("keycloak down", request=request)

    introspector = Introspector(url="http://keycloak/introspect", client_id="telco-mcp", client_secret="s",
                                http=httpx.AsyncClient(transport=httpx.MockTransport(unreachable)))
    assert await introspector.is_active("any-token") is False


async def test_introspection_reports_revoked_tokens():
    def revoked(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"].startswith("Basic ")  # server authenticates itself
        return httpx.Response(200, json={"active": False})

    introspector = Introspector(url="http://keycloak/introspect", client_id="telco-mcp", client_secret="s",
                                http=httpx.AsyncClient(transport=httpx.MockTransport(revoked)))
    assert await introspector.is_active("revoked-token") is False
    assert isinstance(Guard(introspector=introspector), Guard)
