"""Zero-trust token checks for every MCP server.

Every server validates every token itself, even behind the tool gateway:
signature, issuer, audience, expiry, token type and scope. The gateway is a
second line of defence, never the only one.

Rules this module enforces:
1. A token must be a Keycloak *access* token (typ "Bearer"), never an ID token.
2. Its audience must name this server (one token cannot be replayed on another server).
3. It must carry the scope the tool needs (read and write scopes are separate).
4. Customer identity comes from the token's `customer_id` claim, never from tool
   arguments, so a prompt-injected agent cannot read another customer's data.
5. Write tools can also ask Keycloak (token introspection) whether the token is
   still active, so a disabled client or killed session stops writes at once
   instead of when the token expires.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

import anyio
import httpx
import jwt
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.mcpserver.exceptions import ToolError
from opentelemetry import trace

log = logging.getLogger("csa.auth")

ALLOWED_ALGORITHMS = ["RS256", "PS256", "ES256"]


class AuthError(ToolError):
    """Raised inside a tool when the caller is not allowed to run it.

    A ToolError reaches the model as a readable `is_error` result (so the agent
    can explain the refusal), while any other exception would be masked.
    """


class KeycloakTokenVerifier:
    """Validates Keycloak access tokens locally against the realm's public keys.

    `issuer` is the public URL tokens are issued under (what clients see).
    `jwks_url` is where this server fetches signing keys; inside Docker this is
    the internal Keycloak address, which is why the two are configured apart.
    """

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        jwks_url: str | None = None,
        leeway_seconds: int = 5,
        key_resolver: Callable[[str], Any] | None = None,
    ) -> None:
        self.issuer = issuer.rstrip("/")
        self.audience = audience
        self.leeway = leeway_seconds
        if key_resolver is not None:
            self._resolve_key = key_resolver
        else:
            jwks_client = jwt.PyJWKClient(
                jwks_url or f"{self.issuer}/protocol/openid-connect/certs",
                cache_keys=True,
                lifespan=300,  # re-fetch keys at least every 5 minutes (key rotation)
            )
            self._resolve_key = lambda token: jwks_client.get_signing_key_from_jwt(token).key

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            key = await anyio.to_thread.run_sync(self._resolve_key, token)
            claims = jwt.decode(
                token,
                key,
                algorithms=ALLOWED_ALGORITHMS,
                audience=self.audience,
                issuer=self.issuer,
                leeway=self.leeway,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except (jwt.PyJWTError, httpx.HTTPError, OSError) as exc:
            # Log the reason class only; never log the token.
            log.info("token rejected: %s", type(exc).__name__)
            return None

        if claims.get("typ", "Bearer") != "Bearer":
            log.info("token rejected: typ=%s is not an access token", claims.get("typ"))
            return None

        return AccessToken(
            token=token,
            client_id=claims.get("azp", ""),
            scopes=claims.get("scope", "").split(),
            expires_at=int(claims["exp"]),
            resource=self.audience,
            subject=claims["sub"],
            claims=claims,
        )


class Introspector:
    """Active token check (RFC 7662) for high-risk calls.

    Local JWT validation cannot see revocation. Introspection asks Keycloak at
    call time, so write tools stop working as soon as the agent client is
    disabled or the customer's session is ended by an admin.
    """

    def __init__(
        self,
        *,
        url: str,
        client_id: str,
        client_secret: str,
        http: httpx.AsyncClient | None = None,
        timeout_seconds: float = 3.0,
    ) -> None:
        self.url = url
        self.auth = (client_id, client_secret)
        self.http = http or httpx.AsyncClient(timeout=timeout_seconds)

    async def is_active(self, token: str) -> bool:
        try:
            response = await self.http.post(
                self.url,
                data={"token": token, "token_type_hint": "access_token"},
                auth=self.auth,
            )
            response.raise_for_status()
            return bool(response.json().get("active"))
        except httpx.HTTPError as exc:
            # Fail closed: if we cannot confirm the token is active, refuse the write.
            log.warning("introspection failed, refusing write: %s", type(exc).__name__)
            return False


class Guard:
    """Per-server authorization helpers used inside tool functions."""

    def __init__(self, *, introspector: Introspector | None = None) -> None:
        self.introspector = introspector

    def require(self, scope: str) -> AccessToken:
        span = trace.get_current_span()  # the MCP SDK's "tools/call <tool>" span
        token = get_access_token()
        if token is None:
            span.set_attribute("csa.auth.decision", "unauthenticated")
            raise AuthError("Not authenticated.")
        claims = token.claims or {}
        span.set_attributes({
            "csa.auth.required_scope": scope,
            "csa.auth.token_scopes": " ".join(token.scopes),
            "csa.auth.acting_client": token.client_id,          # azp: which agent acted
            "csa.auth.customer_id": str(claims.get("customer_id", "")),
            "csa.auth.token_id": str(claims.get("jti", "")),
            "csa.auth.token_expires_in_s": (token.expires_at or 0) - int(time.time()),
        })
        if scope not in token.scopes:
            span.set_attribute("csa.auth.decision", "denied_missing_scope")
            log.info("denied: client=%s sub=%s missing scope %s", token.client_id, token.subject, scope)
            raise AuthError(f"This action needs the '{scope}' permission.")
        span.set_attribute("csa.auth.decision", "allowed")
        return token

    async def require_active(self, scope: str) -> AccessToken:
        """Scope check plus a live introspection call, for write tools."""
        token = self.require(scope)
        if self.introspector is not None:
            active = await self.introspector.is_active(token.token)
            trace.get_current_span().set_attribute("csa.auth.introspection_active", active)
            if not active:
                trace.get_current_span().set_attribute("csa.auth.decision", "denied_revoked")
                raise AuthError("Access has been revoked. Please start a new session.")
        return token

    @staticmethod
    def customer_id(token: AccessToken) -> str:
        customer = str((token.claims or {}).get("customer_id") or "")
        # A service account's own token must never pass as a customer.
        if not customer or customer.startswith("service-account-"):
            raise AuthError("This action needs a customer-delegated token.")
        return customer.upper()  # Keycloak lower-cases usernames; account ids are upper case

    @staticmethod
    def audit_fields(token: AccessToken) -> dict[str, Any]:
        """Fields every audit event records about who acted for whom."""
        claims = token.claims or {}
        return {
            "subject": token.subject,
            "customer_id": claims.get("customer_id"),
            "acting_client": token.client_id,
            "token_id": claims.get("jti"),
            "token_expires_in_s": (token.expires_at or 0) - int(time.time()),
        }
