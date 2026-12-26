"""Helpers other screens import, left from Operations, whose areas moved (pack sd:7517) and whose
addresses were removed (sd:11307)."""

import contextlib
import signal


def _signal_name(number):
    """`SIGTERM (15)` when Python knows the number, the bare number otherwise."""
    try:
        return f"{signal.Signals(number).name} ({number})"
    except ValueError:
        return str(number)


@contextlib.contextmanager
def one_snapshot(connection):
    """One deferred read transaction around a page's reads, so they compare one snapshot of the store.

    Tasks, Places, HOA and Reports read through it. Deferred: the connection is read-only and `isolation_level=None`,
    and WAL keeps a reader's snapshot from its first read to its COMMIT. Inside a caller's transaction it adds none.
    """
    if connection.in_transaction:
        yield
        return
    connection.execute("BEGIN")
    try:
        yield
    finally:
        connection.execute("COMMIT")


#: The names plugins imported before each had a public one (sd:15864): an installed plugin still imports them.
_one_snapshot = one_snapshot
