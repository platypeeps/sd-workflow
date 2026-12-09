"""How many stored records each old shape still holds (pack sd:12175).

Clean break (sd:11238): migration 056 rewrites the old shapes in place,
then steps 2 to 4 delete their readers. `counts` is the check both sides
read: run on a copy of the hub store before and after the migration, each
shape the migration rewrites must read 0 after. The shapes it leaves are
counted too, so a reader step knows whether its records are gone.

Read-only: every count is a `SELECT` or a file read. A table or column a
store lacks counts 0, as `repos.absolute_under_home` does.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

#: The newest row of each ship receipt key, the one `ship.read` takes.
_NEWEST_RECEIPT = (
    "FROM state AS receipt WHERE receipt.kind = 'checkpoint' AND substr(receipt.key, 1, 5) = 'ship:' "
    "AND json_valid(receipt.body) AND receipt.id = (SELECT MAX(newest.id) FROM state AS newest "
    "WHERE newest.kind = 'checkpoint' AND newest.key = receipt.key)")

#: The columns migrations added to `runner_run` after its journal format: 018's `detached_from`
#: (sd:2581) and 042's build columns (pack sd:6093). No reader fills them since sd:12176.
LATER_COLUMNS = ("detached_from", "step", "heartbeat_at", "model", "session_id",
                 "log_path", "builder_pgid", "builder_start", "review_round", "final", "doubts")

#: When sd:10008 landed (#1978): a review request stored before it binds the old aggregate shape.
SD_10008_LANDED = "2026-11-23T15:42:05+00:00"

#: (name, what migration 056 does with it, query). `rewritten` shapes must count 0 after 056.
SHAPES: tuple[tuple[str, str, str], ...] = (
    ("checkpoint body not JSON (pre-sd:3578 backup time)", "rewritten",
     "SELECT COUNT(*) FROM state WHERE kind = 'checkpoint' AND body IS NOT NULL AND NOT json_valid(body)"),
    ("ship receipt with no closing set (pre-sd:3704)", "rewritten",
     "SELECT COUNT(*) " + _NEWEST_RECEIPT
     + " AND json_extract(receipt.body, '$.item') IS NOT NULL AND json_extract(receipt.body, '$.title') IS NOT NULL"
       " AND json_type(receipt.body, '$.closing') IS NULL AND json_type(receipt.body, '$.pending.closing') IS NULL"),
    ("cost reservation with no call id", "rewritten",
     "SELECT COUNT(*) FROM cost WHERE call_id IS NULL AND source IN ('reserved', 'sending')"),
    ("unmerged ship receipt bound before manifest schema 2", "counted",
     "SELECT COUNT(*) " + _NEWEST_RECEIPT
     + " AND json_extract(receipt.body, '$.phase') IS NOT 'merged'"
       " AND json_extract(receipt.body, '$.binding') IS NOT NULL"
       " AND json_extract(receipt.body, '$.binding_manifest.schema') IS NOT 2"),
    ("unmerged ship receipt with a Copilot pass before its repository key (sd:1328)", "counted",
     "SELECT COUNT(*) " + _NEWEST_RECEIPT
     + " AND json_extract(receipt.body, '$.phase') IS NOT 'merged' AND EXISTS (SELECT 1 FROM"
       " json_each(receipt.body, '$.passes') AS pass"
       " WHERE json_type(pass.value, '$.report.remote_reviews.copilot') = 'object'"
       " AND json_type(pass.value, '$.report.remote_reviews.copilot.repository') IS NULL)"),
    ("unmerged ship receipt with a review request from before sd:10008", "counted",
     "SELECT COUNT(*) " + _NEWEST_RECEIPT
     + " AND json_extract(receipt.body, '$.phase') IS NOT 'merged'"
       f" AND receipt.timestamp < '{SD_10008_LANDED}' AND EXISTS (SELECT 1 FROM"
       " json_each(receipt.body, '$.passes') AS pass"
       " WHERE json_extract(pass.value, '$.review_request.verify') IS NOT NULL"
       " OR json_extract(pass.value, '$.review_request.resume') IS NOT NULL)"),
)


def _count(connection: sqlite3.Connection, query: str) -> int:
    try:
        return int(connection.execute(query).fetchone()[0])
    except sqlite3.OperationalError:
        return 0


def counts(connection: sqlite3.Connection, database: Path | None = None) -> list[tuple[str, str, int]]:
    """(shape, what 056 does, rows left) for each shape, in `SHAPES` order, then the key
    columns absolute under this home (pre-014) and, with `database`, the runner journal
    records beside it that predate 014, 018 or 042. Those two the migration cannot reach:
    the first needs `$HOME`, the second is files; both are counted for steps 2 to 4."""
    from .repos import absolute_under_home

    found = [(name, action, _count(connection, query)) for name, action, query in SHAPES]
    found.append(("key column absolute under this home (pre-014)", "counted",
                  sum(absolute_under_home(connection).values())))
    if database is not None:
        found.append(("runner journal record before 014, 018 or 042", "counted", journal_records(database)))
    return found


def journal_records(database: Path) -> int:
    """Runner journal files beside `database` whose record lacks a column 018 or 042 added,
    or names its repository by an absolute path under this home (pre-014). A file that does
    not read counts too: no reader can say it is current."""
    from . import paths
    from .runner_journal import directory

    root = directory(Path(database))
    if not root.is_dir():
        return 0
    old = 0
    for path in sorted(root.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))["record"]
            repo = record.get("repo")
            stale = (any(name not in record for name in LATER_COLUMNS)
                     or (isinstance(repo, str) and repo.startswith("/") and paths.home_relative(repo) != repo))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            stale = True
        old += stale
    return old
