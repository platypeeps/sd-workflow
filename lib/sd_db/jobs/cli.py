"""`sd db`'s Python half: the schema verbs, the repositories, the migrations.

The shell script is the entrypoint the repository's convention asks for; it
resolves the folder and hands the verb here. Everything that needs to know
the schema lives on this side.

`import` and `verify` are the migrations of requirement 2. The sources stay
authoritative and stay written by whatever writes them today.

`sd shadow sync` is deliberately **not** here. Verbs live in the pack; what
lives in this library is `sd_db.shadow_sync`, the function that verb calls.
"""

from __future__ import annotations

import getpass
import json
import os
import re
import shlex
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from .. import (
    channels,
    credentials,
    judgment,
    paths,
    records,
    removal,
    review,
    telemetry,
    usage,
)
from ..backup import migration_backup, unchanged_since
from ..backup import restore as restore_snapshot
from ..database import (
    HOLDERS_SUFFIX,
    connect,
    default_path,
    schema_version,
    served_by,
    tables,
)
from ..errors import SdDbError
from ..migrate import initialise, migrate
from ..repos import (
    DECLARATION_KINDS,
    DECLARATION_OFF,
    LANE_HUB,
    ConfMissing,
    absolute_under_home,
    clone_lines,
    declarations,
    issues_policy,
    item_refs,
    registered,
    repo_channels,
    row_for,
    seed_clones,
    set_channels,
    set_ci,
    set_clones,
    set_declaration,
    set_dependabot,
    set_github_issues,
    set_issues_scope,
    set_jira_project,
    set_lane_host,
    set_managed,
    set_runner_merge,
)
from ..repos import add as add_repo
from ..repos import seed as seed_repos
from ..schema import SCHEMA_VERSION
from ..shadow_sync import trackers
from ..sources import index_cache, issues, register
from ..sources import run as run_sitting
from ..sources import verify as verify_source
from ..writes import OPEN_STATE_KINDS, policy_ci, policy_merge


def _home() -> Path:
    return Path(os.environ.get("HOME", "~")).expanduser()


def command_init(_argv: list[str]) -> int:
    home = _home()
    result = initialise(home=home)
    print(f"sd-db: {result.path} at schema version {result.after}")
    if result.applied:
        print(f"sd-db: applied migration(s) {result.applied}")
    return 0


def command_migrate(_argv: list[str]) -> int:
    home = _home()
    backup = migration_backup(home)
    if backup is not None:
        print(f"sd-db: backup {backup} holds this store; migrating")
    # Again under the first migration's write lock: a write since the check above is caught.
    result = migrate(home=home, check=None if backup is None else (lambda: unchanged_since(home, backup)))
    if not result.applied:
        print(f"sd-db: already at schema version {result.after}; nothing applied")
        return 0
    print(
        f"sd-db: {result.path} {result.before} -> {result.after}, "
        f"applied {result.applied}"
    )
    return 0


def command_status(argv: list[str]) -> int:
    """`status [PATH]`: the store at PATH, a copy say, or this home's (pack sd:12175)."""
    if len(argv) > 1 or (argv and argv[0].startswith("-")):
        print("usage: sd db status [PATH]", file=sys.stderr)
        return 1
    home = _home()
    path = Path(argv[0]) if argv else default_path(home)
    if not path.exists():
        print(f"sd-db: no database at {path}; run `bin/sd db init`")
        return 1
    # Read-only, so a database awaiting a migration still answers.
    connection = connect(path, write=False)
    try:
        found = schema_version(connection)
        print(f"sd-db: {path}")
        print(f"sd-db: schema version {found}, this library is built for {SCHEMA_VERSION}")
        print(f"sd-db: {len(tables(connection))} table(s)")
        # sd:3472: the store grew to 1.7 GB, half of it free pages, and nothing said so.
        # Over the wire neither read answers: the file is on the hub, and it serves no such PRAGMA (sd:16204).
        hub = served_by(connection)
        if hub is not None:
            print(f"sd-db: disk size and free pages are read on the hub only ({hub})")
        else:
            pages = connection.execute("PRAGMA freelist_count").fetchone()[0]
            free = pages * connection.execute("PRAGMA page_size").fetchone()[0]
            print(f"sd-db: {path.stat().st_size:,} bytes on disk; {pages} free page(s), {free:,} bytes, "
                  "that only VACUUM returns")
        from ..serve import LOCK_SUFFIX, TOKEN_SUFFIX
        owned = {path.name + suffix for suffix in
                 ("", "-wal", "-shm", "-journal", HOLDERS_SUFFIX, LOCK_SUFFIX, TOKEN_SUFFIX)}
        for stray in sorted(path.parent.glob(path.name + "*")):
            if stray.name not in owned and stray.is_file():
                print(f"sd-db: {stray.name} beside the store is not the store's ({stray.stat().st_size:,} bytes)")
        # One line per kind: the hub holds tens of thousands of checkpoint
        # and heartbeat rows, and their NULL resolved_at is not open (sd:2849).
        marks = ", ".join("?" * len(OPEN_STATE_KINDS))
        for row in connection.execute(
            f"SELECT kind, COUNT(*) AS rows FROM state WHERE resolved_at IS NULL "
            f"AND kind NOT IN ({marks}) GROUP BY kind ORDER BY kind", OPEN_STATE_KINDS
        ):
            print(f"sd-db: {row['rows']} {row['kind']} row(s) without resolved_at (a log; not open work)")
        for row in connection.execute(
            f"SELECT kind, key, timestamp FROM state WHERE resolved_at IS NULL "
            f"AND kind IN ({marks}) ORDER BY timestamp", OPEN_STATE_KINDS
        ):
            print(f"sd-db: unresolved {row['kind']} {row['key'] or ''} at {row['timestamp']}")
        # sd:1439: the key columns hold `~/` for a path under this home.
        counts = absolute_under_home(connection)
        print(f"sd-db: {sum(counts.values())} key value(s) absolute under this home")
        for name, count in counts.items():
            if count:
                print(f"sd-db:   {name}: {count}")
        # Clean break (sd:11238): each old shape's rows left; migration 056 rewrites the first three.
        from ..old_shapes import counts as old_counts
        for name, action, count in old_counts(connection, path if argv else None):
            print(f"sd-db: old shape, {action}: {count} {name}")
    finally:
        connection.close()
    return 0


def command_fence(argv: list[str]) -> int:
    """`fence`: whether this machine holds the hub role (hub failover, D5).

    The check `serve`, the lane host and the writes that leave the hub run.
    Exit 0 for `holder` and `off` (no `sd.hub_name`); `elsewhere` and
    `unknown` exit 1, and a caller refuses on either.
    """
    if argv:
        print("sd-db fence: takes no arguments", file=sys.stderr)
        return 1
    from ..hub import role_at, satellite_role
    found = satellite_role(_home()) or role_at(default_path(_home()))
    print(f"sd-db: fence: {found.state}: {found.reason}")
    return 1 if found.refuses else 0


