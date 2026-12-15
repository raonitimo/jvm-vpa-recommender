# SPDX-License-Identifier: AGPL-3.0-or-later
"""Structured JSON-lines logging.

Every record becomes one JSON object per line on stdout with the core keys
``ts`` (UTC, ISO-8601), ``level``, ``logger`` and ``event`` plus any structured
fields passed through :func:`log_event`. Exceptions are serialized under ``exc``.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime

_CORE_KEYS = ("ts", "level", "logger", "event")
_FIELDS_ATTR = "structured_fields"
_HANDLER_MARK = "_jvm_vpa_json_handler"


class JsonFormatter(logging.Formatter):
    """Format log records as single-line JSON objects."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {}
        # Core keys always win over user supplied fields of the same name.
        payload.update(getattr(record, _FIELDS_ATTR, None) or {})
        payload["ts"] = datetime.fromtimestamp(record.created, UTC).isoformat()
        payload["level"] = record.levelname
        payload["logger"] = record.name
        payload["event"] = record.getMessage()
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        ordered = {k: payload[k] for k in _CORE_KEYS} | {
            k: v for k, v in payload.items() if k not in _CORE_KEYS
        }
        return json.dumps(ordered, default=repr)


def _parse_level(level: int | str) -> int:
    if isinstance(level, int):
        return level
    value = logging.getLevelName(level.strip().upper())
    if not isinstance(value, int):
        raise ValueError(f"invalid log level: {level!r}")
    return value


def configure_logging(level: str) -> None:
    """Route all logging to stdout as JSON lines. Safe to call repeatedly."""
    numeric = _parse_level(level)
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, _HANDLER_MARK, False):
            root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    setattr(handler, _HANDLER_MARK, True)
    root.addHandler(handler)
    root.setLevel(numeric)


def log_event(logger: logging.Logger, level: int | str, event: str, /, **fields: object) -> None:
    """Log ``event`` with structured ``fields`` (any extra key/value pairs)."""
    logger.log(_parse_level(level), event, extra={_FIELDS_ATTR: fields})
