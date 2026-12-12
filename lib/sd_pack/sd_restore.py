"""`sd restore` — what a restored database owes before it may be used again.

A restored database is a record, not a permission. The snapshot is a moment
in the past: work was dispatched after it, money was spent after it, and a
process that simply picked the rows up would dispatch that work twice and
spend against a cap that has already been paid. So the restore lands as an
unresolved `restore` row, and while it is unresolved the runner dispatches
nothing and the palette runs nothing, with Today saying so first.

`sd restore resume` clears it: the operator's word that the reconciliation
is done. It refuses while a checkout holds a piece file the restored store
has no row for. It names what was blocked and what was frozen, resolves the
row, and dispatch resumes.

`sd_db` is imported inside the handlers, not at module import. The library is
the pack checkout's own `lib/` (sd:3280). Where it will not import, `sd` must
keep working for every other verb and refuse this one with the reason.
"""

from __future__ import annotations

import argparse

#: Why the verb cannot run yet, when it cannot.
NOT_INSTALLED = (
    "sd_db is not installed in this virtualenv. `sd restore` reads the "
    "database directly; run the pack's bin/ from its checkout, whose lib/ "
    "holds sd_db, then run this again."
)

class RestoreRefusal(Exception):
    """Something the operator must settle before dispatch resumes."""


def _library():
    """Import `sd_db`, or refuse with the remedy rather than a traceback."""
    # Through `sd_lib.import_sd_db`, which reads the checkout's own `lib/`
    # (sd:746, sd:3280). An absent library is a supported
    # state, not an edge case, and `NOT_INSTALLED` is its refusal; a
    # provisioned copy that will not import is a different fault, and the
    # helper's sentence names that copy and its error instead of sending the
    # reader to an installer that has already run.
    import sd_lib  # noqa: PLC0415 - a sibling; `bin/sd` puts `bin/` on the path

    imported = sd_lib.import_sd_db()
    if imported.module is None:
        raise RestoreRefusal(imported.problem if imported.provisioned else NOT_INSTALLED)
    return imported.module


def _open(sd_db):
    try:
        return sd_db.connect()
    except FileNotFoundError as error:
        raise RestoreRefusal(str(error)) from None


def open_restore(sd_db, connection):
    """The unresolved `restore` row, or a refusal saying there is none."""
    rows = sd_db.unresolved_state(connection, "restore")
    if not rows:
        raise RestoreRefusal(
            "no unresolved restore. Nothing is held back, and there is "
            "nothing for this command to clear."
        )
    if len(rows) > 1:
        # Two restores with the first unreconciled means a snapshot was put
        # back on top of one that was never settled. Which is authoritative
        # is not this command's call.
        raise RestoreRefusal(
            f"{len(rows)} unresolved restores, from "
            + ", ".join(str(row["key"]) for row in rows)
            + ". Resolve them in order, oldest first, or restore once more "
            "from the snapshot you mean to keep."
        )
    return rows[0]


def frozen_bills(connection) -> list[str]:
    """Bills a cap or a plan freezes until this month's spend is entered.

    Frozen because the ledger under the snapshot predates it: the cap may
    already have been paid against, and a cap reopened by an old snapshot is
    a cap that does not hold.
    """
    return [
        row["name"]
        for row in connection.execute(
            "SELECT name, cost_basis, cap_usd_month FROM bill "
            "WHERE cap_usd_month IS NOT NULL OR cost_basis IN ('plan', 'prepaid') "
            "ORDER BY name"
        )
    ]


def blocked_builds(connection) -> list[tuple[int, str]]:
    """What the restore stopped, so `resume` can name it rather than count it."""
    return [
        (row["id"], row["role"])
        for row in connection.execute(
            "SELECT id, role FROM build WHERE status = 'blocked' "
            "ORDER BY id"
        )
    ]


def resume(args: argparse.Namespace) -> int:
    """Mark the restore reconciled. Names what was held before it does."""
    del args
    sd_db = _library()
    connection = _open(sd_db)
    try:
        restore_row = open_restore(sd_db, connection)
        from sd_db import writing
        unrowed = writing.unrowed_pieces(connection)
        if unrowed:
            # sd:11977: the snapshot predates these pieces' rows; resolving
            # would leave each file outside every writing list.
            commands = []
            for entry in unrowed:
                repo, _, piece = entry.partition(": ")
                parked = f"content-parked/{piece}/index.md"
                where = f" --path {parked}" if (sd_db.paths.expand(repo) / parked).is_file() else ""
                commands.append(f"in {repo}: `sd writing register --piece {piece}{where}`")
            raise RestoreRefusal(
                f"{len(unrowed)} piece file(s) have no row in the restored "
                "store: " + ", ".join(unrowed) + ". Register each from its "
                "checkout (a file with no `status:` line needs one first): "
                + "; ".join(commands) + ". Or restore a newer snapshot, "
                "then run this again."
            )
        blocked = blocked_builds(connection)
        frozen = frozen_bills(connection)
        print(f"sd: restore of {restore_row['key']}, restored at {restore_row['timestamp']}.")
        if blocked:
            print(f"sd: {len(blocked)} build(s) stay blocked and are not requeued:")
            for identifier, role in blocked:
                print(f"sd:   build {identifier} ({role})")
        else:
            print("sd: no build was blocked by the restore.")
        if frozen:
            print(
                "sd: these bills stay frozen until this month's spend is "
                "entered on the Providers screen: " + ", ".join(frozen)
            )
        sd_db.resolve_state(connection, restore_row["id"])
        print("sd: the restore is reconciled. Dispatch resumes.")
        return 0
    finally:
        connection.close()
