#!/usr/bin/env bash
# Creates the cs-accelerator realm: clients, scopes, token lifetimes, demo users.
# Every block says which zero-trust rule it implements. Re-running is safe: an
# existing realm is left untouched (delete it in the admin console to rebuild).
set -euo pipefail

KC=/opt/keycloak/bin/kcadm.sh
REALM=cs-accelerator
SERVER="${KEYCLOAK_URL:-http://keycloak:8080}"

echo "Waiting for Keycloak at ${SERVER} ..."
for _ in $(seq 1 60); do
  if $KC config credentials --server "$SERVER" --realm master \
      --user "$KC_BOOTSTRAP_ADMIN_USERNAME" --password "$KC_BOOTSTRAP_ADMIN_PASSWORD" >/dev/null 2>&1; then
    break
  fi
  sleep 3
done

# DEV ONLY: plain HTTP from any address, for the demo realm and the master (admin console) realm.
# Keycloak's default (sslRequired=external) allows HTTP only from private addresses. Some VPNs
# (for example Cloudflare WARP) make local traffic arrive from a public address, and sign-in then
# fails with "HTTPS required". Never set this in production.
dev_http() {
  if [ "${KEYCLOAK_DEV_HTTP:-false}" = "true" ]; then
    for r in "$REALM" master; do
      $KC update "realms/${r}" -s sslRequired=none
    done
    echo "DEV ONLY: realms ${REALM} and master accept plain HTTP from any address (KEYCLOAK_DEV_HTTP=true)."
  fi
}

if $KC get "realms/${REALM}" >/dev/null 2>&1; then
  dev_http
  echo "Realm ${REALM} already exists; nothing else to do."
  exit 0
fi

# --- Realm: short sessions, single-use refresh tokens, brute-force lockout -------------
# Customer access tokens live 5 minutes. Refresh tokens rotate on every use (revokeRefreshToken)
# and cannot be replayed (refreshTokenMaxReuse=0): a stolen refresh token dies on first reuse.
$KC create realms -s realm="$REALM" -s enabled=true \
  -s accessTokenLifespan=300 \
  -s ssoSessionIdleTimeout=1800 -s ssoSessionMaxLifespan=28800 \
  -s revokeRefreshToken=true -s refreshTokenMaxReuse=0 \
  -s bruteForceProtected=true -s failureFactor=5

scope_id() {  # look up a client scope id by name
  $KC get client-scopes -r "$REALM" --fields id,name --format csv --noquotes | grep ",$1\$" | cut -d, -f1
}
client_id() {  # look up a client's internal id by clientId
  $KC get clients -r "$REALM" -q clientId="$1" --fields id --format csv --noquotes
}

# --- Minimal claims by default ----------------------------------------------------------
# New clients get only `basic` (sub, auth_time). No email, profile or roles unless a client
# asks for them, so tokens carry no more personal data than a tool needs.
for name in profile email roles web-origins acr address phone microprofile-jwt organization; do
  id=$(scope_id "$name" || true)
  [ -n "$id" ] && $KC delete "realms/${REALM}/default-default-client-scopes/${id}" >/dev/null 2>&1 || true
  [ -n "$id" ] && $KC delete "realms/${REALM}/default-optional-client-scopes/${id}" >/dev/null 2>&1 || true
done

new_scope() {  # name, audience-client: a scope that also stamps one audience on the token
  $KC create client-scopes -r "$REALM" -s name="$1" -s protocol=openid-connect \
    -s 'attributes."include.in.token.scope"=true' -s 'attributes."display.on.consent.screen"=true' >/dev/null
  local id; id=$(scope_id "$1")
  $KC create "client-scopes/${id}/protocol-mappers/models" -r "$REALM" \
    -s name="aud-$2" -s protocol=openid-connect -s protocolMapper=oidc-audience-mapper \
    -s "config.\"included.client.audience\"=$2" \
    -s 'config."access.token.claim"=true' -s 'config."id.token.claim"=false' >/dev/null
}

# --- Resource servers (the three MCP servers) -------------------------------------------
# Confidential, no login flows, no service account: they exist to be an audience and to
# authenticate when they introspect tokens before write calls.
for rs in telco-mcp tickets-mcp handoff-mcp; do
  var="$(echo "${rs}" | tr 'a-z-' 'A-Z_')_CLIENT_SECRET"
  $KC create clients -r "$REALM" -s clientId="$rs" -s enabled=true -s publicClient=false \
    -s standardFlowEnabled=false -s directAccessGrantsEnabled=false -s serviceAccountsEnabled=false \
    -s implicitFlowEnabled=false -s secret="${!var}" >/dev/null
done

# --- Per-server scopes: read and write split, each bound to one audience -----------------
new_scope "telco:read"       telco-mcp
new_scope "telco:subscribe"  telco-mcp
new_scope "tickets:read"     tickets-mcp
new_scope "tickets:write"    tickets-mcp
new_scope "handoff:write"    handoff-mcp
new_scope "handoff:console"  handoff-mcp

