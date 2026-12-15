"""Telco MCP server: account, balance and package subscriptions for Nimbus Mobile (fictional).

Scopes:
  telco:read       get_my_account, list_packages
  telco:subscribe  subscribe_package (write, introspected, idempotent)
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Literal

from csa.common.server import ServerSettings, audit, build_server, http_app

AUDIENCE = "telco-mcp"


@dataclass
class Package:
    id: str
    name: str
    category: Literal["data", "voice", "bundle"]
    price: float
    validity_days: int
    description: str


@dataclass
class Account:
    customer_id: str
    name: str
    plan: Literal["prepaid", "postpaid"]
    balance: float
    active_packages: list[str] = field(default_factory=list)


CATALOG: dict[str, Package] = {
    p.id: p
    for p in [
        Package("PKG-DATA-D2", "Daily Data 2 GB", "data", 1.50, 1, "2 GB mobile data for 24 hours"),
        Package("PKG-DATA-W10", "Weekly Data 10 GB", "data", 5.00, 7, "10 GB mobile data for 7 days"),
        Package("PKG-VOICE-W300", "Weekly Talk 300", "voice", 3.00, 7, "300 on-net and off-net minutes"),
        Package("PKG-BUNDLE-M", "Monthly All-in-One", "bundle", 15.00, 30, "40 GB, 1000 minutes, 500 SMS"),
    ]
}


class Store:
    """In-memory store for Week 1. Swap for a real billing API behind the same methods."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.accounts: dict[str, Account] = {
            "CUST-1001": Account("CUST-1001", "Ali", "prepaid", 12.00, ["PKG-DATA-D2"]),
            "CUST-1002": Account("CUST-1002", "Sara", "prepaid", 2.00),
        }
        self.processed_requests: dict[str, dict] = {}

    def subscribe(self, customer_id: str, package_id: str, request_id: str) -> dict:
        with self._lock:
            key = f"{customer_id}:{request_id}"
            if key in self.processed_requests:  # idempotent replay: same answer, no second charge
                return {**self.processed_requests[key], "replayed": True}
            account = self.accounts[customer_id]
            package = CATALOG.get(package_id)
            if package is None:
                result = {"status": "rejected", "reason": "unknown package"}
            elif account.balance < package.price:
                result = {
                    "status": "rejected",
                    "reason": "insufficient balance",
                    "balance": account.balance,
                    "price": package.price,
                }
            else:
                account.balance = round(account.balance - package.price, 2)
                account.active_packages.append(package_id)
                result = {"status": "subscribed", "package": package.name, "new_balance": account.balance}
            self.processed_requests[key] = result
            return result


def create_server(settings: ServerSettings | None = None, store: Store | None = None, **kwargs):
    settings = settings or ServerSettings.from_env("telco-mcp", AUDIENCE, 8001)
    store = store or Store()
    mcp, guard = build_server(
        settings,
        instructions="Nimbus Mobile account data. The customer is always the one in the access token.",
        **kwargs,
    )

    @mcp.tool(description="Get the signed-in customer's plan, balance and active packages.")
    def get_my_account() -> dict:
        token = guard.require("telco:read")
        account = store.accounts.get(guard.customer_id(token))
        if account is None:
            return {"error": "account not found"}
        audit("telco.account.read", **guard.audit_fields(token))
        return {
            "name": account.name,
            "plan": account.plan,
            "balance": account.balance,
            "currency": "USD",
            "active_packages": [CATALOG[p].name for p in account.active_packages if p in CATALOG],
        }

    @mcp.tool(description="List packages the customer can buy, optionally filtered by category.")
    def list_packages(category: Literal["data", "voice", "bundle"] | None = None) -> list[dict]:
        guard.require("telco:read")
        return [
            {"id": p.id, "name": p.name, "category": p.category, "price": p.price,
             "validity_days": p.validity_days, "description": p.description}
            for p in CATALOG.values()
            if category is None or p.category == category
        ]

    @mcp.tool(
        description=(
            "Subscribe the signed-in customer to a package and charge their balance. "
            "Only call after the customer has explicitly confirmed. "
            "Pass a new unique request_id per purchase; retries must reuse the same request_id."
        )
    )
    async def subscribe_package(package_id: str, request_id: str) -> dict:
        token = await guard.require_active("telco:subscribe")
        customer = guard.customer_id(token)
        result = store.subscribe(customer, package_id, request_id)
        audit("telco.package.subscribe", package_id=package_id, request_id=request_id,
              outcome=result["status"], **guard.audit_fields(token))
        return result

    return mcp, settings


def app():
    mcp, settings = create_server()
    return http_app(mcp, settings)
