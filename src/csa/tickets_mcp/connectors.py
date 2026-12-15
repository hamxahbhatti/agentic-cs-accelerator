"""Ticketing connector interface.

The MCP server only talks to this interface. Week 1 ships the in-memory mock;
real systems (ServiceNow, Zendesk, Jira Service Management, Dynamics 365
Customer Service) plug in as new classes without touching the agent or the
MCP tool contracts.
"""

from __future__ import annotations

import itertools
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Literal, Protocol

Category = Literal["billing", "network", "package", "complaint", "other"]
Severity = Literal["low", "medium", "high"]


@dataclass
class Ticket:
    id: str
    customer_id: str
    category: Category
    severity: Severity
    summary: str
    details: str
    status: Literal["open", "in_progress", "resolved"] = "open"
    created_at: int = field(default_factory=lambda: int(time.time()))
    comments: list[str] = field(default_factory=list)

    def public_view(self) -> dict:
        data = asdict(self)
        data.pop("customer_id")  # never echo identifiers the caller did not provide
        return data


class TicketingConnector(Protocol):
    def create(self, customer_id: str, category: Category, severity: Severity, summary: str, details: str) -> Ticket: ...

    def get(self, ticket_id: str) -> Ticket | None: ...

    def list_for_customer(self, customer_id: str) -> list[Ticket]: ...

    def add_comment(self, ticket_id: str, comment: str) -> Ticket | None: ...


class InMemoryTicketing:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ids = itertools.count(5001)
        self._tickets: dict[str, Ticket] = {}

    def create(self, customer_id, category, severity, summary, details) -> Ticket:
        with self._lock:
            ticket = Ticket(f"TCK-{next(self._ids)}", customer_id, category, severity, summary, details)
            self._tickets[ticket.id] = ticket
            return ticket

    def get(self, ticket_id: str) -> Ticket | None:
        return self._tickets.get(ticket_id)

    def list_for_customer(self, customer_id: str) -> list[Ticket]:
        return [t for t in self._tickets.values() if t.customer_id == customer_id]

    def add_comment(self, ticket_id: str, comment: str) -> Ticket | None:
        with self._lock:
            ticket = self._tickets.get(ticket_id)
            if ticket:
                ticket.comments.append(comment)
            return ticket


def connector_from_env(name: str) -> TicketingConnector:
    if name == "memory":
        return InMemoryTicketing()
    raise ValueError(f"Unknown TICKETING_CONNECTOR '{name}'. Available: memory")
