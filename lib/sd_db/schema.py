"""The schema: its version, its tables, and the migration files.

Migrations are numbered files applied by one explicit command. Opening the
database applies nothing -- an upgrade that happens because a process started
is an upgrade nobody chose, under processes still running against the old
shape.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

SCHEMA_DIR = Path(__file__).resolve().parent / "schema"

#: The version this build of the library was written against. Bumped in the
#: same commit that adds a migration file, and nowhere else.
SCHEMA_VERSION = 67

#: The storage tables. `report` is an `item.kind`
#: value. The tuple is the document requirement 1 points at: a record kind
#: with no home is added here, in review, before anything writes it.
TABLES = (
    "repo",
    "item",
    "note",
    "shadow",
    "build",
    "skill_use",
    "cost",
    "provider",
    "bill",
    "state",
    "publication_claim",
    "runner_run",
    "runner_lease",
    "repo_protection",
    "judgment",
    "request_outcome",
    "vote",
    "home_asset",
    "message",
)

#: The version the baseline file builds (`050_baseline.sql`, sd:11243): 001 to
#: 050 squashed into one. A store below it is refused, by `migrate` and by a
#: restore: an older pack brings one to it first.
BASELINE = 50

#: What a store or a snapshot below `BASELINE` is told.
BELOW_BASELINE = ("is at schema version {version}, below this library's baseline {baseline}; "
                  "restore a backup taken after 2026-11-22 (schema 50 or later) or run an "
                  "older pack to bring it to 50 first")

#: The version is `PRAGMA user_version`, not a bookkeeping table.
VERSION_PRAGMA = "user_version"

MIGRATION_NAME = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")


def migrations() -> list[tuple[int, Path]]:
    """Every migration file, as `(version, path)`, in order: the baseline,
    numbered `BASELINE`, then one file per version after it.

    A gap or a duplicate is a refusal and not a warning: applying 51 and 53
    leaves a database whose `user_version` claims a shape it does not have.
    """
    found: dict[int, Path] = {}
    for path in sorted(SCHEMA_DIR.glob("*.sql")):
        match = MIGRATION_NAME.match(path.name)
        if match is None:
            raise ValueError(
                f"{path.name} is not a migration file name; expected "
                f"NNN_lower_snake.sql"
            )
        version = int(match.group(1))
        if version in found:
            raise ValueError(f"two migrations numbered {version:03d}")
        found[version] = path
    ordered = sorted(found.items())
    if ordered and (ordered[0][0], ordered[0][1].name) != (BASELINE, f"{BASELINE:03d}_baseline.sql"):
        raise ValueError(f"the first migration is {ordered[0][1].name}; expected {BASELINE:03d}_baseline.sql")
    for expected, (version, path) in enumerate(ordered, start=BASELINE):
        if version != expected:
            raise ValueError(
                f"migration {version:03d} ({path.name}) is out of sequence; "
                f"expected {expected:03d}"
            )
    if ordered and ordered[-1][0] != SCHEMA_VERSION:
        raise ValueError(
            f"the last migration is {ordered[-1][0]:03d} but SCHEMA_VERSION "
            f"is {SCHEMA_VERSION}; they are bumped together"
        )
    return ordered


#: The stored values a migration renamed: `(version, table, column, {old: new})`.
#: A read of a store below `version` shows each old value as the new one
#: (`database.current_names`), so a reader written for one word misses no row.
VALUE_RENAMES = ((56, "note", "kind", {"followup": "action"}),)


def renamed_values(after: int = 0) -> dict[str, dict[str, dict[str, str]]]:
    """`{table: {column: {old value: new}}}` for the value renames newer than `after`."""
    found: dict[str, dict[str, dict[str, str]]] = {}
    for version, table, column, values in VALUE_RENAMES:
        if version > after:
            found.setdefault(table, {}).setdefault(column, {}).update(values)
    return found


#: A migration's rename statement, alone on its line: a commented reverse
#: (`--   ALTER ...`) does not match, so only the forward rename counts.
RENAMED = re.compile(r"ALTER TABLE (\w+) RENAME (?:COLUMN (\w+) )?TO (\w+);")


#: A migration's drop of a table, alone on its line, as `renames` reads a rename.
DROPPED = re.compile(r"DROP TABLE (\w+);")


@lru_cache(maxsize=None)
def dropped(after: int = 0) -> frozenset[str]:
    """The storage tables the migrations newer than `after` dropped (sd:13637).

    A store or a snapshot below that version still holds one, and its backup
    manifest counts it, so `backup._counts` counts it while it is there and a
    restore's upgrade does not compare it. A migration's scratch table
    (`migration_NNN_guard`) and a table a rebuild swaps back in are left out.
    """
    found: set[str] = set()
    for version, path in migrations():
        if version > after:
            found.update(match[1] for line in path.read_text(encoding="utf-8").splitlines()
                         if (match := DROPPED.fullmatch(line.strip())))
    return frozenset(name for name in found if name not in TABLES and not name.startswith("migration_"))


@lru_cache(maxsize=None)
def renames(after: int = 0) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """What the migrations newer than `after` renamed: `{old table: new}` and
    `{table: {old column: new}}`, each table by its newest name.

    The migration files are the one place a retired name is written (pack
    sd:11274), so a reader of data saved under an older name (a store not yet
    migrated, a runner journal file) reads the names from here. Cached: the
    files do not change under a running process; callers must not mutate it.
    """
    tables: dict[str, str] = {}
    columns: dict[str, dict[str, str]] = {}
    for version, path in migrations():
        if version <= after:
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            found = RENAMED.fullmatch(line.strip())
            if not found:
                continue
            table, column, new = found.groups()
            if column is None:
                tables = {old: (new if now == table else now) for old, now in tables.items()}
                tables[table] = new
                if table in columns:
                    columns[new] = columns.pop(table)
            else:
                renamed = columns.setdefault(table, {})
                renamed.update({old: new for old, now in renamed.items() if now == column})
                renamed[column] = new
    return tables, columns
