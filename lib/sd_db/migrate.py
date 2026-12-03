"""Applying migrations, by one explicit command and never on open.

`init` and `migrate` are the same operation on a database that does not exist
yet, which is why they share this module. What they never share is a caller:
`init` is run once by hand, `migrate` is run by the operator with the
dashboard, the runner and sd-serve stopped, after a backup.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .database import connect, schema_version
from .errors import SdDbError
from .schema import BASELINE, BELOW_BASELINE, SCHEMA_VERSION, VERSION_PRAGMA, migrations

#: A migration file that opens its own transaction breaks the wrapping below.
BEGINS = re.compile(r"^\s*BEGIN\b", re.IGNORECASE | re.MULTILINE)


@dataclass
class Applied:
    """What a migration run did, so the caller can report it and a test can
    assert the second run did nothing."""

    path: Path
    before: int
    after: int
    applied: list[int]

    @property
    def changed(self) -> bool:
        return bool(self.applied)


def pending(connection: sqlite3.Connection) -> list[tuple[int, Path]]:
    """The migrations a store has not seen. An empty store (0) takes the
    baseline first; one between 1 and `BASELINE - 1` is refused, as the files
    that brought it to the baseline are gone (sd:11243)."""
    found = schema_version(connection)
    if 0 < found < BASELINE:
        raise SdDbError("the database " + BELOW_BASELINE.format(version=found, baseline=BASELINE))
    return [(version, path) for version, path in migrations() if version > found]


def migrate(path: Path | str | None = None, *, home: Path | str | None = None,
            check: Callable[[], None] | None = None) -> Applied:
    """Apply every migration the database has not seen, in order.

    Idempotent: a second run finds nothing pending and reports the same
    version with an empty list. Each file is applied inside its own
    transaction with the version bump in the same transaction, so a failure
    halfway leaves the database at the last version it fully reached rather
    than at a shape no number describes.

    `check` runs under the write lock the first migration commits in, so no
    other writer lands between it and that migration; it refuses by raising
    (`backup.unchanged_since`, sd:3507).
    """
    connection = connect(path, home=home, create=True, write=True)
    try:
        before = schema_version(connection)
        applied: list[int] = []
        for index, (version, source) in enumerate(pending(connection)):
            statements = source.read_text(encoding="utf-8")
            if BEGINS.search(statements):
                raise ValueError(
                    f"{source.name} opens its own transaction; migration files "
                    f"must not, because this function wraps them in one"
                )
            # `executescript` commits whatever is open before it runs, so an
            # outer transaction here would be closed under us and the COMMIT
            # would fail with "no transaction is active" -- observed on
            # 2026-09-06. The transaction goes inside the script instead, with
            # the version bump in it, so a failure halfway leaves the database
            # at the last version it fully reached.
            begin = "BEGIN;\n"
            if index == 0 and check is not None:
                # No implicit COMMIT before the script, so the lock held for
                # the check is the one the first migration commits under.
                connection.autocommit = True
                connection.execute("BEGIN IMMEDIATE")
                try:
                    check()
                except BaseException:
                    connection.execute("ROLLBACK")
                    raise
                begin = ""
            connection.executescript(
                f"{begin}{statements}\n"
                f"PRAGMA {VERSION_PRAGMA} = {int(version)};\nCOMMIT;"
            )
            applied.append(version)
        after = schema_version(connection)
        target = Path(connection.execute("PRAGMA database_list").fetchone()[2])
        return Applied(path=target, before=before, after=after, applied=applied)
    finally:
        connection.close()


def initialise(path: Path | str | None = None, *, home: Path | str | None = None) -> Applied:
    """Create the database and bring it to the current version.

    Separate from `migrate` only in what it means to the operator: `init` on
    a machine that has none, `migrate` on one that does. The refusal to
    create silently lives in `connect`; both of these pass `create=True`
    deliberately.
    """
    result = migrate(path, home=home)
    if result.after != SCHEMA_VERSION:
        raise AssertionError(
            f"init left the database at {result.after}, expected {SCHEMA_VERSION}"
        )
    return result
