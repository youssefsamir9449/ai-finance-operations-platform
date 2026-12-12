"""Structured JSON logging with correlation ids and secret redaction.

Logs carry identifiers, hashes and counts. They never carry customer document content, extracted
text, monetary amounts or credentials.
"""

from __future__ import annotations

import json
import logging
import sys
from contextlib import contextmanager
from contextvars import ContextVar, Token
from datetime import datetime, timezone
from collections.abc import Generator
from typing import Any, Mapping, cast, Collection

from finance_platform.domain.ids import new_correlation_id

_correlation_id: ContextVar[str | None] = ContextVar("correlation_id", default=None)

#: Keys whose values are redacted at any depth.
REDACTED_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "token",
        "access_token",
        "refresh_token",
        "api_key",
        "apikey",
        "api_secret",
        "secret",
        "client_secret",
        "authorization",
        "cookie",
        "set-cookie",
        "private_key",
        "credential",
        "credentials",
    }
)

REDACTED = "[redacted]"


def current_correlation_id() -> str | None:
    return _correlation_id.get()


def bind_correlation_id(correlation_id: str | None = None) -> Token[str | None]:
    return _correlation_id.set(correlation_id or new_correlation_id())


def reset_correlation_id(token: Token[str | None]) -> None:
    _correlation_id.reset(token)


@contextmanager
def correlation_context(correlation_id: str | None = None) -> Generator[str, None, None]:
    bound = correlation_id or new_correlation_id()
    token = bind_correlation_id(bound)
    try:
        yield bound
    finally:
        reset_correlation_id(token)


def redact(value: Any, _depth: int = 0) -> Any:
    """Return a copy of a mapping structure with secret-looking values removed."""
    if _depth > 8:
        return "[truncated]"
    if isinstance(value, Mapping):
        return {
            str(key): (
                REDACTED
                if str(key).lower() in REDACTED_KEYS
                else redact(item, _depth + 1)
            )
            for key, item in cast("Mapping[object, object]", value).items()
        }
    if isinstance(value, (list, tuple, set)):
        return [redact(item, _depth + 1) for item in cast("Collection[object]", value)]
    return value


class CorrelationFilter(logging.Filter):
    """Attach the active correlation id to every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, "correlation_id", None):
            record.correlation_id = current_correlation_id() or ""
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line, with redacted structured extras."""

    def __init__(self, service_name: str) -> None:
        super().__init__()
        self.service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "service": self.service_name,
            "logger": record.name,
            "message": record.getMessage(),
            "correlation_id": getattr(record, "correlation_id", "") or "",
        }
        for key, value in record.__dict__.items():
            if key in _RESERVED or key.startswith("_"):
                continue
            payload[key] = redact({key: value})[key]
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str, ensure_ascii=False)


_RESERVED = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "message",
        "module",
        "msecs",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
        "correlation_id",
    }
)


def configure_logging(service_name: str, level: str = "INFO") -> None:
    """Install the JSON handler on the root logger exactly once."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service_name))
    handler.addFilter(CorrelationFilter())

    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level.upper())


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