def command_restore(argv: list[str]) -> int:
    """`restore DIR`, or `restore --newest ROOT...`: the newest verified snapshot under the roots (sd:4011)."""
    if argv[:1] == ["--newest"]:
        if len(argv) < 2:
            print("sd-db restore: --newest needs at least one root", file=sys.stderr)
            return 1
        from ..backup import restore_newest
        newest = restore_newest(argv[1:], home=_home(), report=lambda line: print(f"sd-db: {line}"))
        print(f"sd-db: restored {newest.snapshot} (checkpoint {newest.taken_at.isoformat()}) to {newest.target}")
        if newest.released:
            print(f"sd-db: released {len(newest.released)} lease(s) abandoned at promotion: {', '.join(newest.released)}")
        print("sd-db: the restore is unreconciled; `sd restore resume` clears it")
        return 0
    if not argv:
        print("sd-db restore: needs a dated directory, or --newest ROOT...", file=sys.stderr)
        return 1
    target = restore_snapshot(argv[0], home=_home())
    print(f"sd-db: restored {argv[0]} to {target}")
    print("sd-db: the restore is unreconciled; `sd restore resume` clears it")
    return 0



def command_usage(argv: list[str]) -> int:
    """`usage [--month YYYY-MM] [--json]`: the month, after the orphan sweep.

    The sweep is the one write, so the connection is a writer; `--json`
    prints `usage.json_text` and nothing else, and what the sweep did goes
    to stderr, so the JSON is the screen's bytes on the same store.
    """
    month, as_json = None, False
    rest = list(argv)
    while rest:
        flag = rest.pop(0)
        if flag == "--json":
            as_json = True
        elif flag == "--month" and rest:
            month = rest.pop(0)
        else:
            print("sd-db usage: takes --month YYYY-MM and --json", file=sys.stderr)
            return 1
    connection = _open_for_write()
    try:
        found, released = usage.report(connection, month=month)
    finally:
        connection.close()
    if released.deleted or released.bound:
        print(f"sd-db usage: released {len(released.deleted)} reserved row(s) and bound "
              f"{len(released.bound)} sending row(s) of dead owners", file=sys.stderr)
    sys.stdout.write(usage.json_text(found) if as_json else usage.text(found))
    return 0


def command_telemetry(argv: list[str]) -> int:
    """`telemetry report [--month YYYY-MM] [--out FILE]`: the monthly lane report draft (pack sd:6947)."""
    if argv[:1] != ["report"]:
        print("sd-db telemetry: expected report [--month YYYY-MM] [--out FILE]", file=sys.stderr)
        return 1
    return _telemetry_report(argv[1:])


def _telemetry_report(rest: list[str]) -> int:
    """The month's report, last month by default, to `--out` (its folder made) or stdout."""
    options = dict(zip(rest[::2], rest[1::2], strict=False))
    month = options.get("--month") or telemetry.last_month()
    if len(rest) % 2 or set(options) - {"--month", "--out"} or not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", month):
        print("sd-db telemetry report: takes --month YYYY-MM and --out FILE", file=sys.stderr)
        return 1
    connection = _open_for_read()
    try:
        text = telemetry.month_report(connection, month)
    finally:
        connection.close()
    if "--out" not in options:
        sys.stdout.write(text)
        return 0
    out = Path(options["--out"])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text)
    print(f"sd-db telemetry: wrote the {month} lane report to {out}")
    return 0


def command_credentials(argv: list[str]) -> int:
    """`credentials`: probe credential presence and expiry and record the
    heartbeat Health reads (sd:2203). One line per probe; never a value."""
    if argv:
        print("sd-db credentials: takes no arguments", file=sys.stderr)
        return 1
    connection = _open_for_write()
    try:
        body = credentials.check(connection, env=os.environ)
    finally:
        connection.close()
    for probe in body["probes"]:
        print(credentials.describe(probe))
    if "aws" in body:
        print(f"aws: {len(body['aws']['resources'])} running resources, {len(body['aws']['errors'])} reads failed")
    return 0


RECORDS_USAGE = "sd-db records: expected documents [--book ID ...] [--apply PLAN], or documents --undo ID ..."


def command_records(argv: list[str]) -> int:
    """`records documents` moves learning rows to their Documents view (pack sd:6262): see `command_documents`.

    The vault's base pages are gone: rows are the only home (sd:11254).
    """
    if argv and argv[0] == "documents":
        return command_documents(argv[1:])
    print(RECORDS_USAGE, file=sys.stderr)
    return 1


def _documents_args(argv: list[str]) -> tuple[list[int], str | None, list[int]] | None:
    """`--book ID` (repeated), `--apply PLAN` and `--undo ID ...`, or None for anything else."""
    books: list[int] = []
    plan: str | None = None
    undo: list[int] | None = None
    rest = list(argv)
    try:
        while rest:
            word = rest.pop(0)
            if word == "--book" and rest:
                books.append(int(rest.pop(0)))
            elif word == "--apply" and rest and plan is None:
                plan = rest.pop(0)
            elif word == "--undo" and rest and undo is None:
                undo = [int(item) for item in rest]
                rest = []
            else:
                return None
    except ValueError:
        return None
    if undo is not None and (books or plan is not None):
        return None
    return books, plan, undo or []


def command_documents(argv: list[str]) -> int:
    """`records documents [--book ID ...] [--apply PLAN]`, `records documents --undo ID ...` (pack sd:6262).

    With no `--apply` it is the dry run: it opens the database read-only, prints
    each row it would move and the plan digest, and moves nothing. `--apply`
    with that digest and the same `--book` list moves exactly that list, or
    nothing when the list changed. `--undo` moves the rows named back to Tasks.
    """
    parsed = _documents_args(argv)
    if parsed is None:
        print(RECORDS_USAGE, file=sys.stderr)
        return 1
    books, plan, undo = parsed
    try:
        if undo:
            connection = _open_for_write()
            try:
                returned = records.return_documents(connection, undo, who=getpass.getuser())
            finally:
                connection.close()
            print(f"sd-db: records documents: moved {len(returned)} row(s) back to Tasks: "
                  + ", ".join(f"sd:{item}" for item in returned))
            return 0
        connection = _open_for_read() if plan is None else _open_for_write()
        try:
            found = (records.plan_documents(connection, books=books) if plan is None
                     else records.move_documents(connection, books=books, plan=plan, who=getpass.getuser()))
        finally:
            connection.close()
    except records.RecordRefused as error:
        print(f"sd-db: records documents: {error}", file=sys.stderr)
        return 1
    for move in found.moves:
        print(f"move  {move.view:<6}  sd:{move.id}  {move.title}")
    for item, view, title in found.moved:
        print(f"already  {view:<6}  sd:{item}  {title}")
    for item, kind, title in found.candidates:
        print(f"not on the list  {kind}  sd:{item}  {title}  (--book {item} moves it)")
    for item, title in found.skipped:
        print(f"skip  not a learning row  sd:{item}  {title}")
    counts = {view: sum(1 for move in found.moves if move.view == view) for view in ("videos", "books")}
    summary = f"{len(found.moves)} to move ({counts['videos']} videos, {counts['books']} books); plan {found.digest}"
    if plan is None:
        again = " ".join(f"--book {item}" for item in dict.fromkeys(books))
        print(f"sd-db: records documents: dry run, nothing moved. {summary}")
        print(f"sd-db: apply with: sd db records documents {again + ' ' if again else ''}--apply {found.digest}")
    else:
        print(f"sd-db: records documents: moved {len(found.moves)} row(s). {summary}")
    return 0


