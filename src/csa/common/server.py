"""Builds an MCP server wired for Keycloak tokens, from environment settings."""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any

from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings

from csa.common.auth import Guard, Introspector, KeycloakTokenVerifier
from csa.common.telemetry import setup_telemetry

audit_log = logging.getLogger("csa.audit")


@dataclass(frozen=True)
class ServerSettings:
    name: str
    audience: str
    public_url: str
    issuer: str
    jwks_url: str | None = None
    introspection_client_id: str | None = None
    introspection_client_secret: str | None = None
    introspect_writes: bool = True
    allowed_hosts: list[str] = field(default_factory=list)

    @classmethod
    def from_env(cls, name: str, audience: str, default_port: int) -> "ServerSettings":
        prefix = name.upper().replace("-", "_")
        issuer = os.environ.get("KEYCLOAK_ISSUER", "http://localhost:8080/realms/cs-accelerator")
        internal = os.environ.get("KEYCLOAK_INTERNAL_URL")  # e.g. http://keycloak:8080/realms/cs-accelerator
        return cls(
            name=name,
            audience=audience,
            public_url=os.environ.get(f"{prefix}_PUBLIC_URL", f"http://localhost:{default_port}/mcp"),
            issuer=issuer,
            jwks_url=f"{internal}/protocol/openid-connect/certs" if internal else None,
            introspection_client_id=os.environ.get(f"{prefix}_CLIENT_ID", audience),
            introspection_client_secret=os.environ.get(f"{prefix}_CLIENT_SECRET"),
            introspect_writes=os.environ.get("INTROSPECT_WRITES", "true").lower() == "true",
            allowed_hosts=[h for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h],
        )

    @property
    def introspection_url(self) -> str:
        base = os.environ.get("KEYCLOAK_INTERNAL_URL", self.issuer)
        return f"{base}/protocol/openid-connect/token/introspect"


def build_server(settings: ServerSettings, *, instructions: str, verifier: KeycloakTokenVerifier | None = None) -> tuple[MCPServer, Guard]:
    verifier = verifier or KeycloakTokenVerifier(
        issuer=settings.issuer, audience=settings.audience, jwks_url=settings.jwks_url
    )
    introspector = None
    if settings.introspect_writes and settings.introspection_client_secret:
        introspector = Introspector(
            url=settings.introspection_url,
            client_id=settings.introspection_client_id or settings.audience,
            client_secret=settings.introspection_client_secret,
        )
    server = MCPServer(
        name=settings.name,
        instructions=instructions,
        token_verifier=verifier,
        auth=AuthSettings(
            issuer_url=settings.issuer,
            resource_server_url=settings.public_url,
            required_scopes=[],  # per-tool scopes are enforced by Guard
            validate_token_resource=False,  # the verifier checks the audience itself
        ),
    )
    return server, Guard(introspector=introspector)


def http_app(server: MCPServer, settings: ServerSettings):
    """Stateless streamable HTTP app (MCP 2026-07-28 single-exchange serving)."""
    setup_telemetry(settings.name)
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=bool(settings.allowed_hosts),
        allowed_hosts=settings.allowed_hosts,
    )
    return server.streamable_http_app(stateless_http=True, json_response=True, transport_security=security)


def audit(event: str, **fields: Any) -> None:
    """One JSON line per security-relevant action. Ship these to an append-only store."""
    audit_log.info(json.dumps({"ts": int(time.time()), "event": event, **fields}, default=str))
