from __future__ import annotations

import contextvars
import json
import logging
import os
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator


trace_id_var: contextvars.ContextVar[str] = contextvars.ContextVar(
    "sreagent_trace_id", default=""
)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(
            {
                "timestamp": time.time(),
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage(),
                "trace_id": trace_id_var.get(),
                "service": os.getenv("SREAGENT_SERVICE", "sreagent"),
            },
            default=str,
        )


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
    logger.setLevel(os.getenv("LOG_LEVEL", "INFO"))
    logger.propagate = False
    return logger


@dataclass
class Metrics:
    counters: dict[str, float] = field(default_factory=dict)
    durations: dict[str, list[float]] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def increment(self, name: str, value: float = 1) -> None:
        with self.lock:
            self.counters[name] = self.counters.get(name, 0) + value

    def observe(self, name: str, value: float) -> None:
        with self.lock:
            bucket = self.durations.setdefault(name, [])
            bucket.append(value)
            if len(bucket) > 1000:
                del bucket[:-1000]

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            durations = {
                name: {
                    "count": len(values),
                    "avg": sum(values) / len(values) if values else 0,
                    "max": max(values) if values else 0,
                }
                for name, values in self.durations.items()
            }
            return {"counters": dict(self.counters), "durations": durations}

    def prometheus(self) -> str:
        snapshot = self.snapshot()
        lines = []
        for name, value in snapshot["counters"].items():
            safe = name.replace(".", "_").replace("-", "_")
            lines.extend([f"# TYPE {safe} counter", f"{safe} {value}"])
        for name, values in snapshot["durations"].items():
            safe = name.replace(".", "_").replace("-", "_")
            lines.extend(
                [
                    f"# TYPE {safe}_seconds summary",
                    f"{safe}_seconds_count {values['count']}",
                    f"{safe}_seconds_sum {values['avg'] * values['count']}",
                    f"{safe}_seconds_max {values['max']}",
                ]
            )
        return "\n".join(lines) + "\n"


metrics = Metrics()
logger = get_logger("sreagent.telemetry")


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[str]:
    trace_id = trace_id_var.get() or uuid.uuid4().hex
    token = trace_id_var.set(trace_id)
    started = time.perf_counter()
    logger.info("span.start %s %s", name, json.dumps(attributes, default=str))
    try:
        yield trace_id
        metrics.increment(f"{name}.success")
    except Exception:
        metrics.increment(f"{name}.failure")
        logger.exception("span.failure %s", name)
        raise
    finally:
        elapsed = time.perf_counter() - started
        metrics.observe(f"{name}.duration", elapsed)
        logger.info("span.end %s elapsed=%.4f", name, elapsed)
        trace_id_var.reset(token)


def configure_optional_observability() -> dict[str, bool]:
    status = {"langsmith": False, "agentops": False, "opentelemetry": False}
    if os.getenv("LANGCHAIN_API_KEY"):
        os.environ.setdefault("LANGCHAIN_TRACING_V2", "true")
        os.environ.setdefault("LANGCHAIN_PROJECT", "sreagent")
        status["langsmith"] = True
    if os.getenv("AGENTOPS_API_KEY"):
        try:
            import agentops

            agentops.init(api_key=os.environ["AGENTOPS_API_KEY"], tags=["sreagent"])
            status["agentops"] = True
        except Exception as exc:
            logger.warning("AgentOps unavailable: %s", exc)
    if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        try:
            from opentelemetry import trace
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            provider = TracerProvider(resource=Resource.create({"service.name": "sreagent"}))
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
            trace.set_tracer_provider(provider)
            status["opentelemetry"] = True
        except Exception as exc:
            logger.warning("OpenTelemetry unavailable: %s", exc)
    return status
