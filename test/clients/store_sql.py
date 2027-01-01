"""Observe database exceptions within a test's store calls."""

import sqlite3
import sys
from contextlib import contextmanager

from sqlalchemy.exc import StatementError


class SqlErrors(dict):
    @contextmanager
    def expect(self, error_type, message):
        """A single deliberate database failure with this type and exact message."""
        previous = set(self)
        yield
        new = self.keys() - previous
        assert len(new) == 1, f"Expected one {error_type.__name__} from {message}"
        (key,) = new
        error, _ = self.pop(key)
        assert type(error) is error_type and str(error) == message


@contextmanager
def check_sql_errors():
    monitoring = sys.monitoring
    tool = 3
    errors = SqlErrors()

    def record(code, _offset, error):
        if isinstance(error, StatementError) and isinstance(error.orig, sqlite3.Error):
            error = error.orig
        if isinstance(error, (sqlite3.Error, StatementError)):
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
