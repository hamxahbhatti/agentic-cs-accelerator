"""Test helpers: a local signing key that stands in for Keycloak, and a live HTTP server."""

from __future__ import annotations

import socket
import threading
import time
import uuid
from contextlib import contextmanager

import httpx2
import jwt
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from csa.common.auth import KeycloakTokenVerifier
from csa.common.server import ServerSettings

ISSUER = "http://localhost:8080/realms/cs-accelerator"
AGENT_CLIENT = "cs-support-agent"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(scope="session")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="session")
def other_key():
    """A key Keycloak never used: tokens signed with it must be rejected."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def mint(signing_key):
    def _mint(audience: str, scopes: list[str], *, customer_id: str | None = "CUST-1001", sub: str = "user-ali",
              lifetime: int = 60, key=None, typ: str = "Bearer", issuer: str = ISSUER, roles: list[str] | None = None,
              azp: str = AGENT_CLIENT) -> str:
        now = int(time.time())
        claims = {
            "iss": issuer, "aud": audience, "sub": sub, "azp": azp, "typ": typ,
            "iat": now, "exp": now + lifetime, "jti": str(uuid.uuid4()), "scope": " ".join(scopes),
        }
        if customer_id:
            claims["customer_id"] = customer_id
        if roles:
            claims["realm_access"] = {"roles": roles}
        return jwt.encode(claims, key or signing_key, algorithm="RS256", headers={"kid": "test"})
    return _mint


@pytest.fixture
def verifier_for(signing_key):
    def _verifier(audience: str) -> KeycloakTokenVerifier:
        public = signing_key.public_key()
        return KeycloakTokenVerifier(issuer=ISSUER, audience=audience, key_resolver=lambda _token: public)
    return _verifier


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def settings_for(name: str, audience: str, port: int) -> ServerSettings:
    return ServerSettings(
        name=name, audience=audience, public_url=f"http://127.0.0.1:{port}/mcp",
        issuer=ISSUER, introspect_writes=False,
    )


@contextmanager
def serve(asgi_app, port: int):
    config = uvicorn.Config(asgi_app, host="127.0.0.1", port=port, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def client_for(url: str, token: str | None) -> Client:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    http = httpx2.AsyncClient(headers=headers, timeout=10)
    return Client(streamable_http_client(url, http_client=http), raise_exceptions=False)
