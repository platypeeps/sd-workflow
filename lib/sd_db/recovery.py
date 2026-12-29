"""What a restore freezes before the restored store may run anything."""

from __future__ import annotations

import sqlite3

from .database import transaction
from .writes import add_note, now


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


def release_leases(connection: sqlite3.Connection) -> list[str]:
    """Release every open runner lease and note each run abandoned at promotion (sd:4011).

    A lease names a supervisor pid on the hub that took the snapshot; a pid
    check on this machine could match an unrelated process. The run rows stay
    as they are, so they still agree with the runner journal restored beside them.
    """
    with transaction(connection):
        # A build run's lease stays: `build.abandon` ended the run, and a
        # reap releases it once its process groups read gone (pack sd:6093).
        rows = list(connection.execute(
            "SELECT lease.run, build.item FROM runner_lease lease "
            "LEFT JOIN runner_run run ON run.id = lease.run LEFT JOIN build ON build.id = run.build "
            "WHERE lease.released_at IS NULL AND build.scope IS NOT 'build' ORDER BY lease.run"))
        connection.executemany("UPDATE runner_lease SET released_at = ? WHERE run = ? AND released_at IS NULL",
                               [(now(), row["run"]) for row in rows])
        for row in rows:
            if row["item"] is not None:
                add_note(connection, row["item"], "comment",
                         f"Runner run {row['run']} abandoned at promotion; its lease is released")
    return [row["run"] for row in rows]
