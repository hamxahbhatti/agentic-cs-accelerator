"""Tickets MCP server.

Scopes:
  tickets:read   get_ticket, list_my_tickets
  tickets:write  create_ticket, add_ticket_comment (introspected)
"""

from __future__ import annotations

import os

from csa.common.server import ServerSettings, audit, build_server, http_app
from csa.tickets_mcp.connectors import Category, Severity, TicketingConnector, connector_from_env

AUDIENCE = "tickets-mcp"
NOT_FOUND = {"error": "ticket not found"}  # same answer for "missing" and "not yours": no existence leak


def create_server(settings: ServerSettings | None = None, connector: TicketingConnector | None = None, **kwargs):
    settings = settings or ServerSettings.from_env("tickets-mcp", AUDIENCE, 8002)
    connector = connector or connector_from_env(os.environ.get("TICKETING_CONNECTOR", "memory"))
    mcp, guard = build_server(
        settings,
        instructions="Customer support tickets. Customers only ever see their own tickets.",
        **kwargs,
    )

    def owned(ticket_id: str, customer_id: str):
        ticket = connector.get(ticket_id)
        return ticket if ticket and ticket.customer_id == customer_id else None

    @mcp.tool(description="Open a support ticket for the signed-in customer.")
    async def create_ticket(category: Category, severity: Severity, summary: str, details: str) -> dict:
        token = await guard.require_active("tickets:write")
        ticket = connector.create(guard.customer_id(token), category, severity, summary[:200], details[:4000])
        audit("tickets.create", ticket_id=ticket.id, category=category, severity=severity, **guard.audit_fields(token))
        return ticket.public_view()

    @mcp.tool(description="Get one of the signed-in customer's tickets by id.")
    def get_ticket(ticket_id: str) -> dict:
        token = guard.require("tickets:read")
        ticket = owned(ticket_id, guard.customer_id(token))
        return ticket.public_view() if ticket else NOT_FOUND

    @mcp.tool(description="List the signed-in customer's tickets, newest first.")
    def list_my_tickets() -> list[dict]:
        token = guard.require("tickets:read")
        tickets = connector.list_for_customer(guard.customer_id(token))
        return [t.public_view() for t in sorted(tickets, key=lambda t: t.created_at, reverse=True)]

    @mcp.tool(description="Add a comment from the customer to one of their tickets.")
    async def add_ticket_comment(ticket_id: str, comment: str) -> dict:
        token = await guard.require_active("tickets:write")
        if not owned(ticket_id, guard.customer_id(token)):
            return NOT_FOUND
        ticket = connector.add_comment(ticket_id, comment[:2000])
        audit("tickets.comment", ticket_id=ticket_id, **guard.audit_fields(token))
        return ticket.public_view()

    return mcp, settings


def app():
    mcp, settings = create_server()
    return http_app(mcp, settings)
