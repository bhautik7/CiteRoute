"""Structured JSON logs for the API and the worker: one JSON object per line on stderr.

Fields: ``ts`` (UTC ISO 8601, ms), ``level``, ``logger``, ``message``, ``service``, and
``trace_id`` / ``span_id`` (W3C hex) when a span is active, so a log line links to its
trace; ``exc`` holds a formatted traceback when there is one.

* ``install_trace_context()`` wraps the log-record factory so every record carries
  ``trace_id`` / ``span_id`` attributes captured where it was logged (also visible to
  pytest's ``caplog``). Installed by ``configure_logging`` and ``setup_telemetry``.
* ``configure_logging(service)`` (API: ``app.main`` outside tests; worker: Celery's
  ``setup_logging`` signal, which also stops Celery from replacing the root handlers)
  puts one JSON handler on the root logger. Uvicorn's own handlers are removed and its
  loggers propagate to root instead, so each access/error line is written once, as JSON.
  Other root handlers (e.g. pytest's capture) are left alone; calling it again is a
  no-op.
* Secrets: messages and tracebacks pass through ``redact`` (bearer/basic credentials,
  ``key=``/``token=``/``password=``-style parameters, ``sk-``-style keys) and httpx's
  per-request INFO lines (full URLs) are silenced. Code should still never log secrets.
"""

import json
import logging
import os
import re
import sys
import threading
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace

LOG_LEVEL_ENV = "LOG_LEVEL"
UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")
QUIET_LOGGERS = ("httpx", "httpcore")  # INFO lines carry full request URLs

_REDACTIONS = (
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{6,}"), r"\1 [REDACTED]"),
    (
        re.compile(
            r"(?i)\b((?:api[_-]?)?key|token|secret|password|passwd|authorization|"
            r"x-goog-api-key)([\"']?\s*[=:]\s*[\"']?)[^\s\"'&,;]+"
        ),
        r"\1\2[REDACTED]",
    ),
    (re.compile(r"\b(sk|gsk|AIza)[-_A-Za-z0-9]{8,}"), "[REDACTED]"),
)

_lock = threading.Lock()
_factory_installed = False
_handler: logging.Handler | None = None


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def _trace_ids() -> tuple[str | None, str | None]:
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return None, None
    return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")


def install_trace_context() -> None:
    """Make every new ``LogRecord`` carry ``trace_id``/``span_id`` (None outside spans)."""
    global _factory_installed
    with _lock:
        if _factory_installed:
            return
        _factory_installed = True
        previous = logging.getLogRecordFactory()

        def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
            record = previous(*args, **kwargs)
            record.trace_id, record.span_id = _trace_ids()
            return record

        logging.setLogRecordFactory(factory)


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self.service = service

    def format(self, record: logging.LogRecord) -> str:
        trace_id = getattr(record, "trace_id", None)
        span_id = getattr(record, "span_id", None)
        if trace_id is None:  # record made before the factory was installed
            trace_id, span_id = _trace_ids()
        entry: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": redact(record.getMessage()),
            "service": self.service,
        }
        if trace_id is not None:
            entry["trace_id"] = trace_id
            entry["span_id"] = span_id
        if record.exc_info:
            entry["exc"] = redact(self.formatException(record.exc_info))
        elif record.exc_text:
            entry["exc"] = redact(record.exc_text)
        return json.dumps(entry, ensure_ascii=False, default=str)


def configure_logging(service: str, level: str | None = None) -> None:
    """One JSON handler on the root logger (idempotent; see the module docstring)."""
    global _handler
    install_trace_context()
    with _lock:
        if _handler is not None:
            return
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(JsonFormatter(service))
        root = logging.getLogger()
        root.addHandler(handler)
        root.setLevel((level or os.environ.get(LOG_LEVEL_ENV) or "INFO").upper())
        for name in UVICORN_LOGGERS:
            uv = logging.getLogger(name)
            uv.handlers.clear()
            uv.propagate = True
        for name in QUIET_LOGGERS:
            logging.getLogger(name).setLevel(logging.WARNING)
        _handler = handler
