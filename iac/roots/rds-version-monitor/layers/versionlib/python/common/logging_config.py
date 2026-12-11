"""
Date: August 29, 2026
Summary: Shared structured (JSON) logging setup for all Lambdas.
    Emits timestamp, level, message, and a correlation id (cycle/execution id).
    Never logs secrets or PII. Log level is read from the LOG_LEVEL env var.
Inputs: LOG_LEVEL env var; optional correlation id.
Outputs: A configured logging.Logger.
"""

import json
import logging
import os
from datetime import datetime, timezone


class _JsonFormatter(logging.Formatter):
    """Formats log records as single-line JSON with a correlation id."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "correlation_id": getattr(record, "correlation_id", None),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload)


def get_logger(name: str, correlation_id: str | None = None) -> logging.LoggerAdapter:
    """
    Summary: Return a JSON logger bound to an optional correlation id.
    Args: name - logger name; correlation_id - cycle/execution identifier.
    Inputs: name, correlation_id.
    Returns: A logging.LoggerAdapter injecting correlation_id into records.
    Functions: None.
    Exceptions: None.
    """
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(_JsonFormatter())
        logger.addHandler(handler)
    logger.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
    logger.propagate = False
    return logging.LoggerAdapter(logger, {"correlation_id": correlation_id})
