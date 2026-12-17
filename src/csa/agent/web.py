"""Web chat for local testing: the same agent as the terminal CLI, in Agent Framework DevUI.

    python -m csa.agent.web --user cust-1001        # then open http://localhost:8090

DevUI shows the conversation, each tool call with its arguments and result, approval
buttons for purchases and new tickets, and the spans of each response. The full traces,
including the MCP servers' auth decisions, still go to the Aspire dashboard at
http://localhost:18888.

DEV ONLY. The page is bound to 127.0.0.1 with no login of its own: whoever opens it acts
as the customer signed in at startup. The production web chat signs each customer in with
authorization code + PKCE (the cs-web client) and is planned for Week 3.
"""

from __future__ import annotations

import argparse
import getpass
import logging
import os

from agent_framework.devui import serve

from csa.agent.cli import RECOVERABLE, setup_observability, sign_in


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--user", default="cust-1001")
    parser.add_argument("--scope-file", default=os.environ.get("ASSISTANT_SCOPE_FILE", "assistant.yaml"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("WEB_CHAT_PORT", "8090")))
    parser.add_argument("--verbose", action="store_true", help="show token exchanges (never the tokens)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING, format="  [%(name)s] %(message)s")
    setup_observability()
    password = os.environ.get("DEMO_USER_PASSWORD") or getpass.getpass(f"Password for {args.user}: ")
    try:
        _scope, _broker, agent = sign_in(args.user, password, args.scope_file)
    except RECOVERABLE as exc:
        raise SystemExit(f"Could not start the assistant: {type(exc).__name__}: {str(exc)[:300]}") from None

    print(f"Signed in as {args.user}. Web chat: http://localhost:{args.port}  Traces: http://localhost:18888")
    # Loopback only, so DevUI's own bearer token is not needed. Never bind this to another host.
    serve(entities=[agent], host="127.0.0.1", port=args.port, auth_enabled=False, auto_open=False)


if __name__ == "__main__":
    main()