def command_judgments(argv: list[str]) -> int:
    """`judgments [--since STAMP] [--until STAMP] [--json]`: the per-stage
    comparison of calls, cost, latency, fallbacks and overrides.

    A read and nothing else, so the connection is a reader: a machine halfway
    through an upgrade can still be asked what its callers spent. The bounds
    are compared as text against the one timestamp shape, so `--since 2026-09`
    is a month and `--since 2026-09-20` is a day.
    """
    if argv and argv[0] == "label":
        return _judgments_label(argv[1:])
    if argv and argv[0] == "unlabelled":
        return _judgments_unlabelled(argv[1:])
    if argv and argv[0] == "compare":
        return _judgments_compare(argv[1:])
    since, until, as_json = None, None, False
    rest = list(argv)
    while rest:
        flag = rest.pop(0)
        if flag == "--json":
            as_json = True
        elif flag == "--since" and rest:
            since = rest.pop(0)
        elif flag == "--until" and rest:
            until = rest.pop(0)
        else:
            print("sd-db judgments: takes --since STAMP, --until STAMP and --json, "
                  "or `label`, `unlabelled` or `compare`", file=sys.stderr)
            return 1
    connection = _open_for_read()
    try:
        rows = judgment.by_stage(connection, since=since, until=until)
    finally:
        connection.close()
    sys.stdout.write(judgment.json_text(rows) if as_json else judgment.text(rows))
    return 0


def _judgments_compare(argv: list[str]) -> int:
    """`judgments compare [--stage NAME] [--since STAMP] [--until STAMP] [--json]`.

    The comparison arms of sd:2366 against the Jev row of the same pair:
    calls, latency percentiles, tokens, cost, agreement, and accuracy and
    Brier on labelled pairs. A read only.
    """
    options: dict[str, str | None] = {"stage": None, "since": None, "until": None}
    as_json = False
    rest = list(argv)
    while rest:
        flag = rest.pop(0)
        if flag == "--json":
            as_json = True
        elif flag in ("--stage", "--since", "--until") and rest:
            options[flag[2:]] = rest.pop(0)
        else:
            print("sd-db judgments compare: takes --stage NAME, --since STAMP, "
                  "--until STAMP and --json", file=sys.stderr)
            return 1
    connection = _open_for_read()
    try:
        report = judgment.compare(connection, **options)
    finally:
        connection.close()
    sys.stdout.write(judgment.compare_json(report) if as_json
                     else judgment.compare_text(report))
    return 0


def _judgments_label(argv: list[str]) -> int:
    """`judgments label --row N --override NUMBER --source NAME [--replace]`.

    The one write path for a label, so a labeller never opens the database
    itself. The ledger refuses a row that does not exist, an override that is
    not a number, a source that is not an identifier, and a different label
    over an existing one without `--replace`; each refusal exits 1 naming it.
    """
    usage_line = ("sd-db judgments label: takes --row N --override NUMBER "
                  "--source NAME [--replace]")
    options: dict[str, str] = {}
    replace = False
    rest = list(argv)
    while rest:
        flag = rest.pop(0)
        if flag == "--replace":
            replace = True
        elif flag in ("--row", "--override", "--source") and rest:
            options[flag[2:]] = rest.pop(0)
        else:
            print(usage_line, file=sys.stderr)
            return 1
    if set(options) != {"row", "override", "source"} or not options["row"].isdigit():
        print(usage_line, file=sys.stderr)
        return 1
    row_id = int(options["row"])
    connection = _open_for_write()
    try:
        changed = judgment.label(connection, row_id, options["override"],
                                 options["source"], replace=replace)
    finally:
        connection.close()
    if changed:
        print(f"sd-db: labelled row {row_id} {options['override']} "
              f"({options['source']})")
    else:
        print(f"sd-db: row {row_id} already labelled {options['override']}; unchanged")
    return 0


def _judgments_unlabelled(argv: list[str]) -> int:
    """`judgments unlabelled --stage NAME [--prefix TEXT] [--json]`: the
    decisions of one stage that carry no label, oldest first. A read."""
    stage, prefix, as_json = None, None, False
    rest = list(argv)
    while rest:
        flag = rest.pop(0)
        if flag == "--json":
            as_json = True
        elif flag == "--stage" and rest:
            stage = rest.pop(0)
        elif flag == "--prefix" and rest:
            prefix = rest.pop(0)
        else:
            stage = None
            break
    if not stage:
        print("sd-db judgments unlabelled: takes --stage NAME [--prefix TEXT] [--json]",
              file=sys.stderr)
        return 1
    connection = _open_for_read()
    try:
        rows = judgment.unlabelled(connection, stage, prefix=prefix)
    finally:
        connection.close()
    if as_json:
        sys.stdout.write(json.dumps(rows, indent=2, sort_keys=True) + "\n")
        return 0
    if not rows:
        print(f"sd-db: no unlabelled {stage} rows")
    for row in rows:
        print(f"{row['id']}  {row['timestamp']}  {row['arm']}  "
              f"{row['question_id'] or '-'}  answer {row['answer'] or '-'}  "
              f"confidence {'-' if row['confidence'] is None else row['confidence']}")
    return 0


REVIEW_USAGE = ("sd-db review: takes `file <batch.json>`, `file --kev <file.jsonl> --batch <name> [--blind]`, "
                "`export <item> [--key <file>] --out <path> [--format review|reviews]` or `apply <queue>`")


def _review_priorities() -> int:
    """`review priorities`: the nightly priority sweep (`sd_db.priority_sweep`, sd:6726)."""
    from .. import priority_sweep

    connection = _open_for_write()
    try:
        done = priority_sweep.sweep(connection, who=getpass.getuser(), now=datetime.now(timezone.utc))
    finally:
        connection.close()
    print(f"sd-db: priority sweep ranked {len(done['ranked'])}, closed {len(done['closed'])} unranked after "
          f"{priority_sweep.CLOSE_DAYS} days, asked {done['asked']}"
          + (f" in sd:{done['batch']}" if done["batch"] else ""))
    for item in done["closed"]:
        print(f"sd-db: closed sd:{item}: no priority after {priority_sweep.CLOSE_DAYS} days")
    for item, reason in done["held"]:
        print(f"sd-db: kept sd:{item} open: {reason}")
    return 0


