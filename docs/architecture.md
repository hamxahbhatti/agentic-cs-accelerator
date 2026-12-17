# Architecture

![Architecture diagram](architecture.png)

The same flow as a Mermaid chart:

```mermaid
flowchart LR
    C[Customer] -->|signs in| KC[(Keycloak)]
    C -->|chat| A[Support agent<br/>Microsoft Agent Framework]
    A -->|token exchange per server| KC
    A -->|model calls| MG[Model gateway<br/>agentgateway]
    MG --> M[LLM provider]
    A -->|MCP 2026-07-28, 60 s tokens| TG[Tool gateway<br/>agentgateway]
    TG -->|per-tool scope rules| T[Telco MCP]
    TG --> K[Tickets MCP]
    TG --> H[Handoff MCP]
    K --> TC{{Ticketing connector}}
    H --> Q[Human queue]
    S[Support staff] -->|console| H
    T & K & H -.->|verify keys, introspect writes| KC
```

## Components

| Component | Code | Role |
| --- | --- | --- |
| Scope file | `assistant.yaml` | What the assistant may talk about, which writes need approval, when to escalate, which scopes each server needs |
| Agent | `src/csa/agent/` | Builds instructions from the scope file, one MCP tool per server, approval for write tools |
| Token broker | `src/csa/agent/tokens.py` | RFC 8693 exchange per server, caching, early renewal |
| Telco MCP | `src/csa/telco_mcp/` | Account, balance, packages, idempotent purchases |
| Tickets MCP | `src/csa/tickets_mcp/` | Tickets behind a `TicketingConnector` interface (in-memory today) |
| Handoff MCP | `src/csa/handoff_mcp/` | Human queue; console tools for staff only |
| Shared auth | `src/csa/common/auth.py` | Token validation, scope checks, introspection, audit fields |
| Tool gateway | `gateway/tool-gateway.yaml` | Token validation and per-tool CEL rules in front of the servers |
| Model gateway | `gateway/model-gateway.yaml` | Holds the provider key; one place to switch providers |
| Identity | `identity/keycloak/bootstrap.sh` | Realm, clients, scopes, lifetimes, demo users |

## Design decisions

1. **Stateless MCP.** Servers run the 2026-07-28 single-exchange protocol: no sessions, so any
   replica can answer. State the model needs across calls is passed back explicitly
   (`request_id` for purchases).
2. **One token per server.** Audience-bound tokens stop a token from one server being replayed
   on another, and keep scopes minimal per call.
3. **Defence in depth.** The gateway and each server enforce the same rules; neither trusts the
   other to have done it.
4. **Customer from the token.** No tool takes a customer id as an argument.
5. **Connectors behind interfaces.** Ticketing systems plug in without changing tools or the agent.
6. **Gateways are swappable.** agentgateway locally; Azure API Management AI gateway on Azure,
   with the same routes and rules.
