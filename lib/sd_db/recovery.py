"""What a restore freezes before the restored store may run anything."""

from __future__ import annotations

import sqlite3

from .database import transaction


def prepare_restore(connection: sqlite3.Connection) -> None:
    """Freeze work that an old snapshot must never dispatch a second time.

    The restore row stays unresolved until `sd restore resume`, which also
    refuses while a checkout holds a piece file with no row (sd:11977).
    """
    from .build import abandon

    with transaction(connection):
        # A build run's pids belong to the store, or the machine, before this
        # one: end it unretried, so no reap signals or reruns it.
        abandon(connection, "abandoned at restore")
        connection.execute("UPDATE build SET status='blocked' WHERE status IN ('queued','running')")
