# Notes for Claude Code

Open-source accelerator for a governed customer service agent (fictional operator: Nimbus Mobile).
Read README.md for the overview and docs/security-model.md for the token design.

## Layout

- `src/csa/common/` shared auth (`KeycloakTokenVerifier`, `Guard`, `Introspector`), server factory, OpenTelemetry setup
- `src/csa/telco_mcp/`, `tickets_mcp/`, `handoff_mcp/` three stateless MCP servers (MCP Python SDK 2.3, `MCPServer`)
- `src/csa/agent/` Microsoft Agent Framework agent, token broker (RFC 8693 exchange per server), scope file loader, terminal CLI
- `identity/keycloak/bootstrap.sh` realm, clients, scopes, users (kcadm)
- `gateway/` agentgateway configs: tool gateway (MCP auth and per-tool rules), model gateway (OpenAI or Ollama)
- `assistant.yaml` the assistant's scope: topics, tools, read-only mode, approvals, escalation rules

## Commands

```bash
pip install -e ".[dev]"
pytest -q                                   # must stay green
cp .env.example .env                        # then change every secret
docker compose up -d --build
docker compose logs -f keycloak-setup       # wait for "Realm cs-accelerator is ready."
set -a && source .env && set +a
python -m csa.agent.cli --user cust-1001 --verbose
python -m csa.agent.cli --user cust-1001 --demo
python -m csa.agent.web --user cust-1001        # dev web chat at http://localhost:8090
```

Trace dashboard: http://localhost:18888. Keycloak admin: http://localhost:8080.

## Rules

- Never log, print or put a token, password or client secret in a span. Log `jti`, `aud`, `scope`, `azp`, `exp` only.
- The customer id always comes from the token, never from a tool argument or the prompt.
- Every MCP server validates every token itself, even behind the tool gateway.
- Write tools introspect the token first and fail closed.
- Keep the brand and data fictional. No real operator names.
- Docs: plain English, short sentences, no em dashes.

## First full run checklist

First full run done on 2026-12-15 (Keycloak 26.4, agentgateway v1.8.1, Ollama): items 1 to 6 pass.
Still open: `gateway/model-gateway.yaml` with OpenAI has not been run. The fixes are in the README's First run notes.

The original checklist, kept for re-checking after upgrades:

1. `identity/keycloak/bootstrap.sh` on Keycloak 26.4. Check: realm created, `cs-support-agent` has standard
   token exchange enabled, each scope's audience mapper puts the right `aud` in exchanged tokens, and
   `customer_id` appears in the customer's token.
2. Token exchange: `python -m csa.agent.cli --user cust-1001 --verbose` should log one exchange per server
   with `aud` = that server only and a 60 second lifetime.
3. `gateway/tool-gateway.yaml`: agentgateway must be v1.4.0 or later (CVE-2026-29791). Check that the
   `backendAuth` passthrough key name matches the current schema, and that the CEL rules allow and deny as expected.
   If it blocks progress, set `TOOL_ROUTE=direct` and come back to it.
4. Model: the default in `.env.example` calls Ollama directly (`qwen3:latest`). Then try
   `gateway/model-gateway.ollama.yaml` through the model gateway.
5. Traces: one trace per turn in the dashboard, with `token <server>` spans and `tools/call` spans carrying
   `csa.auth.decision`.
6. Update the Status table in README.md with what now runs, and add anything that needed fixing to the docs.
