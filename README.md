# Agentic customer service accelerator

An open-source starting point for a governed customer service agent: it answers account
questions, sells packages, opens and tracks tickets, and hands the conversation to a human
when it should. It runs on your laptop with open-source parts and is built to move to Azure.

What makes it different from a chatbot demo is the control plane around the agent:

- **MCP 2026-07-28** tool servers (stateless) for telco account data, tickets and human handoff
- **Zero-trust tokens** with Keycloak: the agent exchanges the customer's token (RFC 8693) for
  a 60-second, single-audience, least-privilege token per tool server
- **Tool gateway and model gateway** (agentgateway): per-tool scope rules, provider keys kept
  out of the agent
- **Defence in depth**: every MCP server validates every token again, takes the customer from
  the token (never from the prompt), and introspects tokens before writes
- **Human in the loop**: purchases and new tickets wait for the customer's approval
- **A scope file** (`assistant.yaml`) instead of code changes to fit another business
- **OpenTelemetry end to end**: one trace per customer turn across the agent, the model call,
  each token exchange and every MCP server, with the auth decision recorded on each tool call

The demo operator, Nimbus Mobile, and all data are fictional.

![Architecture: the customer signs in with Keycloak and chats with the support agent. The agent exchanges the customer's token for a 60 second token per server and calls the Telco, Tickets and Handoff MCP servers through the tool gateway. Each server checks every token again. Model calls go through the model gateway to the LLM provider, and every turn is traced with OpenTelemetry.](docs/architecture.png)

More detail in [Architecture](docs/architecture.md).

## Quick start

Needs Docker and Python 3.12+. No API key needed if you have [Ollama](https://ollama.com)
with a tool-calling model (`ollama pull qwen3`).

```bash
cp .env.example .env            # change the secrets; the default model is Ollama qwen3
docker compose up -d --build    # Keycloak, setup job, 3 MCP servers, 2 gateways, trace dashboard
docker compose logs -f keycloak-setup   # wait for "Realm cs-accelerator is ready."

python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
set -a && source .env && set +a
python -m csa.agent.cli --user cust-1001 --verbose   # chat in the terminal
python -m csa.agent.cli --user cust-1001 --demo      # or play the scripted demo
```

Then open the trace dashboard at http://localhost:18888.

### Web chat (dev)

```bash
python -m csa.agent.web --user cust-1001     # then open http://localhost:8090
```

This serves the same agent in Agent Framework DevUI, which ships with `agent-framework`. You type in
a browser and see each tool call with its arguments and result, Approve and Reject buttons for
purchases and new tickets, and the spans of each response. The MCP servers' auth decisions show
in the Aspire dashboard at http://localhost:18888.

Dev only. The page listens on 127.0.0.1 with no login of its own: whoever opens it acts as the
customer signed in at startup. The production web chat signs each customer in with authorization
code + PKCE and is planned for Week 3. To chat as Sara, stop it and start it with `--user cust-1002`.

`--verbose` prints each token exchange (audience, scopes, lifetime, token id; never the token).
`--demo` plays six turns (balance, package advice, a purchase, a complaint ticket, an attempt
to read another customer's account, a handoff to a person) and auto-approves the two writes.
Demo users: `cust-1001` (Ali), `cust-1002` (Sara), `staff.amna` (support staff).
If the model, a tool server or Keycloak fails during a turn, the customer gets a short apology,
the error goes on that turn's trace, and the chat carries on.

If the tool gateway gives you trouble, set `TOOL_ROUTE=direct` to call the MCP servers on
ports 8001 to 8003. Every token rule still applies, because the servers enforce them.

The default model is `qwen3:latest`. Run `ollama pull qwen3` first, or set `MODEL_NAME` to a
model you already have. A small model (4B) runs the demo but sometimes does two steps in one turn.

### First run notes

- The tool gateway waits for `keycloak-setup` to finish. It loads Keycloak's signing keys at
  startup and stops if the realm is not there yet.
- The tool gateway keeps the address of each MCP server. If you rebuild or restart an MCP
  server container, run `docker compose restart tool-gateway` too, or calls fail with
  "Connection refused".
- agentgateway logs "no session key configured" at startup. Local demos can ignore it.
- If customer sign-in fails with "HTTPS required", a VPN such as Cloudflare WARP may be making
  local traffic look public to Keycloak. Turn the VPN off, or set `KEYCLOAK_DEV_HTTP=true` in
  `.env` and run `docker compose up keycloak-setup`. That lets the demo realm and the admin
  console (master realm) accept plain HTTP from any address. Dev only: never set it in production.
- On Groq, `openai/gpt-oss-120b` runs the whole demo but sometimes fills a reply with "…" before
  recovering. `qwen/qwen3.8-27b` called a tool that does not exist and Groq refused the request.
  The free tier's per-minute token limit makes the client retry a few times during the demo.

## What the traces show

Each customer turn is one `turn` trace, approvals included. Open it in the dashboard and you
see, in order:

| Span | From | What to look for |
| --- | --- | --- |
| `turn` | Terminal CLI | The whole customer turn; `csa.user_turn` is its number |
| `invoke_agent nimbus-support` | Agent Framework | One agent run, its duration and token usage (a turn with an approval has two) |
| `chat <model>` | Agent Framework | Each model call; prompts and replies only if `ENABLE_SENSITIVE_DATA=true` |
| `token telco` (and tickets, handoff) | Token broker | `csa.token.cache_hit`, `oauth.audience`, `oauth.requested_scope`, `oauth.token_id`, `csa.token.expires_in_s` |
| `tools/call get_my_account` | MCP server | `csa.auth.decision` (allowed, denied_missing_scope, denied_revoked), `csa.auth.required_scope`, `csa.auth.acting_client`, `csa.auth.customer_id`, `csa.auth.introspection_active` |

The MCP server spans join the agent's trace because the client sends the trace context in the
request's `_meta`. When the agent first connects to the MCP servers, the connection setup
(`initialize`, `server/discover`, `tools/list`) shows as a few short traces of its own. Raw tokens, prompts and tool arguments are never recorded by default.
Point `OTEL_EXPORTER_OTLP_ENDPOINT` at Azure Monitor, Jaeger or Phoenix instead and nothing
else changes.

## Tests

```bash
pytest -q
```

The suite runs real MCP servers over HTTP with a local signing key standing in for Keycloak.
It checks that tokens for another server, forged, expired, or ID tokens are refused; read-only
tokens cannot buy; customers cannot see each other's tickets; console tools need the staff
role; introspection fails closed; purchases are idempotent; token exchange sends the right
RFC 8693 parameters and renews early; Agent Framework's MCP client reaches a server with an
exchanged token; and the server's span joins the caller's trace with the auth decision on it.

## Status

| Part | State |
| --- | --- |
| MCP servers, shared auth, token broker, scope file, agent | Built, unit and integration tested |
| OpenTelemetry tracing (agent, token exchange, MCP servers) | Built and tested |
| Keycloak bootstrap, token exchange, Docker Compose, trace dashboard | Run end to end on Keycloak 26.4 and the Aspire dashboard |
| Tool gateway (agentgateway v1.8.1): token checks and per-tool CEL rules | Run end to end; allow and deny rules checked |
| Model gateway with Ollama (`model-gateway.ollama.yaml`) | Run end to end |
| Model gateway with Groq (`model-gateway.groq.yaml`) | Run end to end; the free tier rate limits a full demo |
| Model gateway with OpenAI (`model-gateway.yaml`) | Written against the agentgateway docs; not yet run |
| Dev web chat (`python -m csa.agent.web`, Agent Framework DevUI) | Runs locally |
| Production web chat (PKCE sign-in) and staff console | Week 3 |
| Azure deployment (`azd up`: Foundry hosted agent, Azure AI Gateway, Entra ID) | Week 2 |
| OPA policies and append-only audit store | Week 4 |
| Evals | Week 6 |
| Real ticketing connector | Planned |

## Docs

- [Architecture](docs/architecture.md)
- [Security model](docs/security-model.md): identities, token flow, lifetimes, revocation, OWASP mapping

## License

MIT