# customer_id claim: Week 1 maps the username (cust-1001) to customer_id.
# Production: a user attribute or the CRM id from a brokered identity provider.
$KC create client-scopes -r "$REALM" -s name=customer-id -s protocol=openid-connect \
  -s 'attributes."include.in.token.scope"=false' >/dev/null
$KC create "client-scopes/$(scope_id customer-id)/protocol-mappers/models" -r "$REALM" \
  -s name=customer-id -s protocol=openid-connect -s protocolMapper=oidc-usermodel-property-mapper \
  -s 'config."user.attribute"=username' -s 'config."claim.name"=customer_id' \
  -s 'config."jsonType.label"=String' -s 'config."access.token.claim"=true' \
  -s 'config."id.token.claim"=false' -s 'config."userinfo.token.claim"=false' >/dev/null

# --- The agent: confidential client that may only exchange customer tokens ---------------
# - no login flows and NO service account: it can never act without a customer behind it
# - standard token exchange (RFC 8693) on
# - its tokens live 60 seconds
# - write scopes are optional: requested per call, never present by default
$KC create clients -r "$REALM" -s clientId=cs-support-agent -s enabled=true -s publicClient=false \
  -s standardFlowEnabled=false -s directAccessGrantsEnabled=false -s serviceAccountsEnabled=false \
  -s implicitFlowEnabled=false -s secret="${AGENT_CLIENT_SECRET}" \
  -s 'attributes."standard.token.exchange.enabled"=true' \
  -s 'attributes."access.token.lifespan"=60' >/dev/null
AGENT=$(client_id cs-support-agent)
$KC update "clients/${AGENT}/default-client-scopes/$(scope_id customer-id)" -r "$REALM"
for s in telco:read telco:subscribe tickets:read tickets:write handoff:write; do
  $KC update "clients/${AGENT}/optional-client-scopes/$(scope_id "$s")" -r "$REALM"
done

# customer tokens must name the agent as an audience, or Keycloak refuses the exchange
new_scope "cs-agent-audience" cs-support-agent

# --- Customer-facing clients -------------------------------------------------------------
# cs-web: browser app, authorization code + PKCE (S256), the production path.
$KC create clients -r "$REALM" -s clientId=cs-web -s enabled=true -s publicClient=true \
  -s standardFlowEnabled=true -s directAccessGrantsEnabled=false \
  -s 'redirectUris=["http://localhost:8501/*"]' -s 'webOrigins=["+"]' \
  -s 'attributes."pkce.code.challenge.method"=S256' >/dev/null
# cs-cli-dev: DEV ONLY. Direct grant so the demo runs in a terminal. Never enable in production.
$KC create clients -r "$REALM" -s clientId=cs-cli-dev -s enabled=true -s publicClient=true \
  -s standardFlowEnabled=false -s directAccessGrantsEnabled=true \
  -s 'description=DEV ONLY - direct grant for the terminal demo' >/dev/null
for c in cs-web cs-cli-dev; do
  $KC update "clients/$(client_id $c)/default-client-scopes/$(scope_id cs-agent-audience)" -r "$REALM"
  $KC update "clients/$(client_id $c)/default-client-scopes/$(scope_id customer-id)" -r "$REALM"
done

# --- Staff console: realm roles in the token, console scope on request --------------------
$KC create roles -r "$REALM" -s name=support-staff -s 'description=Can work the human handoff queue' >/dev/null
$KC create clients -r "$REALM" -s clientId=cs-console -s enabled=true -s publicClient=true \
  -s standardFlowEnabled=true -s directAccessGrantsEnabled=true \
  -s 'redirectUris=["http://localhost:8502/*"]' -s 'webOrigins=["+"]' \
  -s 'attributes."pkce.code.challenge.method"=S256' >/dev/null
CONSOLE=$(client_id cs-console)
$KC update "clients/${CONSOLE}/default-client-scopes/$(scope_id roles)" -r "$REALM"
$KC update "clients/${CONSOLE}/optional-client-scopes/$(scope_id handoff:console)" -r "$REALM"

# --- Demo users (fictional) ----------------------------------------------------------------
new_user() {  # username first last
  $KC create users -r "$REALM" -s username="$1" -s firstName="$2" -s lastName="$3" \
    -s email="$1@nimbus.example" -s emailVerified=true -s enabled=true >/dev/null
  $KC set-password -r "$REALM" --username "$1" --new-password "$DEMO_USER_PASSWORD"
}
new_user cust-1001 Ali Demo
new_user cust-1002 Sara Demo
new_user staff.amna Amna Staff
$KC add-roles -r "$REALM" --uusername staff.amna --rolename support-staff

dev_http
echo "Realm ${REALM} is ready."