def command_review(argv: list[str]) -> int:
    """`review file|export|apply|priorities`: the review queue's plumbing (`sd_db.review`, sd:3635).

    `file` files a batch file and prints what it dropped; `export` writes the
    batch's labels as JSONL through a `.part` file, and with `--key` closes a
    sealed batch first; `apply` turns a queue's approvals into tasks and
    closes or expires its batches. A refusal exits 1 and names its reason.
    """
    action, rest = (argv[0], argv[1:]) if argv else ("", [])
    if action == "file" and len(rest) == 1:
        return _review_file(Path(rest[0]))
    if action == "file" and rest[:1] == ["--kev"]:
        blind = rest[-1:] == ["--blind"]
        given = rest[:-1] if blind else rest
        if len(given) == 4 and given[2] == "--batch":
            return _review_file(Path(given[1]), kev=given[3], blind=blind)
    if action == "export":
        options: dict[str, str] = {}
        item = rest.pop(0) if rest else ""
        while len(rest) >= 2 and rest[0] in ("--key", "--out", "--format") and rest[0][2:] not in options:
            options[rest[0][2:]] = rest[1]
            rest = rest[2:]
        if (item.isdigit() and not rest and "out" in options
                and options.get("format", "review") in ("review", "reviews")):
            return _review_export(int(item), options.get("key"), Path(options["out"]),
                                  as_reviews=options.get("format") == "reviews")
    if action == "priorities" and not rest:
        return _review_priorities()
    if action == "apply" and len(rest) == 1:
        connection = _open_for_write()
        try:
            result = review.apply(connection, rest[0], who=getpass.getuser())
            refs = item_refs(connection, [task["item"] for task in result["tasks"]] + list(result["closed"]))
        finally:
            connection.close()
        for task in result["tasks"]:
            print(f"sd-db: approved note #{task['note']} filed {refs[task['item']]} ({task['subject']})")
        for note in result["existing"]:
            print(f"sd-db: approved note #{note} has its task already")
        for note in result["expired"]:
            print(f"sd-db: note #{note} expired, not ruled")
        for item in result["closed"]:
            print(f"sd-db: closed {refs[item]}")
        if not any(result.values()):
            print(f"sd-db: nothing to apply in queue {rest[0]}")
        return 0
    print(REVIEW_USAGE, file=sys.stderr)
    return 1


def _review_file(path: Path, *, kev: str | None = None, blind: bool = False) -> int:
    """File a batch file, or with `kev` (the batch name) a Kev label file (sd:4789).

    A Kev file files whole or not at all: no 90-day suppression drops a line.
    """
    try:
        text = path.read_text(encoding="utf-8")
        batch = (review.from_kev(text, batch=kev, mode="blind" if blind else "open", source=f"kev:{path.name}")
                 if kev is not None else json.loads(text))
    except OSError as failure:
        print(f"sd-db review file: cannot read {path}: {failure.strerror}", file=sys.stderr)
        return 1
    except review.ReviewError as failure:
        print(f"sd-db review file: {path}: {failure}; nothing filed", file=sys.stderr)
        return 1
    except ValueError as failure:
        print(f"sd-db review file: {path} is not JSON: {failure}; nothing filed", file=sys.stderr)
        return 1
    connection = _open_for_write()
    try:
        result = review.file(connection, batch, who=getpass.getuser(), suppress=kev is None)
        refs = item_refs(connection, [result["item"]] if result["item"] is not None else [])
    finally:
        connection.close()
    for dropped in result["dropped"]:
        print(f"sd-db: dropped {dropped['subject']}: {dropped['reason']}")
    if result["item"] is None:
        print(f"sd-db: nothing to file for {result['ref']}")
    elif result["created"]:
        print(f"sd-db: filed {refs[result['item']]} {result['ref']}, {result['filed']} questions")
    else:
        print(f"sd-db: {refs[result['item']]} {result['ref']} is filed already; unchanged")
    return 0


def _review_export(item: int, key_path: str | None, out: Path, *, as_reviews: bool = False) -> int:
    try:
        key = None if key_path is None else Path(key_path).read_bytes()
    except OSError as failure:
        print(f"sd-db review export: cannot read the key {key_path}: {failure.strerror}", file=sys.stderr)
        return 1
    connection = _open_for_write()
    try:
        lines = review.export(connection, item, key=key, who=getpass.getuser())
        ref = item_refs(connection, [item])[item]
    finally:
        connection.close()
    manifest = lines[0]
    try:
        review.write(review.reviews(lines) if as_reviews else lines, out)
    except OSError as failure:
        print(f"sd-db review export: cannot write {out}: {failure.strerror}; sd:{item} is {'closed' if manifest['closed'] else 'open'}, "
              f"and the same command writes it again", file=sys.stderr)
        return 1
    print(f"sd-db: exported {ref}: {manifest['questions']} questions, {manifest['labels']} labels, "
          f"{manifest['open']} open, to {out}")
    return 0


#: The migrations of requirement 2, by the name the operator types.
#: Enumerated here rather than discovered by scanning the package: a source
#: is a deliberate addition with a decision behind it, and import-time
#: discovery would let one appear because a file landed in a directory.
SOURCES = {
    "index": lambda connection: index_cache.Reader.at(),
    "register": lambda connection: register.Reader.at(),
    "issues": lambda connection: issues.Reader(),
}


def _open_for_write() -> sqlite3.Connection:
    home = _home()
    path = default_path(home)
    if not path.exists():
        raise SdDbError(f"no database at {path}; run `bin/sd db init`")
    return connect(path)


def _open_for_read() -> sqlite3.Connection:
    """`mode=ro` and `query_only`: a preview changes nothing, not even the journal mode (Copilot on #414)."""
    home = _home()
    path = default_path(home)
    if not path.exists():
        raise SdDbError(f"no database at {path}; run `bin/sd db init`")
    return connect(path, write=False)


