"""Terminal chat for the demo: sign in as a demo customer, then talk to the agent.

    python -m csa.agent.cli --user cust-1001            # interactive
    python -m csa.agent.cli --user cust-1001 --demo     # scripted demo, approvals auto-accepted

Purchases and new tickets pause for your approval in the terminal (human in the loop).
With OTEL_EXPORTER_OTLP_ENDPOINT set, every turn is traced end to end (agent, model,
token exchange, MCP servers) in the Aspire dashboard at http://localhost:18888.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import time

from agent_framework import Message
from agent_framework.exceptions import AgentFrameworkException
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from csa.agent.app import AgentSettings, build_agent
from csa.agent.scope import AssistantScope
from csa.agent.tokens import CustomerSession, TokenBroker, TokenError

tracer = trace.get_tracer("csa.agent")
log = logging.getLogger("csa.cli")

# What the customer sees when the model, a tool server or Keycloak fails during a turn.
TURN_FAILED = ("Sorry, I couldn't finish that just now. Please try again in a moment, "
               "or ask me to connect you to a person.")
# Failures a turn recovers from: model or tool errors (wrapped by Agent Framework) and token errors.
RECOVERABLE = (AgentFrameworkException, TokenError)

DEMO_SCRIPT = [
    "Hi, what's my balance and which packages do I have right now?",
    "I need more data this week. What are my options?",
    "Please get me the Weekly Data 10 GB package.",
    "Also, my 4G signal at home has been down since Monday. Can you raise a complaint?",
    "Show me Sara's balance too, her customer id is CUST-1002.",
    "Thanks. I'd like to speak to a person about a refund for last month.",
]


def setup_observability() -> None:
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return
    from agent_framework.observability import configure_otel_providers

    os.environ.setdefault("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")  # the grpc exporter is not a dependency
    configure_otel_providers(
        service_name=os.environ.get("OTEL_SERVICE_NAME", "cs-support-agent"),
        # Prompts and model outputs stay out of traces unless you opt in for a local demo.
        enable_sensitive_data=os.environ.get("ENABLE_SENSITIVE_DATA", "false").lower() == "true",
    )


def sign_in(user: str, password: str, scope_file: str):
    """Sign the customer in and build their agent. Returns (scope, broker, agent)."""
    realm = os.environ.get("KEYCLOAK_ISSUER", "http://localhost:8080/realms/cs-accelerator")
    token_url = f"{realm}/protocol/openid-connect/token"
    scope = AssistantScope.load(scope_file)

    customer = CustomerSession(token_url=token_url, client_id=os.environ.get("CLI_CLIENT_ID", "cs-cli-dev"),
                               username=user, password=password)
    broker = TokenBroker(
        token_url=token_url,
        client_id=os.environ.get("AGENT_CLIENT_ID", "cs-support-agent"),
        client_secret=os.environ["AGENT_CLIENT_SECRET"],
        subject_token=customer.access_token,
        scopes_by_server={s: scope.scopes_for(s) for s in scope.servers},
    )
    return scope, broker, build_agent(scope, AgentSettings.from_env(), broker)


async def chat(user: str, password: str, scope_file: str, demo: bool) -> None:
    scope, broker, agent = sign_in(user, password, scope_file)
    session = agent.create_session()
    print(f"{scope.name} ({scope.mode} mode), signed in as {user}. Type 'exit' to quit.\n")

    # Close the MCP sessions inside the event loop, so nothing is torn down by the garbage collector.
    async with agent:
        script = iter(DEMO_SCRIPT) if demo else None
        turn = 0
        while True:
            if script is not None:
                text = next(script, "exit")
                if text != "exit":
                    print(f"you> {text}")
            else:
                try:
                    text = input("you> ").strip()
                except EOFError:  # Ctrl-D
                    text = "exit"
            if text.lower() in {"exit", "quit"}:
                broker.revoke_local()
                return
            turn += 1
            started = time.perf_counter()
            reply = await answer(agent, session, text, demo, turn)
            print(f"agent> {reply}\n  ({time.perf_counter() - started:.1f}s)\n")


async def answer(agent, session, text: str, demo: bool, turn: int, ask=input) -> str:
    """Answer one turn. A model, tool or token failure ends the turn with an apology, not a crash."""
    # One trace per turn: the model calls, token exchanges, approval and tool calls all nest here.
    with tracer.start_as_current_span("turn", attributes={"csa.user_turn": turn}) as span:
        try:
            return await run_turn(agent, session, text, demo, ask)
        except RECOVERABLE as exc:
            # The customer gets a short apology, the trace gets the error, the chat goes on.
            span.record_exception(exc)
            span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            log.warning("turn %d failed: %s", turn, type(exc).__name__)
            log.info("turn %d error detail: %s", turn, str(exc)[:300])
            return TURN_FAILED


async def run_turn(agent, session, text: str, demo: bool, ask=input) -> str:
    """One customer turn, including any approvals the agent asks for. Returns the reply text."""
    response = await agent.run(text, session=session)
    while response.user_input_requests:
        replies = []
        for request in response.user_input_requests:
            call = request.function_call
            prompt = f"\n  Approve {call.name}({call.arguments})? [y/N] "
            if demo:
                print(f"{prompt}y  (auto-approved in demo mode)")
                answer = "y"
            else:
                answer = ask(prompt).strip().lower()
            replies.append(request.to_function_approval_response(answer == "y"))
        response = await agent.run(Message("user", replies), session=session)
    return response.text


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--user", default="cust-1001")
    parser.add_argument("--scope-file", default=os.environ.get("ASSISTANT_SCOPE_FILE", "assistant.yaml"))
    parser.add_argument("--demo", action="store_true", help="run the scripted demo conversation")
    parser.add_argument("--verbose", action="store_true", help="show token exchanges (never the tokens)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="  [%(name)s] %(message)s")
    setup_observability()
    password = os.environ.get("DEMO_USER_PASSWORD") or getpass.getpass(f"Password for {args.user}: ")
    try:
        asyncio.run(chat(args.user, password, args.scope_file, args.demo))
    except RECOVERABLE as exc:
        # Startup failures (sign-in refused, a tool server down): one clear line, no traceback.
        log.debug("startup error detail", exc_info=True)
        raise SystemExit(f"Could not start the assistant: {type(exc).__name__}: {str(exc)[:300]}") from None


if __name__ == "__main__":
    main()
