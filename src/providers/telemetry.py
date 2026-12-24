"""OpenTelemetry tracing, CoreWeave Forge (W&B Weave) tracing, and structured JSON logging."""

from __future__ import annotations

import functools
import json
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
)

_logger = logging.getLogger(__name__)


class StructuredJsonFormatter(logging.Formatter):
    """JSON log formatter embedding active OpenTelemetry trace_id and span_id."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "severity": record.levelname,
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }

        span_ctx = trace.get_current_span().get_span_context()
        if span_ctx and span_ctx.is_valid:
            payload["trace_id"] = format(span_ctx.trace_id, "032x")
            payload["span_id"] = format(span_ctx.span_id, "016x")

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload)


@lru_cache(maxsize=1)
def configure_logging(level: str | None = None) -> None:
    """Configure root logging with structured JSON output by default."""
    log_level = (level or os.getenv("LOG_LEVEL", "INFO")).upper()
    log_format = os.getenv("LOG_FORMAT", "json").lower()

    root = logging.getLogger()
    root.setLevel(log_level)
    if not root.handlers:
        handler = logging.StreamHandler()
        root.addHandler(handler)
    else:
        handler = root.handlers[0]

    if log_format == "json":
        handler.setFormatter(StructuredJsonFormatter())


@lru_cache(maxsize=1)
def configure_weave(project_name: str | None = None) -> bool:
    """Initialize CoreWeave Forge / W&B Weave tracing when WEAVE_PROJECT and WANDB_API_KEY are set."""
    project = (project_name or os.getenv("WEAVE_PROJECT", "")).strip()
    api_key = os.getenv("WANDB_API_KEY", "").strip()
    if not project or not api_key:
        return False

    try:
        import weave

        weave.init(project)
        _logger.info("Initialized CoreWeave Forge / Weave tracing for project %s", project)
        return True
    except Exception as exc:  # noqa: BLE001
        _logger.warning("Failed to initialize Weave tracing: %s", exc)
        return False


def weave_op[F: Callable[..., Any]](func: F) -> F:
    """Conditionally wrap a function with @weave.op() when Weave is configured."""
    wrapped_fn: Callable[..., Any] | None = None

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        nonlocal wrapped_fn
        if os.getenv("WEAVE_PROJECT") and os.getenv("WANDB_API_KEY"):
            if wrapped_fn is None:
                import weave

                wrapped_fn = weave.op()(func)
            return wrapped_fn(*args, **kwargs)
        return func(*args, **kwargs)

    return wrapper  # type: ignore[return-value]


@lru_cache(maxsize=1)
def configure_telemetry(service_name: str = "sports-gm-multi-agent") -> TracerProvider:
    """Configure and register OpenTelemetry TracerProvider and optional Weave tracing."""
    configure_logging()
    resource = Resource.create({"service.name": service_name})
    provider = TracerProvider(resource=resource)

    export_mode = os.getenv("OTEL_EXPORTER", "none").lower()
    if export_mode == "console":
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    elif export_mode == "console_batch":
        provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
    elif export_mode == "otlp":
        endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
        exporter = OTLPSpanExporter(endpoint=endpoint) if endpoint else OTLPSpanExporter()
        provider.add_span_processor(BatchSpanProcessor(exporter))

    trace.set_tracer_provider(provider)
    configure_weave()
    return provider


def get_tracer(name: str = __name__) -> trace.Tracer:
    """Return an OpenTelemetry tracer, ensuring the provider is initialized."""
    configure_telemetry()
    return trace.get_tracer(name)
