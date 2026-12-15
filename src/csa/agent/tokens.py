"""Short-lived, audience-bound tokens for the agent (RFC 8693 token exchange with Keycloak).

How the agent gets a token for one MCP call:

  customer token (aud: cs-support-agent, 5 min)
        |  token exchange, authenticated as the agent's own confidential client
        v
  per-server token (aud: telco-mcp only, scope: telco:read, ~60 s, azp: cs-support-agent)

- One token per MCP server: a token stolen from the telco call cannot be replayed
  on the tickets server.
- Only the scopes that server needs, and only read scopes in read-only mode.
- Lifetimes are short, so revocation by expiry happens within about a minute even
  without introspection; write tools also introspect.
- Tokens are cached and renewed before they expire (default: when 20% of their life,
  or 10 seconds, is left). They are never logged.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx
import jwt
from opentelemetry import trace

log = logging.getLogger("csa.tokens")
tracer = trace.get_tracer("csa.tokens")

TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
ACCESS_TOKEN = "urn:ietf:params:oauth:token-type:access_token"


class TokenError(RuntimeError):
    pass


@dataclass
class _Cached:
    token: str
    expires_at: float
    lifetime: float


class TokenBroker:
    """One broker per customer conversation."""

    def __init__(
        self,
        *,
        token_url: str,
        client_id: str,
        client_secret: str,
        subject_token: Callable[[], str],
        scopes_by_server: dict[str, list[str]],
        http: httpx.Client | None = None,
        renew_fraction: float = 0.2,
        renew_min_seconds: float = 10,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.token_url = token_url
        self.client_auth = (client_id, client_secret)
        self.subject_token = subject_token
        self.scopes_by_server = scopes_by_server
        self.http = http or httpx.Client(timeout=5)
        self.renew_fraction = renew_fraction
        self.renew_min_seconds = renew_min_seconds
        self.clock = clock
        self._cache: dict[str, _Cached] = {}
        self._lock = threading.Lock()

    def headers(self, server: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token(server)}"}

    def token(self, server: str) -> str:
        with self._lock, tracer.start_as_current_span(f"token {server}") as span:
            span.set_attribute("csa.token.server", server)
            cached = self._cache.get(server)
            if cached and not self._needs_renewal(cached):
                span.set_attributes({"csa.token.cache_hit": True,
                                     "csa.token.expires_in_s": int(cached.expires_at - self.clock())})
                return cached.token
            span.set_attribute("csa.token.cache_hit", False)
            fresh = self._exchange(server)
            self._cache[server] = fresh
            return fresh.token

    def revoke_local(self) -> None:
        """Drop every cached token, e.g. when the customer signs out."""
        with self._lock:
            self._cache.clear()

    def _needs_renewal(self, cached: _Cached) -> bool:
        margin = max(self.renew_min_seconds, cached.lifetime * self.renew_fraction)
        return cached.expires_at - self.clock() <= margin

    def _exchange(self, server: str) -> _Cached:
        scopes = self.scopes_by_server.get(server)
        if scopes is None:
            raise TokenError(f"No scopes configured for server '{server}'")
        if not scopes:
            raise TokenError(f"Server '{server}' has no scopes in this mode; the agent may not call it")
        response = self.http.post(
            self.token_url,
            auth=self.client_auth,
            data={
                "grant_type": TOKEN_EXCHANGE,
                "subject_token": self.subject_token(),
                "subject_token_type": ACCESS_TOKEN,
                "requested_token_type": ACCESS_TOKEN,
                "scope": " ".join(scopes),
            },
        )
        if response.status_code != 200:
            # Keycloak returns an OAuth error body; never include tokens in the message.
            detail = response.json().get("error_description", response.text[:200]) if response.content else ""
            raise TokenError(f"Token exchange for '{server}' failed ({response.status_code}): {detail}")
        body = response.json()
        token = body["access_token"]
        lifetime = float(body.get("expires_in", 60))
        claims = jwt.decode(token, options={"verify_signature": False})  # for logging only; servers verify
        trace.get_current_span().set_attributes({
            "oauth.grant_type": "token-exchange",
            "oauth.requested_scope": " ".join(scopes),
            "oauth.audience": str(claims.get("aud")),
            "oauth.acting_client": str(claims.get("azp")),
            "oauth.token_id": str(claims.get("jti")),
            "csa.token.expires_in_s": int(lifetime),
        })
        log.info(
            "exchanged token server=%s aud=%s scope=%s azp=%s exp_in=%ss jti=%s",
            server, claims.get("aud"), claims.get("scope"), claims.get("azp"), int(lifetime), claims.get("jti"),
        )
        return _Cached(token=token, expires_at=self.clock() + lifetime, lifetime=lifetime)


class CustomerSession:
    """The signed-in customer's own token, refreshed before it expires.

    The CLI signs in with Keycloak's direct-grant flow on a DEV-ONLY client so the demo
    runs in a terminal. A real app uses authorization code with PKCE in the browser and
    passes the resulting access token to the agent.
    """

    def __init__(self, *, token_url: str, client_id: str, username: str, password: str,
                 http: httpx.Client | None = None, clock: Callable[[], float] = time.time) -> None:
        self.token_url = token_url
        self.client_id = client_id
        self.http = http or httpx.Client(timeout=5)
        self.clock = clock
        self._set(self._request({"grant_type": "password", "username": username, "password": password,
                                 "scope": "openid"}))

    def access_token(self) -> str:
        if self.expires_at - self.clock() <= 30:
            self._set(self._request({"grant_type": "refresh_token", "refresh_token": self.refresh_token}))
        return self._access

    def _request(self, data: dict) -> dict:
        response = self.http.post(self.token_url, data={"client_id": self.client_id, **data})
        if response.status_code != 200:
            raise TokenError(f"Customer sign-in failed ({response.status_code}): "
                             f"{response.json().get('error_description', '')}")
        return response.json()

    def _set(self, body: dict) -> None:
        self._access = body["access_token"]
        self.refresh_token = body.get("refresh_token")
        self.expires_at = self.clock() + float(body.get("expires_in", 300))
