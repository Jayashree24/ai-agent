from __future__ import annotations

import logging
import sys
import uuid
from typing import Any

import structlog


def setup_logging(level: str = "INFO") -> None:
    """Configure structured JSON logging for full traceability."""
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, level.upper(), logging.INFO)
        ),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(file=sys.stdout),
        cache_logger_on_first_use=True,
    )


def get_logger(**initial_context: Any) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(**initial_context)


def new_correlation_id() -> str:
    return uuid.uuid4().hex[:12]
