"""Thin OpenTelemetry helpers.

Auto-instrumentation comes from ``opentelemetry-instrument`` + aws-opentelemetry-distro in the
container CMD (AgentCore Observability). These helpers add business-stage spans (generate,
validate, fix, upload, browser) so the trace shows main -> sub -> sandbox -> LLM. If OTel is
not installed/configured the calls are no-ops.
"""
from __future__ import annotations

import logging
import re
import time
from contextlib import contextmanager
from typing import Any, Iterator

try:  # pragma: no cover - import guard
    from opentelemetry import trace as _trace

    _tracer = _trace.get_tracer("gomoku.agents")
except Exception:  # pragma: no cover
    _trace = None
    _tracer = None


@contextmanager
def span(name: str, **attrs: Any) -> Iterator[dict]:
    """Start a span; yields a dict whose ``duration_ms`` is filled on exit."""
    record: dict = {"name": name}
    start = time.perf_counter()
    if _tracer is None:
        try:
            yield record
        finally:
            record["duration_ms"] = int((time.perf_counter() - start) * 1000)
        return
    with _tracer.start_as_current_span(name) as s:
        for k, v in attrs.items():
            if isinstance(v, (str, int, float, bool)):
                s.set_attribute(k, v)
        try:
            yield record
        except Exception as e:
            s.record_exception(e)
            s.set_attribute("error", True)
            raise
        finally:
            record["duration_ms"] = int((time.perf_counter() - start) * 1000)
            s.set_attribute("duration_ms", record["duration_ms"])


def add_event(name: str, **attrs: Any) -> None:
    if _trace is None:
        return
    cur = _trace.get_current_span()
    cur.add_event(name, {k: v for k, v in attrs.items() if isinstance(v, (str, int, float, bool))})


_SECRET_PATTERNS = [
    re.compile(r"(?i)(api[_-]?key|authorization|x-api-key|secret|token|password)(\"?\s*[:=]\s*\"?)([^\s\",}]+)"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)bearer\s+[a-z0-9._\-]+"),
]


def redact(text: str) -> str:
    out = _SECRET_PATTERNS[2].sub("Bearer ***", text)
    out = _SECRET_PATTERNS[0].sub(lambda m: f"{m.group(1)}{m.group(2)}***", out)
    out = _SECRET_PATTERNS[1].sub("AKIA***", out)
    return out


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            message = str(record.msg)
        record.msg = redact(message)
        record.args = None
        return True


def setup_logging(level: int = logging.INFO) -> None:
    root = logging.getLogger()
    if not any(isinstance(f, RedactingFilter) for f in root.filters):
        root.addFilter(RedactingFilter())
    for h in root.handlers:
        if not any(isinstance(f, RedactingFilter) for f in h.filters):
            h.addFilter(RedactingFilter())
    root.setLevel(level)
