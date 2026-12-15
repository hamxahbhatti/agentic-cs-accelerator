# Security model: zero-trust tokens for an AI agent

The agent is treated like any other untrusted workload. It never holds a broad or long-lived
credential, it can never act without a customer behind it, and every MCP server checks every
token itself, even behind the gateway.

## 1. Identities

| Identity | Keycloak client | How it gets tokens | Token lifetime | What it can do |
| --- | --- | --- | --- | --- |
| Customer (human) | `cs-web` (browser, auth code + PKCE); `cs-cli-dev` (terminal demo only) | Signs in | 5 min access; refresh tokens single-use | Talk to the agent. Its token is only accepted by the agent (`aud: cs-support-agent`) |
| Support agent (AI) | `cs-support-agent`, confidential | RFC 8693 token exchange of the customer's token | 60 s | Call one MCP server per token, with only the scopes that call needs |
| Support staff (human) | `cs-console` | Signs in | 5 min | Work the handoff queue (`handoff:console` and the `support-staff` role) |
| MCP servers | `telco-mcp`, `tickets-mcp`, `handoff-mcp`, confidential | None (no flows, no service account) | n/a | Be an audience; authenticate when introspecting tokens |

The agent client has **no service account**. It cannot obtain a token on its own, only by
exchanging a live customer token. If no customer is signed in, the agent can do nothing.

## 2. One tool call, step by step

```
customer token                         per-server token
aud: cs-support-agent                  aud: telco-mcp          <- only this server accepts it
scope: (none needed)      exchange     scope: telco:read        <- only what this call needs
customer_id: cust-1001   ---------->   customer_id: cust-1001   <- who the action is for
exp: +300 s                            azp: cs-support-agent    <- who is acting
                                       exp: +60 s
```

1. The customer signs in. Their token names the agent as audience (scope `cs-agent-audience`);
   Keycloak refuses an exchange if the subject token's audience does not include the requester.
2. Before calling the telco server, the agent's `TokenBroker` sends Keycloak:
   `grant_type=urn:ietf:params:oauth:grant-type:token-exchange`, the customer token as
   `subject_token`, and `scope=telco:read`, authenticated with the agent's client secret.
3. The `telco:read` scope carries an audience mapper, so the new token's `aud` is `telco-mcp`.
   The agent client's tokens live 60 seconds (`access.token.lifespan=60`).
4. The tool gateway validates the token (issuer, audience, expiry) and checks a CEL rule:
   `get_my_account` needs `telco:read`; `subscribe_package` needs `telco:subscribe`.
   Tools the token cannot use are hidden from `tools/list`.
5. The telco server validates the token again: signature against the realm's keys, issuer,
   audience `telco-mcp`, expiry, `typ: Bearer` (an ID token is refused), and the scope.
6. The server reads the customer from the token's `customer_id` claim. Tool arguments never
   choose the customer, so a prompt-injected agent cannot read or charge someone else.
7. For write tools the server also calls Keycloak's introspection endpoint. If the token is no
   longer active, or Keycloak cannot be reached, the write is refused (fail closed).
8. The server writes one audit line: event, customer, acting client (`azp`), token id (`jti`),
   outcome. Tokens themselves are never logged.

The broker caches each per-server token and renews it when 20% of its life (or 10 seconds) is
left, so a 60-second token is renewed at about 48 seconds.

## 3. Lifetimes and why

| Setting | Value | Reason |
| --- | --- | --- |
| Customer access token | 300 s | Short enough that a leaked token expires quickly |
| Agent per-server token | 60 s | Revocation by expiry within a minute, even without introspection |
| Refresh token | Rotated on every use, zero reuse | A stolen refresh token dies the first time either party uses it |
| SSO session | 30 min idle, 8 h maximum | Ends forgotten sessions |
| Signing key cache in servers | 5 min | Picks up Keycloak key rotation without restarts |
| Brute force | Lock after 5 failures | Stops password guessing on demo users |

## 4. Read-only mode, enforced twice

1. `assistant.yaml` `mode: read_only`: the agent only requests `*:read` scopes and the model
   never sees write tools.
2. Keycloak: remove the write scopes from `cs-support-agent`'s optional scopes. The agent then
   cannot obtain a write token at all, whatever its code or prompt says.

## 5. Revocation playbook

| Situation | Action | Effect |
| --- | --- | --- |
| One customer's session is compromised | Admin console: sign the user out | Refresh tokens die at once; writes stop at once (introspection); reads stop within 60 s |
| The agent misbehaves | Disable the `cs-support-agent` client | No new exchanges; writes stop at once; reads stop within 60 s |
| Agent secret leaked | Regenerate the client secret, update `AGENT_CLIENT_SECRET` | The old secret cannot exchange tokens; on its own it never could act without a customer token |
| Signing key suspected | Rotate the realm key | Servers fetch new keys within 5 min; tokens signed with the old key fail once it is removed |

Keycloak's own note matters here: revoking the subject (customer) token revokes exchanged
refresh tokens, but not exchanged access tokens. That is why per-server tokens are 60 seconds
and write tools introspect.

## 6. Mapping to the OWASP Top 10 for Agentic Applications

| Risk | Control in this repo |
| --- | --- |
| ASI01 Agent Goal Hijack | Customer comes from the token, not the prompt; writes need human approval in the client; tool results are treated as data in the instructions |
| ASI02 Tool Misuse | Per-tool scope rules at the gateway and in each server; idempotent purchases (`request_id`) |
| ASI03 Identity and Privilege Abuse | One identity per agent, no service account, audience-bound 60 s tokens, least-privilege scopes |
| ASI08 Cascading Failures | Request timeouts, fail-closed introspection |
| ASI09 Human-Agent Trust Exploitation | Approval prompt shows the exact tool and arguments before any purchase or ticket |

## 7. Known limits and next steps

- **No `act` claim.** Keycloak's standard token exchange does not add an RFC 8693 `act` claim;
  the acting party is `azp`. Audit records both `sub`/`customer_id` and `azp`.
- **Upscoping is allowed by default.** The exchange can add scopes the customer token lacked.
  Production: show consent for these scopes at sign-in and apply Keycloak's
  `downscope-assertion-grant-enforcer` client policy, so an exchange can only narrow.
- **Client secret.** Fine for local runs. Production: `private_key_jwt` client authentication,
  or Azure workload identity so there is no secret to leak.
- **Bearer tokens.** Next hardening step is DPoP, so a stolen token cannot be used from another
  machine. Keycloak only lets the original client exchange a DPoP-bound token.
- **Azure mode.** Entra ID with the on-behalf-of flow replaces Keycloak's exchange. Entra Agent
  ID can give the agent its own managed identity where the tenant has the licence; it stays an
  optional module.
