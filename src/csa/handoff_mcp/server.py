"""Handoff MCP server: moves a conversation from the AI agent to a human.

Scopes:
  handoff:write    request_human_handoff, get_my_handoff (customer-delegated)
  handoff:console  list_handoff_queue, claim_handoff (support staff only;
                   also requires the realm role `support-staff` in the token)
"""

from __future__ import annotations

import itertools
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Literal

from csa.common.auth import AuthError
from csa.common.server import ServerSettings, audit, build_server, http_app

AUDIENCE = "handoff-mcp"
Reason = Literal["customer_asked", "repeated_failure", "high_severity_complaint", "out_of_scope", "negative_sentiment"]
Priority = Literal["normal", "urgent"]


@dataclass
class Handoff:
    id: str
    customer_id: str
    reason: Reason
    priority: Priority
    summary: str
    status: Literal["waiting", "claimed", "closed"] = "waiting"
    claimed_by: str | None = None
    created_at: int = field(default_factory=lambda: int(time.time()))


class Queue:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self.items: dict[str, Handoff] = {}

    def add(self, customer_id: str, reason: Reason, priority: Priority, summary: str) -> Handoff:
        with self._lock:
            item = Handoff(f"HO-{next(self._ids):04d}", customer_id, reason, priority, summary)
            self.items[item.id] = item
            return item

    def waiting(self) -> list[Handoff]:
        order = {"urgent": 0, "normal": 1}
        return sorted((h for h in self.items.values() if h.status == "waiting"),
                      key=lambda h: (order[h.priority], h.created_at))


def create_server(settings: ServerSettings | None = None, queue: Queue | None = None, **kwargs):
    settings = settings or ServerSettings.from_env("handoff-mcp", AUDIENCE, 8003)
    queue = queue or Queue()
    mcp, guard = build_server(
        settings,
        instructions="Escalates a customer conversation to a human support agent.",
        **kwargs,
    )

    def require_staff(scope: str):
        token = guard.require(scope)
        roles = (token.claims or {}).get("realm_access", {}).get("roles", [])
        if "support-staff" not in roles:
            raise AuthError("Only support staff can use the handoff console.")
        return token

    @mcp.tool(description=(
        "Hand the conversation to a human agent. Include a short, factual summary of the "
        "customer's issue and what has already been tried, so the human does not re-ask."
    ))
    async def request_human_handoff(reason: Reason, summary: str, priority: Priority = "normal") -> dict:
        token = await guard.require_active("handoff:write")
        item = queue.add(guard.customer_id(token), reason, priority, summary[:2000])
        position = [h.id for h in queue.waiting()].index(item.id) + 1
        audit("handoff.request", handoff_id=item.id, reason=reason, priority=priority, **guard.audit_fields(token))
        return {"handoff_id": item.id, "status": item.status, "queue_position": position}

    @mcp.tool(description="Check the status of the signed-in customer's handoff request.")
    def get_my_handoff(handoff_id: str) -> dict:
        token = guard.require("handoff:write")
        item = queue.items.get(handoff_id)
        if not item or item.customer_id != guard.customer_id(token):
            return {"error": "handoff not found"}
        return {"handoff_id": item.id, "status": item.status}

    @mcp.tool(description="Support staff: list waiting handoffs, urgent first.")
    def list_handoff_queue() -> list[dict]:
        require_staff("handoff:console")
        return [asdict(h) for h in queue.waiting()]

    @mcp.tool(description="Support staff: claim a waiting handoff.")
    async def claim_handoff(handoff_id: str) -> dict:
        token = require_staff("handoff:console")
        item = queue.items.get(handoff_id)
        if not item or item.status != "waiting":
            return {"error": "handoff not available"}
        item.status, item.claimed_by = "claimed", token.subject
        audit("handoff.claim", handoff_id=handoff_id, staff=token.subject, acting_client=token.client_id)
        return asdict(item)

    return mcp, settings


def app():
    mcp, settings = create_server()
    return http_app(mcp, settings)