def command_repo(argv: list[str]) -> int:
    """`repo add <path>`, `repo seed [conf | --clones PROFILE]`,
    `repo list [--managed | --clones PROFILE]`,
    `repo runner-merge <path> <manual|auto>`, `repo managed <path> <yes|no>`,
    `repo ci <path> <github|local>`, `repo lane-host <path> <host|hub>`,
    `repo channels <path> [off | notion=.. drive=.. feed=URL jira=KEY github=OWNER/NAME email=LABEL,.. | none]`,
    `repo clones <path> <P,Q | none | +P | -P>`, `repo dependabot <path> <yes|no>`,
    `repo github-issues <path> <off|read|ask|file>`, `repo issues-scope <path> <all|mine>`,
    `repo jira-project <path> <KEY|off>`,
    `repo declare <path> [KIND [JSON|off]]`, `repo freeze <path> [UNTIL REASON [--except ITEM] | off]`,
    `repo remove <path> ...`.

    The `repo` table is what criterion 6 enumerates from, so an empty one
    makes that criterion pass over nothing. `add` and `seed` are the two ways
    a row gets into it and there is no third; `remove` is the one way a row
    leaves (sd:754, `_remove`), and `list` reads.

    `runner-merge` writes the one column on that row nothing could set
    (sd:1131). It changes no other field, so it is a write to a row the two
    registering verbs already made. `managed` is the same shape for
    `repo.managed` (sd:1619). Nothing derives that flag; the operator sets
    each row. `ci` is the same shape again for `repo.ci` (sd:1843): whether
    the pack waits for GitHub Actions or runs `sd-check` locally. `lane-host` sets
    `repo.lane_host` (sd:3075), the machine that runs the repository's lane;
    `hub` writes NULL, and it prints the value before and after.
    `channels` prints or sets `repo.channels` (sd:3462), the repository's
    publish channels; `channels_words` reads its words. `clones` and
    `dependabot` set `repo.clone_profiles` and `repo.dependabot` (sd:4043):
    the machine kinds `repo-sync` clones the repository on, and the Dependabot
    sweep's list outside its owner rule. `seed --clones PROFILE` adds PROFILE
    to the row of each line repo-sync's lists give it, and `list --clones
    PROFILE` prints those lines back, `<subdir> <owner/repo>`, for repo-sync.
    `github-issues` sets the `policy` declaration's `issues` key (sd:4827,
    pack sd:6849): whether agents read the repository's third-party GitHub
    issues (`read`), draft writes the operator approves (`ask`), and file
    each as a planning item whose close closes the issue (`file`, pack sd:15778).
    `issues-scope` sets its `issues_scope` key (pack sd:7672): whether intake
    lists every third-party issue (`all`) or only those that reach the
    operator (`mine`). `list` does not show it.
    `jira-project` sets `repo.jira_project` (sd:5103): the Jira project the
    dashboard files a sanitized issue in, or `off`; it refuses while the Jira
    plugin is off on this machine (sd:16365). `list` does not show it,
    so no reader that counts fields moves. `declare` prints or sets
    `repo.declarations` (sd:5109), the objects the pack's readers once read
    from `.github/sd-<kind>.json`; `bin/sd db` checks a kind's object with its
    reader before this writes it. `freeze` prints, sets or lifts the
    repository's freeze window (sd:6879), a `freeze` state row keyed by its
    GitHub `owner/name`: the lane claims nothing and `sd-ship merge` refuses
    until UNTIL.

    `list` prints `managed`, `ci`, `policy.issues`, `lane_host`, then
    `runner_merge`, so the merge setting stays the last field of each row,
    where the operator's instructions read it. `policy.issues` sits before
    `lane_host` so the first four fields and the last two stay put.
    """
    verbs = ("add", "seed", "list", "runner-merge", "managed", "ci", "lane-host", "channels", "clones",
             "dependabot", "github-issues", "issues-scope", "jira-project", "declare", "freeze", "remove")
    if not argv or argv[0] not in verbs:
        print(f"sd-db repo: expected {', '.join(verbs[:-1])} or {verbs[-1]}",
              file=sys.stderr)
        return 1
    if argv[0] == "remove":
        return _remove("repo", argv[1:])
    verb, rest = argv[0], argv[1:]
    if verb == "jira-project" and "jira" not in trackers():
        print("sd-db repo jira-project: Jira is off on this machine, so nothing was written: turn it on in Settings, Plugins",
              file=sys.stderr)
        return 2
    connection = _open_for_write()
    try:
        if verb == "add":
            if not rest:
                print("sd-db repo add: needs a path", file=sys.stderr)
                return 1
            path = add_repo(connection, rest[0], home=_home())
            print(f"sd-db: registered {path}")
            return 0
        if verb == "seed" and rest[:1] == ["--clones"]:
            return _seed_clones(connection, rest[1:])
        if verb == "seed":
            try:
                result = seed_repos(connection, rest[0] if rest else None, home=_home())
            except ConfMissing as error:
                print(f"sd-db repo seed: {error}", file=sys.stderr)
                return 1
            print(
                f"sd-db: registered {len(result.registered)} repositor(ies); "
                f"{len(result.absent)} named by the conf are not cloned here"
            )
            for slug in result.absent:
                print(f"sd-db:   not cloned: {slug}")
            for line in result.mismatched:
                print(f"sd-db repo seed: {line}", file=sys.stderr)
            return 1 if result.mismatched else 0
        if verb == "runner-merge":
            if len(rest) != 2:
                print("sd-db repo runner-merge: needs a path and manual or auto",
                      file=sys.stderr)
                return 1
            path, before = set_runner_merge(connection, rest[0], rest[1])
            print(f"sd-db: {path} runner_merge {before} -> {rest[1]}")
            return 0
        if verb == "managed":
            if len(rest) != 2:
                print("sd-db repo managed: needs a path and yes or no",
                      file=sys.stderr)
                return 1
            path, before = set_managed(connection, rest[0], rest[1])
            print(f"sd-db: {path} managed {before} -> {rest[1]}")
            return 0
        if verb == "ci":
            if len(rest) != 2:
                print("sd-db repo ci: needs a path and github or local",
                      file=sys.stderr)
                return 1
            path, before = set_ci(connection, rest[0], rest[1])
            print(f"sd-db: {path} ci {before} -> {rest[1]}")
            return 0
        if verb == "lane-host":
            if len(rest) != 2 or rest[1].startswith("-"):
                print("sd-db repo lane-host: needs a path and a host name or hub, and takes no flag",
                      file=sys.stderr)
                return 1
            path, before = set_lane_host(connection, rest[0], rest[1])
            print(f"sd-db: {path} lane_host before: {before}, after: {rest[1]}")
            return 0
        if verb == "channels":
            return _repo_channels(connection, rest)
        if verb == "declare":
            return _repo_declare(connection, rest)
        if verb == "freeze":
            return _repo_freeze(connection, rest)
        if verb == "clones":
            if len(rest) != 2:
                print("sd-db repo clones: needs a path and P,Q, none, +P or -P (P is personal, work or terra)",
                      file=sys.stderr)
                return 1
            path, before, after = set_clones(connection, rest[0], rest[1])
            print(f"sd-db: {path} clone_profiles {before} -> {after}")
            return 0
        if verb == "dependabot":
            if len(rest) != 2:
                print("sd-db repo dependabot: needs a path and yes or no", file=sys.stderr)
                return 1
            path, before = set_dependabot(connection, rest[0], rest[1])
            print(f"sd-db: {path} dependabot {before} -> {rest[1]}")
            return 0
        if verb == "github-issues":
            if len(rest) != 2:
                print("sd-db repo github-issues: needs a path and off, read, ask or file", file=sys.stderr)
                return 1
            path, before = set_github_issues(connection, rest[0], rest[1])
            print(f"sd-db: {path} policy.issues {before} -> {rest[1]}")
            return 0
        if verb == "issues-scope":
            if len(rest) != 2:
                print("sd-db repo issues-scope: needs a path and all or mine", file=sys.stderr)
                return 1
            path, before = set_issues_scope(connection, rest[0], rest[1])
            print(f"sd-db: {path} policy.issues_scope {before} -> {rest[1]}")
            return 0
        if verb == "jira-project":
            if len(rest) != 2:
                print("sd-db repo jira-project: needs a path and a Jira project key or off", file=sys.stderr)
                return 1
            path, before = set_jira_project(connection, rest[0], rest[1])
            print(f"sd-db: {path} jira_project {before} -> {rest[1]}")
            return 0
        if rest[:1] == ["--clones"] and len(rest) == 2:
            # The conf grammar, bare: `repo-sync` reads these lines as its list.
            for line in clone_lines(connection, rest[1]):
                print(line)
            return 0
        if rest not in ([], ["--managed"]):
            print(f"sd-db repo list: unknown argument {' '.join(rest)}; "
                  f"expected nothing, --managed or --clones PROFILE", file=sys.stderr)
            return 1
        rows = registered(connection)
        if not rows:
            print("sd-db: the `repo` table is empty; run `bin/sd db repo seed`")
            return 1
        if rest:
            rows = [row for row in rows if row["managed"]]
            if not rows:
                # An empty answer is an answer: a caller asking which
                # repositories are managed gets none, not a failure.
                print("sd-db: no repository is marked managed; run "
                      "`sd fleet standard` in a checkout", file=sys.stderr)
                return 0
        for row in rows:
            # pack sd:7366: `ci` and the last field read the policy, in the words the columns used.
            print(f"sd-db: {row['path']}  {row['remote'] or '-'}  "
                  f"{'yes' if row['managed'] else 'no'}  "
                  f"{policy_ci(row['declarations'])}  {issues_policy(connection, row['path'])}  "
                  f"{row['lane_host'] or LANE_HUB}  {policy_merge(row['declarations'])}")
        return 0
    finally:
        connection.close()


