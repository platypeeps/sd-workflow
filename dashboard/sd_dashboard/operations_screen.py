"""The helpers other screens import from the retired Operations screen (pack sd:7517).

Every Operations area moved to the page that holds its subject; `/operations` answers 404 (sd:11236).
"""

import contextlib
import signal

from sd_db import operations

from .controls import form
from .markup import tag


def assignment_cancel(connection, identity: int):
    """`sd assignments cancel` as a form, where `operations.cancel_assignment` takes it; else nothing.

    The runner's cancel went with the runner (sd:3041); this one ends a queued row with no process to stop.
    """
    from sd_db import build

    state = operations.assignment_state(connection, identity)
    if not state["capabilities"]["cancel"]["allowed"]:
        return ""
    # The form posts with no confirm, so it says what else the press ends: a blocked build lead's cancel takes
    # its blocked members (sd:11049). The revision holds them, so the press ends no other rows than these.
    members = (build.blocked_members(connection, identity)
               if state["scope"] == build.SCOPE and state["status"] == "blocked" else [])
    named = ", ".join(f"assignment {ident} (sd:{item})" for ident, item in members)
    also = [tag("p", f"Also cancels its {len(members)} blocked member{'' if len(members) == 1 else 's'}: {named}.")
            ] if members else []
    return form(f"/api/assignments/{identity}/cancel", *also, label="Cancel assignment",
                command=f"sd assignments cancel {identity}", revision=state["revision"], compact=True)


def _signal_name(number):
    """`SIGTERM (15)` when Python knows the number, the bare number otherwise."""
    try:
        return f"{signal.Signals(number).name} ({number})"
    except ValueError:
        return str(number)


@contextlib.contextmanager
def _one_snapshot(connection):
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
