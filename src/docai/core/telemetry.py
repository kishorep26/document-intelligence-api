"""OpenTelemetry setup. Exports OTLP/HTTP when enabled; otherwise spans are no-ops."""

from __future__ import annotations

from typing import TYPE_CHECKING

from opentelemetry import trace

if TYPE_CHECKING:
    from fastapi import FastAPI

_configured = False


def configure_tracing(service_name: str, enabled: bool) -> None:
    """Install a tracer provider. Endpoint comes from the standard OTEL_EXPORTER_OTLP_* env vars."""
    global _configured
    if _configured or not enabled:
        return
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    _configured = True


def instrument_app(app: FastAPI, enabled: bool) -> None:
    if not enabled:
        return
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(app, excluded_urls="healthz,readyz")


tracer = trace.get_tracer("docai")
