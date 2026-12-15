"""OpenTelemetry setup for the MCP servers.

Traces go to any OTLP endpoint (the Aspire dashboard in docker-compose, Azure Monitor,
Jaeger, Phoenix). The MCP SDK already wraps each request in a span and picks up the
caller's trace context from the request's `_meta`, so one customer question shows up as
a single trace across the agent, the token exchange and every MCP server it touched.

Nothing sensitive is recorded: no tokens, no prompts, no tool arguments.
"""

from __future__ import annotations

import os

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

_configured = False


def setup_telemetry(service_name: str) -> None:
    """Export traces when OTEL_EXPORTER_OTLP_ENDPOINT is set; otherwise do nothing."""
    global _configured
    if _configured or not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    provider = TracerProvider(resource=Resource.create({
        "service.name": os.environ.get("OTEL_SERVICE_NAME", service_name),
        "service.namespace": "cs-accelerator",
    }))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))  # reads the OTEL_* env vars
    trace.set_tracer_provider(provider)
    _configured = True


tracer = trace.get_tracer("csa")
