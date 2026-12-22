"""Structured logging setup: one JSON object per line on stderr, or plain text for local dev.

Emits ``ts`` (UTC, ms), ``level``, ``logger``, ``msg``, anything passed in ``extra={...}``,
and ``exc`` for tracebacks. Never log post text or secrets, only IDs, counts, error types,
and SQLSTATEs (tests check the listener's logs to make sure fixture text never leaks).
"""

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

from emap.observability.settings import ObservabilitySettings

_TEXT_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
# Standard LogRecord attributes; anything outside this set came from `extra=`.
_RESERVED = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
    "message",
    "asctime",
    "taskName",
}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _RESERVED and not key.startswith("_"):
                out[key] = value
        if record.exc_info:
            out["exc"] = self.formatException(record.exc_info)
        return json.dumps(out, ensure_ascii=False, default=str)


def configure_logging(obs: ObservabilitySettings) -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        JsonFormatter() if obs.log_format == "json" else logging.Formatter(_TEXT_FORMAT)
    )
    root = logging.getLogger()
    for old in list(root.handlers):
        root.removeHandler(old)
    root.addHandler(handler)
    root.setLevel(obs.log_level)
    # Silence chatty third-party INFO logs; our own code logs structured events instead.
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
