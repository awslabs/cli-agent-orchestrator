"""Observe database exceptions within a test's store calls."""

import sqlite3
import sys
import threading
from contextlib import contextmanager

from sqlalchemy.exc import StatementError

_MONITORING = getattr(sys, "monitoring", None)
SQL_MONITORING_AVAILABLE = _MONITORING is not None


class SqlErrors(dict):
    @contextmanager
    def expect(self, error_type, message):
        """A single deliberate database failure with this type and exact message."""
        if not SQL_MONITORING_AVAILABLE:
            yield
            return
        previous = set(self)
        yield
        new = self.keys() - previous
        assert len(new) == 1, f"Expected one {error_type.__name__} from {message}"
        (key,) = new
        error, _ = self.pop(key)
        assert type(error) is error_type and str(error) == message


@contextmanager
def check_sql_errors():
    """Check one scope at a time. Existing background threads can belong to prior tests."""
    errors = SqlErrors()
    monitoring = _MONITORING
    if monitoring is None:
        yield errors
        return
    tool = 3
    existing_workers = set(threading.enumerate()) - {threading.current_thread()}

    def record(code, _offset, error):
        if isinstance(error, StatementError) and isinstance(error.orig, sqlite3.Error):
            error = error.orig
        if (
            isinstance(error, (sqlite3.Error, StatementError))
            and threading.current_thread() not in existing_workers
        ):
            errors.setdefault(id(error), (error, code.co_name))

    monitoring.use_tool_id(tool, "store SQL errors")
    monitoring.register_callback(tool, monitoring.events.RAISE, record)
    monitoring.set_events(tool, monitoring.events.RAISE)
    try:
        yield errors
    finally:
        monitoring.set_events(tool, 0)
        monitoring.register_callback(tool, monitoring.events.RAISE, None)
        monitoring.free_tool_id(tool)
    assert not errors, "Hidden SQL error: " + ", ".join(
        f"{type(error).__name__} in {origin}" for error, origin in errors.values()
    )
