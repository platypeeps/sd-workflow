"""`sd restore` — what a restored database owes before it may be used again.

A restored database is a record, not a permission. The snapshot is a moment
in the past: work was dispatched after it, money was spent after it, and a
process that simply picked the rows up would dispatch that work twice and
spend against a cap that has already been paid. So the restore lands as an
unresolved `restore` row, and while it is unresolved the runner dispatches
nothing and the palette runs nothing, with Today saying so first.

Two verbs clear it:

* **`sd restore reimport <repository>`** — for a repository whose source
  authority the snapshot cannot prove. A repository migrates its statuses
  from files to rows in a sitting, and the sitting writes a `verified` row
  recording the hash it found equal before it snapshots. A nightly snapshot
  taken *before* that sitting holds rehearsal rows, and the checkout's marker
  proves only that the checkout migrated, not that this snapshot holds its
  data. Such a repository stays `retiring`, every writer refuses, and
  `reimport` is what puts it right.
* **`sd restore resume`** — the operator's word that the reconciliation is
  done. It names what was blocked and what was frozen, resolves the row, and
  dispatch resumes.

`sd_db` is imported inside the handlers, not at module import. The library is
the pack checkout's own `lib/` (sd:3280). Where it will not import, `sd` must
keep working for every other verb and refuse this one with the reason.
"""

from __future__ import annotations

import argparse

#: Why the two verbs cannot run yet, when they cannot.
NOT_INSTALLED = (
    "sd_db is not installed in this virtualenv. `sd restore` reads the "
    "database directly; run the pack's bin/ from its checkout, whose lib/ "
    "holds sd_db, then run this again."
)

#: The column a repository's source authority is held in, and the word it
#: carries while its sitting is incomplete.
AUTHORITY = ("pieces_source",)
RETIRING = "retiring"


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


def unproven_repositories(connection, restore_row) -> list[tuple[str, str]]:
    """Repositories the snapshot cannot prove it holds the rows for.

    A still-retiring authority needs a successful replay. An old receipt alone
    must not bypass it; reimport switches ownership in the receipt transaction.
    """
    unproven = [
        (row["path"], column)
        for row in connection.execute("SELECT * FROM repo")
        for column in AUTHORITY if column in row.keys() and row[column] == RETIRING
    ]
    del restore_row
    return unproven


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


def reimport(args: argparse.Namespace) -> int:
    """Rebuild one repository from verified historical source evidence."""
    sd_db = _library()
    connection = _open(sd_db)
    try:
        open_restore(sd_db, connection)
        try:
            from sd_db.recovery import reimport as recover_repository
        except ImportError:
            raise RestoreRefusal("sd_db recovery support is outdated; provision the current shared library") from None
        try:
            fingerprint = getattr(args, "if_fingerprint", None)
            result = recover_repository(
                connection, args.repository,
                dry_run=getattr(args, "dry_run", False) or fingerprint is None,
                expected_fingerprint=fingerprint,
            )
        except sd_db.SdDbError as error:
            raise RestoreRefusal(str(error)) from None
        detail = ", ".join(f"{name}: {count} row(s)" for name, count in result["authorities"].items())
        verb = "would recover" if result.get("dry_run") else "recovered"
        print(f"sd: {verb} {args.repository} ({detail}).")
        print(f"sd: fingerprint {result['fingerprint']}")
        print(f"sd: {result['warning']}")
        return 0
    finally:
        connection.close()


def resume(args: argparse.Namespace) -> int:
    """Mark the restore reconciled. Names what was held before it does."""
    del args
    sd_db = _library()
    connection = _open(sd_db)
    try:
        restore_row = open_restore(sd_db, connection)
        unproven = unproven_repositories(connection, restore_row)
        if unproven:
            detail = ", ".join(f"{path} ({column})" for path, column in unproven)
            raise RestoreRefusal(
                f"{len(unproven)} repository authority/authorities are still "
                f"{RETIRING}: {detail}. Run `sd restore reimport <repository>` "
                f"for each, or rerun its sitting. Dispatch stays stopped until "
                f"they are settled."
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
