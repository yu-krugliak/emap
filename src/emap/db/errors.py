"""Helpers for deciding which DB errors are worth retrying.

SQLAlchemy wraps asyncpg errors in ``DBAPIError`` so we pull the SQLSTATE off ``.orig``,
while socket errors and ``command_timeout`` come through unwrapped as ``OSError`` or
``TimeoutError``. Transient means retrying the exact same query could work later;
anything else (constraint, bad data, syntax) is permanent and gets quarantined instead.
"""

from sqlalchemy.exc import DBAPIError
from sqlalchemy.exc import InterfaceError as SAInterfaceError

# SQLSTATE prefixes: 08 = connection errors, 53 = insufficient resources.
_TRANSIENT_CLASSES = ("08", "53")
_TRANSIENT_CODES = frozenset(
    {
        "57P01",  # admin_shutdown (pg_terminate_backend, server stop)
        "57P02",  # crash_shutdown
        "57P03",  # cannot_connect_now (server starting up)
        "57014",  # query_canceled (statement_timeout)
        "40001",  # serialization_failure
        "40P01",  # deadlock_detected
    }
)


def sqlstate(exc: BaseException) -> str | None:
    orig = exc.orig if isinstance(exc, DBAPIError) else exc
    code = getattr(orig, "sqlstate", None)
    return code if isinstance(code, str) else None


def is_transient(exc: BaseException) -> bool:
    if isinstance(exc, OSError | TimeoutError):
        return True
    if isinstance(exc, DBAPIError) and (
        exc.connection_invalidated or isinstance(exc, SAInterfaceError)
    ):
        return True
    code = sqlstate(exc)
    if code is None:
        return False
    return code in _TRANSIENT_CODES or code.startswith(_TRANSIENT_CLASSES)


def describe(exc: BaseException) -> str:
    """
    Return just the exception type and SQLSTATE so we don't leak row data (like post text) in logs.
    """
    code = sqlstate(exc)
    name = type(exc.orig if isinstance(exc, DBAPIError) else exc).__name__
    return f"{name} [{code}]" if code else name
