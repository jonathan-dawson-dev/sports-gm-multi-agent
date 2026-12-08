"""OpenTelemetry configuration for LangGraph nodes and external tool calls."""

from __future__ import annotations

import os
from functools import lru_cache

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
)


@lru_cache(maxsize=1)
def configure_telemetry(service_name: str = "sports-gm-multi-agent") -> TracerProvider:
    """Configure and register the global OpenTelemetry TracerProvider."""
    resource = Resource.create({"service.name": service_name})
    provider = TracerProvider(resource=resource)

    export_mode = os.getenv("OTEL_EXPORTER", "none").lower()
    if export_mode == "console":
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    elif export_mode == "console_batch":
        provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))

    trace.set_tracer_provider(provider)
    return provider


def get_tracer(name: str = __name__) -> trace.Tracer:
    """Return an OpenTelemetry tracer, ensuring the provider is initialized."""
    configure_telemetry()
    return trace.get_tracer(name)