def _seed_clones(connection, rest: list[str]) -> int:
    """`repo seed --clones PROFILE`: exit 1 after every other line when a line has no checkout and no row,
    or its path holds another repository."""
    if len(rest) != 1:
        print("sd-db repo seed: --clones needs one profile, personal, work or terra, and no conf", file=sys.stderr)
        return 1
    try:
        result = seed_clones(connection, rest[0], home=_home())
    except ConfMissing as error:
        print(f"sd-db repo seed: {error}", file=sys.stderr)
        return 1
    print(f"sd-db: {rest[0]}: registered {len(result.registered)}, added to {len(result.added)}, "
          f"already held by {len(result.held)}")
    for path in result.registered:
        print(f"sd-db:   registered: {path}")
    for slug in result.unplaced:
        print(f"sd-db repo seed: {slug} is not cloned here and has no row; run the seed on the machine that "
              f"holds it, or drop the line", file=sys.stderr)
    for line in result.mismatched:
        print(f"sd-db repo seed: {line}", file=sys.stderr)
    return 1 if result.unplaced or result.mismatched else 0


def channels_words(words: list[str]) -> dict | None:
    """`notion=Example drive=Briefs/x` as a channels value; `none` alone is None.

    `channel=` names the channel's default folder, and a channel left out is
    off. `feed=URL` is the inbound subscription (sd:3980); a URL keeps its own
    `=`. `jira=KEY` and `github=owner/name` are the issue sources (sd:3461), and
    `email=LABEL,LABEL` the mail alias labels (sd:4191). `off` alone turns both
    channels off and keeps the inbound keys; `none` clears all of it, back to
    the defaults. `channels.validate` judges the result; this refuses only words that
    are not `channel=folder`, a channel named twice, and `none` beside others.
    """
    if words == ["none"]:
        return None
    if "none" in words:
        raise SdDbError("sd-db repo channels: none clears the setting and goes alone")
    value: dict = {}
    for word in words:
        channel, equals, folder = word.partition("=")
        if word == channels.OFF and channels.OFF not in value:
            value[channels.OFF] = {}
            continue
        if not equals:
            raise SdDbError(f"sd-db repo channels: {word!r} is not channel=folder; "
                            f"`drive=` names the default folder")
        if channel in value:
            raise SdDbError(f"sd-db repo channels: {channel} is named twice")
        if channel == "feed":
            value[channel] = {"url": folder}
        elif channel in channels.ISSUE_KEYS:
            value[channel] = {channels.ISSUE_KEYS[channel]: folder}
        elif channel == "email":
            value[channel] = {channels.ALIASES: folder.split(",") if folder else []}
        else:
            value[channel] = {"folder": folder} if folder else {}
    return value


def _repo_channels(connection, rest: list[str]) -> int:
    """`repo channels PATH` prints the setting, canonical JSON or `none`; more words set it.

    A read that fails raises to `main`, which exits 1 with the cause; only a
    NULL row prints `none`, and a path no row holds exits 1 (sd:11879).
    """
    if not rest:
        print("sd-db repo channels: needs a path, then nothing to print the setting, none to clear it, "
              "off to turn both channels off, or notion=PAGE drive=FOLDER feed=URL jira=KEY github=OWNER/NAME email=LABEL,LABEL",
              file=sys.stderr)
        return 1
    path, words = rest[0], rest[1:]
    if not words:
        # sd:11879: a drain reads `none` as no restriction, so a path no row
        # holds (a bare name resolves against the cwd) is an error, not `none`.
        if row_for(connection, Path(path).expanduser().resolve()) is None:
            print(f"sd-db: {path} is not a registered repository; give its checkout path "
                  f"(`sd db repo list`)", file=sys.stderr)
            return 1
        print(channels.dumps(repo_channels(connection, path)))
        return 0
    value = channels_words(words)
    target, before = set_channels(connection, path, value)
    # What is stored, not the words: what the words leave out is kept (sd:3980, sd:3461).
    after = "none" if value is None else channels.dumps(
        channels.kept(channels.validate(value), None if before == "none" else before))
    print(f"sd-db: {target} channels {before} -> {after}")
    print(f"sd-db: run `sd-research-kit render` in {target} to publish under it, or wait for the next commit")
    return 0


def declaration_value(kind: str, word: str) -> dict | None:
    """`repo declare`'s JSON word as an object, `off` as None; a word that is neither raises `SdDbError`."""
    if word == DECLARATION_OFF:
        return None
    try:
        value = json.loads(word)
    except (ValueError, RecursionError) as error:
        raise SdDbError(f"sd-db repo declare: the {kind} value is not JSON ({error}); "
                        f"give an object, or {DECLARATION_OFF}") from None
    if not isinstance(value, dict):
        raise SdDbError(f"sd-db repo declare: the {kind} value is a JSON object, not {type(value).__name__}")
    # `$schema` named the file's JSON schema; a row has no file to point from.
    value.pop("$schema", None)
    return value


#: `repo declare owner:<login> ...` names a GitHub owner's policy preset, not a repository (sd:11412, note #98662).
OWNER = "owner:"


def owner_setting(login: str) -> str:
    """The setting row of `login`'s preset, `policy.owner.<login>` lower-cased with `-` read as `_`, as
    `lib/sd_pack/sd_repo_policy.owner_key` reads it; refuses a login a setting key cannot spell."""
    key = "policy.owner." + login.lower().replace("-", "_")
    if not re.fullmatch(r"policy\.owner\.[a-z][a-z0-9_]*", key):
        raise SdDbError(f"sd-db repo declare: {login!r} is no GitHub owner a preset row can name")
    return key


def _owner_declare(connection, rest: list[str]) -> int:
    """`repo declare owner:LOGIN [policy [JSON|off]]`: print, set or clear the owner's preset row (sd:11412).

    `bin/sd db` checks the object with the policy reader before this writes it; the row is one setting.
    """
    from ..writes import read_settings, set_setting

    key = owner_setting(rest[0][len(OWNER):])
    if len(rest) > 1 and rest[1] != "policy":
        raise SdDbError(f"sd-db repo declare: an owner holds a policy preset only, not {rest[1]!r}")
    if len(rest) < 3:
        held = read_settings(connection, [key]).get(key)
        print(json.dumps(json.loads(held), sort_keys=True, indent=2) if held else "none")
        return 0
    word = rest[2]
    if word == DECLARATION_OFF:
        value = None
    else:
        try:
            parsed = json.loads(word)
        except ValueError as error:
            raise SdDbError(f"sd-db repo declare: the preset is not JSON: {error}") from None
        if not isinstance(parsed, dict) or not parsed:
            raise SdDbError("sd-db repo declare: the preset is a JSON object with at least one key")
        value = json.dumps(parsed, sort_keys=True)
    before = set_setting(connection, key, value)
    print(f"sd-db: {key} {'declared' if before else 'none'} -> {'none' if value is None else 'declared'}")
    return 0


