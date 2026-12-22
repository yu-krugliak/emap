"""Shared exit codes and config error formatting for the `emap` CLI commands."""

from __future__ import annotations

import sys
from collections.abc import Callable

from pydantic import ValidationError

EXIT_OK = 0
EXIT_PROBLEMS = 1
EXIT_CONFIG = 2


def print_config_error(exc: ValidationError, heading: str) -> None:
    # Don't print pydantic's default error text since it dumps raw input values (including secrets).
    print(f"error: {heading}, {exc.title}:", file=sys.stderr)
    for err in exc.errors(include_url=False, include_input=False, include_context=False):
        field = ".".join(map(str, err["loc"])) or "(settings)"
        print(f"  {field}: {err['msg']}", file=sys.stderr)


def load_or_report[T](factory: Callable[[], T], heading: str) -> T | None:
    """Run ``factory()``, or print the config error and return None if validation fails."""
    try:
        return factory()
    except ValidationError as exc:
        print_config_error(exc, heading)
        return None
