"""One trace from the agent through the token exchange to the MCP server, with auth decisions on the spans."""

from __future__ import annotations

import pytest
from agent_framework import MCPStreamableHTTPTool
from opentelemetry import trace
from opentelemetry.trace import SpanKind
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from csa.common.server import http_app
from csa.telco_mcp.server import AUDIENCE, create_server
from tests.conftest import free_port, serve, settings_for
from tests.test_agent_tokens_and_scope import FakeKeycloak, broker_with

pytestmark = pytest.mark.anyio

EXPORTER = InMemorySpanExporter()
_provider = TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(EXPORTER))
trace.set_tracer_provider(_provider)


async def test_one_trace_spans_agent_token_exchange_and_mcp_server(mint, verifier_for):
    EXPORTER.clear()
    port = free_port()
    mcp, settings = create_server(settings_for("telco-mcp", AUDIENCE, port), verifier=verifier_for(AUDIENCE))
    broker = broker_with(FakeKeycloak(mint))
    tracer = trace.get_tracer("test")
    with serve(http_app(mcp, settings), port) as url:
        with tracer.start_as_current_span("customer turn") as root:
            tool = MCPStreamableHTTPTool(name="telco", url=url, header_provider=lambda _c: broker.headers("telco"),
                                         allowed_tools=["get_my_account"], load_prompts=False)
            async with tool:
                await tool.call_tool("get_my_account")
        _provider.force_flush()

    spans = EXPORTER.get_finished_spans()
    server_span = next(s for s in spans if s.name == "tools/call get_my_account" and s.kind == SpanKind.SERVER)
    token_span = next(s for s in spans if s.name == "token telco" and s.attributes.get("oauth.audience"))

    assert server_span.attributes["csa.auth.decision"] == "allowed"
    assert server_span.attributes["csa.auth.required_scope"] == "telco:read"
    assert server_span.attributes["csa.auth.customer_id"] == "CUST-1001"
    assert token_span.attributes["oauth.audience"] == "telco-mcp"
    # The MCP server span joined the caller's trace (trace context travels in the request's _meta).
    assert server_span.context.trace_id == root.get_span_context().trace_id
    # No span carries a raw token.
    for span in spans:
        for value in (span.attributes or {}).values():
            assert not (isinstance(value, str) and value.count(".") == 2 and len(value) > 200)