def _repo_declare(connection, rest: list[str]) -> int:
    """`repo declare PATH` prints every kind, `PATH KIND` one, `PATH KIND JSON|off` sets or removes it.

    A kind not declared prints `none`. A read that fails raises to `main`,
    which exits 1 with the cause, never `none`. `owner:LOGIN` in place of the
    path names a GitHub owner's policy preset (`_owner_declare`).
    """
    if rest and rest[0].startswith(OWNER) and len(rest) <= 3:
        return _owner_declare(connection, rest)
    if not rest or len(rest) > 3:
        print(f"sd-db repo declare: needs a path, then nothing, a kind ({', '.join(DECLARATION_KINDS)}), "
              f"or a kind and a JSON object or {DECLARATION_OFF}", file=sys.stderr)
        return 1
    path = rest[0]
    if len(rest) < 3:
        held = declarations(connection, path)
        if held is None:
            print(f"sd-db: {path} is not a registered repository; no row is no declaration", file=sys.stderr)
            held = {}
        if len(rest) == 1:
            print(json.dumps(held, sort_keys=True, indent=2) if held else "none")
            return 0
        if rest[1] not in DECLARATION_KINDS:
            raise SdDbError(f"sd-db repo declare: {rest[1]!r} is not a kind; expected {', '.join(DECLARATION_KINDS)}")
        print(json.dumps(held[rest[1]], sort_keys=True, indent=2) if rest[1] in held else "none")
        return 0
    kind, word = rest[1], rest[2]
    target, before = set_declaration(connection, path, kind, declaration_value(kind, word))
    # `off` on a policy keeps its `merge` and `ci` (pack sd:7366), so the row says what it holds now.
    after = (declarations(connection, target) or {}).get(kind)
    print(f"sd-db: {target} {kind} {'declared' if before is not None else 'none'} -> "
          f"{'none' if after is None else 'declared'}")
    return 0


def _repo_freeze(connection, rest: list[str]) -> int:
    """`repo freeze PATH` prints the open window, `PATH UNTIL REASON [--except ITEM]` sets one, `PATH off` lifts
    it (sd:6879). `--except` lets that item's lane entry run alone inside the window (sd:13166)."""
    from ..protection import github_slug
    from ..writes import freeze_window, set_freeze

    excepted = None
    if "--except" in rest:
        at = rest.index("--except")
        word = rest[at + 1] if at + 1 < len(rest) else ""
        word = word[3:] if word.startswith("sd:") else word
        # 19 digits hold the largest id a row can; a longer word is no id, and `int` refuses a very long one.
        if not word.isascii() or not word.isdigit() or len(word) > 19 or not 0 < int(word) <= 2**63 - 1:
            print("sd-db repo freeze: --except takes one item id, as 123 or sd:123", file=sys.stderr)
            return 1
        excepted, rest = int(word), rest[:at] + rest[at + 2:]
        if len(rest) != 3:
            print("sd-db repo freeze: --except goes with an end time and a reason", file=sys.stderr)
            return 1
    if not rest or len(rest) == 2 and rest[1] != "off" or len(rest) > 3:
        print("sd-db repo freeze: needs a path, then nothing, off, or an end time and a reason", file=sys.stderr)
        return 1
    row = row_for(connection, rest[0])
    found = github_slug(row["remote"]) if row is not None else None
    if found is None:
        raise SdDbError(f"sd-db repo freeze: {rest[0]} is not a registered repository with a GitHub remote")
    target = "/".join(found).lower()
    if len(rest) == 2:
        set_freeze(connection, target, None)
    elif len(rest) == 3:
        set_freeze(connection, target, rest[1], rest[2], except_item=excepted)
    window = freeze_window(connection, target)
    print(f"sd-db: {target} frozen until {window['until']}"
          + (f" except sd:{window['except']}" if window.get("except") else "") + f": {window['reason']}"
          if window else f"sd-db: {target} not frozen")
    return 0


def _source(name: str, connection):
    if name == "vault":
        raise SdDbError("the vault import was removed (sd:4627): every plugin keeps its rows in the "
                        "database, and the vault holds only their mirror")
    if name not in SOURCES:
        raise SdDbError(
            f"no source {name!r}; the sources are {', '.join(sorted(SOURCES))}"
        )
    return SOURCES[name](connection)


def command_import(argv: list[str]) -> int:
    """Freeze, import and verify one source."""
    if not argv:
        print(
            f"sd-db import: needs one of {', '.join(sorted(SOURCES))}",
            file=sys.stderr,
        )
        return 1
    connection = _open_for_write()
    try:
        sitting = run_sitting(connection, _source(argv[0], connection))
    finally:
        connection.close()
    for line in sitting.report():
        print(f"sd-db: {line}")
    print("sd-db: the source is unchanged and still authoritative")
    return 0 if sitting.clean else 1


def command_verify(argv: list[str]) -> int:
    """Compare one source with the rows, by identity and content, never by count."""
    if not argv:
        print(
            f"sd-db verify: needs one of {', '.join(sorted(SOURCES))}",
            file=sys.stderr,
        )
        return 1
    connection = _open_for_write()
    try:
        source = _source(argv[0], connection)
        frozen = source.freeze()
        differences = verify_source(connection, source, frozen)
    finally:
        connection.close()
    if not differences:
        print(f"sd-db: {argv[0]}: {len(frozen.records)} record(s) agree with the rows")
        return 0
    print(f"sd-db: {argv[0]}: {len(differences)} difference(s)", file=sys.stderr)
    for difference in differences:
        print(f"sd-db:   {difference}", file=sys.stderr)
    return 1


def command_item(argv: list[str]) -> int:
    """`item remove ID --who NAME --reason TEXT [--apply --if-fingerprint HEX]` (`design.md` section 6)."""
    if not argv or argv[0] != "remove":
        print("sd-db item: expected remove", file=sys.stderr)
        return 1
    return _remove("item", argv[1:])


#: The options `item remove` and `repo remove` take, and whether each takes a value.
REMOVE_OPTIONS = {"--who": True, "--reason": True, "--if-fingerprint": True, "--apply": False, "--with-items": False}


def _remove_options(kind: str, argv: list[str]) -> dict:
    """The target and the options, refused as `SdDbError` before the store is opened.

    `--who` and `--reason` are required for the preview too: the fingerprint
    does not cover them, and the preview's last line is the exact apply
    command. Nothing falls back to `getpass.getuser()` for `who` (note 1846,
    Q9). `--apply` needs `--if-fingerprint`.
    """
    verb = f"bin/sd db {kind} remove"
    options = {"--with-items": False, "--apply": False}
    target = None
    rest = list(argv)
    while rest:
        word = rest.pop(0)
        if word in REMOVE_OPTIONS:
            if word == "--with-items" and kind != "repo":
                raise SdDbError(f"{verb}: --with-items belongs to repo remove")
            if not REMOVE_OPTIONS[word]:
                options[word] = True
            elif rest:
                options[word] = rest.pop(0)
            else:
                raise SdDbError(f"{verb}: {word} needs a value")
        elif word.startswith("--"):
            raise SdDbError(f"{verb}: unknown option {word}")
        elif target is None:
            target = word
        else:
            raise SdDbError(f"{verb}: one {'ID' if kind == 'item' else 'PATH'}, not {target} and {word}")
    if target is None:
        raise SdDbError(f"{verb}: needs the {'item ID' if kind == 'item' else 'repository PATH'}")
    if kind == "item":
        try:
            target = int(target)
        except ValueError:
            raise SdDbError(f"{verb}: {target} is not an item id") from None
    for name in ("--who", "--reason"):
        if name not in options:
            raise SdDbError(f"{verb}: {name} is required, in the preview too; nothing is taken from the login")
    # The preview's last line is the apply command, and `shlex.quote` keeps
    # a line break inside its quotes (Copilot on #414): one line each.
    for name, value in (("--who", options["--who"]), ("--reason", options["--reason"]), ("the target", str(target))):
        if "\n" in value or "\r" in value:
            raise SdDbError(f"{verb}: {name} must be one line, so the apply command is one line")
    if options["--apply"] and "--if-fingerprint" not in options:
        raise SdDbError(f"{verb}: --apply needs --if-fingerprint HEX, the fingerprint the preview printed")
    if "--if-fingerprint" in options and not options["--apply"]:
        raise SdDbError(f"{verb}: --if-fingerprint goes with --apply")
    return {"target": target, "who": options["--who"], "reason": options["--reason"],
            "with_items": options["--with-items"], "apply": options["--apply"],
            "fingerprint": options.get("--if-fingerprint")}


def _apply_command(kind: str, target, options: dict, fingerprint: str) -> str:
    words = [paths.sd_command(), "db", kind, "remove", str(target)]
    if options["with_items"]:
        words.append("--with-items")
    words += ["--who", options["who"], "--reason", options["reason"], "--apply", "--if-fingerprint", fingerprint]
    return " ".join(shlex.quote(word) for word in words)


def _print_preview(kind: str, options: dict, plan: dict) -> int:
    """The plan as the operator reads it; its last line is the apply command. Exit 3 on any refusal."""
    target = options["target"]
    print(f"sd-db: remove {kind} {target}" + (" --with-items" if options["with_items"] else ""))
    print(f"sd-db: rows: {sum(plan['counts'].values())} in {plan['record']['notes']} note(s)")
    costs = [entry["row"] for entry in plan["rows"] if entry["table"] == "cost"]
    if costs:
        # Their spend leaves the scorecard with them (pack sd:11926): the total says how much.
        print(f"sd-db: cost rows removed: {len(costs)}, ${sum(cost.get('usd') or 0 for cost in costs):.2f}")
    print("sd-db: removed:")
    for entry in plan["rows"]:
        print(f"sd-db:   {entry['table']} {removal._key(entry['table'], entry['row'])}")
    if plan.get("detach"):
        # Runs of items moved to another repo stay, with no repo (sd:2581).
        print("sd-db: detached, kept with their item:")
        for entry in plan["detach"]:
            print(f"sd-db:   runner_run {entry['run']} of item {entry['item']}, now on {entry['item_repo']}")
    if plan["refusals"]:
        print("sd-db: refused:")
        for refusal in plan["refusals"]:
            print(f"sd-db:   {refusal['code']} {refusal['table']} {refusal['key']}: {refusal['message']}")
            for line in refusal["commands"]:
                print(line)
    if plan["move"]["files"]:
        print("sd-db: move after commit:")
        for path in plan["move"]["files"]:
            print(f"sd-db:   file {path}")
        print(f"sd-db:   to {plan['move']['to']}")
    if plan["left"]:
        print("sd-db: left:")
        for line in plan["left"]:
            print(f"sd-db:   {line}")
    for warning in plan["warnings"]:
        print(f"sd-db: warning: {warning}")
    print(f"sd-db: fingerprint: {plan['fingerprint']}")
    if plan["refusals"]:
        print(f"sd-db: preview only; {len(plan['refusals'])} refusal(s) hold the apply until they clear")
    else:
        print("sd-db: preview only; nothing was removed. To apply, run the next line as it is:")
    print(_apply_command(kind, target, options, plan["fingerprint"]))
    return 3 if plan["refusals"] else 0


def _print_apply(result: dict) -> int:
    """What the apply did. Exit 4 when the rows are gone but the move stopped: the lines finish it."""
    counts = ", ".join(f"{count} {table}" for table, count in result["removed"].items())
    print(f"sd-db: removed {counts}")
    for run in result.get("detached", []):
        print(f"sd-db: detached runner_run {run}")
    print(f"sd-db: record item {result['record']} in {result['notes']} note(s); backup {result['backup']}")
    for path in result["moved"]:
        print(f"sd-db: moved {path}")
    if result["move_error"] is None:
        return 0
    print(f"sd-db: the rows are gone and the record is filed, but the journal move stopped: "
          f"{result['move_error']}", file=sys.stderr)
    if result["move_commands"]:
        print("sd-db: finish the move with these lines, in order:", file=sys.stderr)
        for line in result["move_commands"]:
            print(line)
    return 4


def _remove(kind: str, argv: list[str]) -> int:
    """Both verbs: the options, G4, the preview, and with `--apply` the apply under `signal_stop`."""
    options = _remove_options(kind, argv)
    program = f"bin/sd db {kind} remove"
    principal = getpass.getuser()
    session = os.environ.get("SD_SESSION")
    removal.check_actor(who=options["who"], reason=options["reason"], session=session, principal=principal,
                        program=program)
    home = _home()
    connection = _open_for_write() if options["apply"] else _open_for_read()
    try:
        if not options["apply"]:
            if kind == "item":
                plan = removal.plan_item(connection, options["target"], home=home)
            else:
                plan = removal.plan_repo(connection, options["target"], with_items=options["with_items"], home=home)
            return _print_preview(kind, options, plan)
        with removal.signal_stop() as stop:
            result = removal.apply(connection, kind, options["target"], fingerprint=options["fingerprint"],
                                   who=options["who"], reason=options["reason"], principal=principal,
                                   program=program, home=home, with_items=options["with_items"], session=session,
                                   stop=stop)
            return _print_apply(result)
    finally:
        connection.close()


COMMANDS = {
    "init": command_init,
    "migrate": command_migrate,
    "status": command_status,
    "fence": command_fence,
    "restore": command_restore,
    "repo": command_repo,
    "item": command_item,
    "import": command_import,
    "verify": command_verify,
    "usage": command_usage,
    "judgments": command_judgments,
    "review": command_review,
    "credentials": command_credentials,
    "records": command_records,
    "telemetry": command_telemetry,
}


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] not in COMMANDS:
        print(f"sd-db: expected one of {', '.join(sorted(COMMANDS))}", file=sys.stderr)
        return 1
    try:
        return COMMANDS[argv[0]](argv[1:])
    except SdDbError as failure:
        print(f"sd-db: {failure}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
