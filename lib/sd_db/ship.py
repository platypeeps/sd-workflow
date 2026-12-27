"""Durable code-delivery receipts; the caller supplies observed GitHub evidence.

The database owns progress. GitHub owns whether a commit was merged. A receipt
does not make an item complete: only a verified move to done records that claim.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from . import paths, runner, runner_journal
from .database import connect, served_by, transaction
from .errors import SdDbError
from .workflow import WorkflowError, item_state
from .writes import add_note, now


def identity(connection: sqlite3.Connection, item: int) -> dict:
    row = item_state(connection, item)["item"]
    repo = connection.execute("SELECT * FROM repo WHERE path = ?", (row["repo"],)).fetchone()
    if repo is None:
        raise WorkflowError("code delivery requires an item with a registered repository")
    return {"item": row, "repo": dict(repo)}


def receipt_key(repository: str, branch: str, item: int) -> str:
    return "ship:" + hashlib.sha256(f"{repository}\0{branch}\0{item}".encode()).hexdigest()


def _manual_merge_repository(connection: sqlite3.Connection, repo: str, repository: str | None) -> str:
    """Resolve identity without registering an operator's temporary checkout."""
    from .protection import github_slug
    from .repos import _git, row_for

    registered = row_for(connection, repo)
    if registered is None:
        if repository is None:
            raise WorkflowError("manual merge requires a registered repository or an explicit GitHub repository identity")
        root = paths.expand(repo).resolve()
        observed_root = _git(root, "rev-parse", "--show-toplevel")
        if not observed_root or Path(observed_root).resolve() != root:
            raise WorkflowError("manual merge repository identity requires a readable checkout root")
        # `remote get-url` applies transport rewrites; identity is the configured URL.
        remote = _git(root, "config", "--get", "remote.origin.url")
    else:
        remote = registered["remote"]
    slug = github_slug(remote)
    if slug is None:
        raise WorkflowError("manual merge repository has no verified GitHub remote identity")
    canonical = "/".join(slug).lower()
    if repository is not None and repository.lower() != canonical:
        raise WorkflowError("manual merge repository identity does not match its remote")
    return canonical


def manual_merge_guard(connection: sqlite3.Connection, repo: str, *, repository: str | None = None) -> None:
    """Block manual authority while any registered clone retains active ownership."""
    from .repos import parse_remote

    canonical = _manual_merge_repository(connection, repo, repository)
    # Item metadata can move or clear during a run. Durable ownership remains
    # bound to the repository claimed by the run and lease until each releases.
    # A build run (scope `build`) lands only through the lane, whose merge this
    # guard would otherwise refuse while the run waits on it (pack sd:6094); a
    # teammate run (`sd_db.teammate`, pack sd:7221) lands the same way, and a
    # draft run (`sd_db.draft`) only reads the checkout (pack sd:7282).
    lane = runner.supervised("a.scope")
    active = connection.execute(
        "WITH ownership(id,status,repo,source) AS ("
        "SELECT a.id, a.status, i.repo, 'build' FROM build a JOIN item i ON a.item=i.id "
        f"WHERE a.status IN ('running','ending') AND i.repo IS NOT NULL AND {lane} "
        "UNION ALL "
        "SELECT run.build, a.status, run.repo, 'runner run ' || run.id FROM runner_run run "
        f"LEFT JOIN build a ON a.id=run.build WHERE run.released_at IS NULL AND {lane} "
        "UNION ALL "
        "SELECT run.build, a.status, lease.repo, 'runner lease ' || lease.run FROM runner_lease lease "
        "LEFT JOIN runner_run run ON run.id=lease.run LEFT JOIN build a ON a.id=run.build "
        f"WHERE lease.released_at IS NULL AND {lane}) "
        "SELECT ownership.*, r.remote FROM ownership LEFT JOIN repo r ON r.path=ownership.repo "
        "ORDER BY ownership.id, ownership.source, ownership.repo"
    )
    for build in active:
        found = parse_remote(build["remote"])
        if found.kind == "unknown":
            raise WorkflowError(f"build {build['id']} has an unknown repository identity; manual merge authority is held")
        if found.kind == "github" and found.key == f"github.com/{canonical}":
            held = (f"is {build['status']}" if build["source"] == "build"
                    else f"retains an unreleased {build['source']}")
            raise WorkflowError(
                f"build {build['id']} {held} in repository {canonical}; "
                "it cannot borrow manual merge authority"
            )


def read(connection: sqlite3.Connection, key: str) -> tuple[int, dict]:
    row = connection.execute(
        "SELECT id, body FROM state WHERE kind = 'checkpoint' AND key = ? ORDER BY id DESC LIMIT 1",
        (key,),
    ).fetchone()
    if row is None:
        return 0, {}
    try:
        value = json.loads(row["body"])
        if not isinstance(value, dict) or value.get("protocol") != 1:
            raise ValueError("unsupported receipt protocol")
    except (TypeError, ValueError) as error:
        raise WorkflowError(f"unreadable ship receipt: {error}") from None
    return row["id"], value


def save(connection: sqlite3.Connection, key: str, previous: int, value: dict) -> int:
    """Append before each side effect, preserving every interrupted phase."""
    with transaction(connection):
        if read(connection, key)[0] != previous:
            raise WorkflowError("ship receipt changed concurrently; reconcile before continuing")
        cursor = connection.execute(
            "INSERT INTO state(kind,key,timestamp,body) VALUES ('checkpoint',?,?,?)",
            (key, now(), json.dumps({**value, "protocol": 1}, sort_keys=True)),
        )
        if cursor.lastrowid is None:
            raise WorkflowError("ship receipt was not stored")
        return cursor.lastrowid


#: The review binding manifest schema a receipt stores today (`sd_ship_bindings.binding_manifest`).
BINDING_SCHEMA = 2


def old_shape(body: dict) -> bool:
    """Whether a receipt holds a shape clean break 2 stops reading (sd:12323): a review binding manifest
    not `BINDING_SCHEMA` (`sd_ship_bindings.LEGACY_ENTRY`), or a pass whose `remote_reviews.copilot`
    lacks `repository` (sd:1328).

    Only a review dispatch stores the manifest, beside `binding` and a pass: a current receipt that skipped
    review (`review_skipped`, `empty_diff`) has none, and a missing one is old only after a dispatch
    (review of build/sd-3206, round 5)."""
    manifest = body.get("binding_manifest")
    if manifest is None:
        if body.get("passes") or body.get("binding"):
            return True
    elif not isinstance(manifest, dict) or type(manifest.get("schema")) is not int \
            or manifest["schema"] != BINDING_SCHEMA:
        return True
    for review_pass in body.get("passes") or []:
        report = review_pass.get("report") if isinstance(review_pass, dict) else None
        remote = report.get("remote_reviews") if isinstance(report, dict) else None
        copilot = remote.get("copilot") if isinstance(remote, dict) else None
        if isinstance(copilot, dict) and copilot and "repository" not in copilot:
            return True
    return False


def drop_idle(connection: sqlite3.Connection, key: str, previous: int, *, before: str) -> bool:
    """Delete every row of receipt `key` whose newest row is still `previous` and was written before `before`;
    False, and nothing deleted, when that row is younger (sd:12323).

    One transaction, so a save since the caller's read refuses the drop as it refuses a save, and a save after
    it finds its revision gone and refuses too.
    """
    with transaction(connection):
        if read(connection, key)[0] != previous:
            raise WorkflowError("ship receipt changed concurrently; reconcile before continuing")
        if connection.execute("SELECT 1 FROM state WHERE id = ? AND timestamp < ?", (previous, before)).fetchone() is None:
            return False
        connection.execute("DELETE FROM state WHERE kind = 'checkpoint' AND key = ?", (key,))
        return True


def for_item(connection: sqlite3.Connection, repository: str, item: int, branch: str | None,
             checkout: str | None = None) -> tuple[str, int, dict]:
    """Resolve a watcher receipt without borrowing the operator's current branch.

    `checkout`, the caller's own branch, only chooses among several receipts (sd:15669)."""
    keys = connection.execute(
        "SELECT key FROM state WHERE kind='checkpoint' AND key LIKE 'ship:%' GROUP BY key"
    )
    matches = []
    for row in keys:
        revision, value = read(connection, row["key"])
        if value.get("item") == item and value.get("repository") == repository and (branch is None or value.get("branch") == branch):
            matches.append((row["key"], revision, value))
    if len(matches) > 1:
        branches = ", ".join(sorted(str(value.get("branch")) for _key, _revision, value in matches))
        matches = [match for match in matches if checkout and match[2].get("branch") == checkout]
        if not matches:
            raise WorkflowError(f"item has no unique ship receipt: {branches} each hold one; run sd-ship observe "
                                "with -C on a checkout of one of them")
    if not matches:
        raise WorkflowError("item has no unique ship receipt: none is recorded")
    return matches[0]


def delivery_key(item: int, commit: str) -> str:
    """The `verified` row that holds a delivery's evidence: the item and the merge commit its note names."""
    return f"code-delivery:{item}:{commit}"


def note_merge(connection: sqlite3.Connection, item: int, evidence: dict) -> None:
    """A slice records its commit once, without changing item status.

    The note is the one marker line its readers match; the evidence goes to a
    `verified` row under `delivery_key`, resolved as written, since a merge is
    a fact and not open work (sd:3508). A note from before that carries the
    evidence under its marker, and counts as the same delivery.
    """
    marker = f"Code delivery {evidence['pull_request']['url']} at {evidence['merge_commit']}"
    with transaction(connection):
        if not connection.execute("SELECT 1 FROM note WHERE item = ? AND (body = ? OR substr(body, 1, ?) = ?)",
                                  (item, marker, len(marker) + 1, marker + "\n")).fetchone():
            add_note(connection, item, "comment", marker)
            stamp = now()
            connection.execute("INSERT INTO state(kind,key,timestamp,body,resolved_at) VALUES ('verified',?,?,?,?)",
                               (delivery_key(item, evidence["merge_commit"]), stamp,
                                json.dumps(evidence, sort_keys=True), stamp))


def _github_repository(remote: str) -> str:
    from .repos import parse_remote
    found = parse_remote(remote)
    if found.kind != "github":
        raise WorkflowError("runner delivery requires the registered GitHub remote")
    return found.key.removeprefix("github.com/")


#: How often a waiting ship lock retries, in seconds; the deadline bounds the wait.
WAIT_POLL_SECONDS = 0.5
#: The holder record is small; a longer file is not one.
HOLDER_BYTES = 4096
HELD = "another ship operation owns this repository"


#: The directory beside the database that holds one lock file per repository.
LOCK_DIRECTORY = "ship-locks"


class LaneElsewhere(WorkflowError):
    """Another machine runs this repository's lane; nothing was locked (sd:3075).

    `host` is the `repo.lane_host` that runs it, None for the hub. The text
    names the host, then the dashboard control, then the verb, in that order:
    the dashboard is the operator's surface.
    """

    code = "lane_elsewhere"

    def __init__(self, repository: str, host: str | None, path: str | None, *, fenced: str | None = None) -> None:
        self.repository, self.host, self.path = repository, host, path
        if fenced is not None:
            # The fence: this machine's database is not the hub's, so moving the lane here is no remedy.
            super().__init__(
                f"The lane for {repository} runs on the hub, {host}, not on this machine: {fenced}.\n"
                f"Nothing was locked. Run it there; this machine's database is not the hub's.")
            return
        name = re.sub(r"^~/(repos/)?", "", path) if path else repository.rpartition("/")[2]
        super().__init__(
            f"The lane for {repository} runs on {host or 'the hub'}, not on this machine.\n"
            f"Run it there, or move the lane: dashboard, GitHub, Repos, {name}, Move lane.")


def this_host() -> str:
    """This machine's lane host name: `hostname -s`, lower-cased, the `local-cron-jobs` folder rule."""
    return socket.gethostname().split(".")[0].lower()


class LaneUnknown(WorkflowError):
    """This machine cannot tell who runs this repository's lane; nothing was locked (sd:3075).

    A read fault or clone rows that name different hosts. Uncertain ownership
    refuses: granting the hub here could run a second ship beside the lane host's.
    """

    code = "lane_unknown"


def _lane(connection, database, repository: str) -> tuple[bool, str | None, str | None]:
    """`(hosted here, lane host, registered path)` for `repository`, an `owner/name`.

    The rows are the ones whose remote gives `repository` (`protection.github_slug`).
    NULL is the hub; so is no row, and a database without the column, where no
    host can be named. A read fault or clones that disagree raise `LaneUnknown`.
    A lane hosted on this machine's own database passes the fence (`_fence`) too.
    """
    from .protection import github_slug

    matched = []
    try:
        for row in connection.execute("SELECT * FROM repo ORDER BY path"):
            slug = github_slug(row["remote"])
            if slug is not None and "/".join(slug).lower() == repository.lower():
                matched.append((row["path"], row["lane_host"] if "lane_host" in row.keys() else None))
    except (SdDbError, sqlite3.Error, OSError) as error:
        raise LaneUnknown(
            f"Cannot read the lane host for {repository}: {error}. Nothing was locked; "
            f"retry when the database answers.") from error
    hosts = {host for _, host in matched}
    path = matched[0][0] if matched else None
    if len(hosts) > 1:
        rows = ", ".join(f"{clone} {host or 'hub'}" for clone, host in matched)
        raise LaneUnknown(
            f"The clones of {repository} name different lane hosts: {rows}. Nothing was locked.\n"
            f"Move the lane once to set every clone: dashboard, GitHub, Repos, Move lane.")
    host = hosts.pop() if hosts else None
    hub = served_by(database) is None
    if not (host == this_host() if host is not None else hub):
        return False, host, path
    if hub:
        _fence(connection, repository, path)
    return True, host, path


def _fence(connection, repository: str, path: str | None) -> None:
    """Refuse a lane on this machine's own database unless it holds the hub role (hub failover, D5).

    A returning old hub still has its database, so every lane it would run
    from it merges from a stale queue: a NULL host and one that names it alike.
    """
    from .hub import role

    found = role(connection)
    if not found.refuses:
        return
    if found.state == "elsewhere":
        raise LaneElsewhere(repository, found.holder, path, fenced=found.reason)
    raise LaneUnknown(
        f"Cannot tell whether this machine is the hub, so the lane for {repository} does not run here: "
        f"{found.reason}. Nothing was locked.")


def hosts_lane(connection, database, repository: str) -> bool:
    """Whether this machine runs `repository`'s lane (sd:3075).

    True when `repo.lane_host` names this machine, or when it is NULL and this
    machine is the hub (`served_by(database)` is None). Raises `LaneUnknown`
    when it cannot tell.
    """
    return _lane(connection, database, repository)[0]


def _owner(database: Path, repository: str) -> None:
    """Refuse unless this machine runs `repository`'s lane, read on a fresh connection."""
    try:
        connection = connect(database, write=False)
    except (SdDbError, sqlite3.Error, OSError) as error:
        raise LaneUnknown(
            f"Cannot open the database to read the lane host for {repository}: {error}. "
            f"Nothing was locked; retry when the database answers.") from error
    try:
        hosted, host, registered = _lane(connection, database, repository)
    finally:
        connection.close()
    if not hosted:
        raise LaneElsewhere(repository, host, registered)


def _lock_directory(database: Path) -> Path:
    """Beside the database on the hub; on a satellite that hosts a lane, `$XDG_STATE_HOME/sd/ship-locks/`.

    Only a repository's lane host takes its lock, so one machine-local lock is enough.
    """
    if served_by(database) is None:
        return Path(database).parent / LOCK_DIRECTORY
    state = os.environ.get("XDG_STATE_HOME", "")
    if not os.path.isabs(state):
        state = str(Path(getattr(database, "sd_home", None) or Path.home()) / ".local" / "state")
    return Path(state) / "sd" / LOCK_DIRECTORY


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_holder(path: Path) -> dict | None:
    """The advisory record in a ship lock file, or None when it holds none.

    The flock is the lock; this record only names who took it. `alive` says
    whether its pid still runs: a record whose pid is gone is what a killed
    holder leaves, and it names nobody. A reused pid can make a stale record
    read as alive; the record is a hint for a person, never a hold.
    """
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        raw = os.read(descriptor, HOLDER_BYTES + 1)
    finally:
        os.close(descriptor)
    try:
        record = json.loads(raw) if 0 < len(raw) <= HOLDER_BYTES else None
    except ValueError:
        return None
    if not isinstance(record, dict) or type(record.get("pid")) is not int or record["pid"] <= 0:
        return None
    age = None
    try:
        age = max(0, int(time.time() - datetime.fromisoformat(record["started_at"]).timestamp()))
    except (KeyError, TypeError, ValueError):
        pass
    fields = ("pid", "command", "item", "review", "repository", "started_at")
    return {**{name: record.get(name) for name in fields}, "age_seconds": age, "alive": _alive(record["pid"])}


def _holder_text(record: dict | None) -> str:
    if record is None or not record["alive"]:
        return "holder not recorded"
    parts = [f"pid {record['pid']}"]
    if record.get("command"):
        parts.append(str(record["command"]))
    if record.get("item") is not None and f"--item {record['item']}" not in str(record.get("command") or ""):
        parts.append(f"item {record['item']}")
    if record.get("review"):
        parts.append(f"review {record['review']}")
    if record["age_seconds"] is not None:
        parts.append(f"held {record['age_seconds']}s")
    return ", ".join(parts)


def lock_files(database: Path) -> list[dict]:
    """Every ship lock file, as held, stale or idle; nothing here removes one.

    A lock file is a flock target and stays after its holder ends, so a file
    is not a hold (sd:1940). `held` means its record names a live pid; `stale`
    means the record names a pid that is gone; `idle` means no record.
    """
    directory = _lock_directory(database)
    if not directory.is_dir():
        return []
    entries = []
    for path in sorted(directory.glob("*.lock")):
        record = read_holder(path)
        state = "idle" if record is None else "held" if record["alive"] else "stale"
        entries.append({"path": str(path), "state": state, **(record or {})})
    return entries


def held_locks(database: Path) -> list[dict]:
    """The ship locks a live process holds, for the status readers."""
    return [{key: value for key, value in entry.items() if key not in ("state", "alive")}
            for entry in lock_files(database) if entry["state"] == "held"]


def _write_holder(descriptor: int, record: dict) -> None:
    """Replace the record in place; the flock is on this inode, so no rename."""
    data = json.dumps(record, sort_keys=True).encode()[:HOLDER_BYTES]
    os.ftruncate(descriptor, 0)
    os.pwrite(descriptor, data, 0)


@contextmanager
def repository_lock(database: Path, repository: str, *, holder: dict | None = None, wait: float = 0):
    """Serial per remote across clones; never lock or alter an operator checkout.

    Only the repository's lane host takes it (sd:3075, `hosts_lane`): any
    other machine raises `LaneElsewhere`, and uncertain ownership raises
    `LaneUnknown`; both lock nothing. Ownership is read before the flock and
    again once it is held, so a ship that waited through a lane move refuses.
    """
    # sd:3075: only the lane host takes the lock; any other machine refuses before it locks.
    _owner(database, repository)
    with repository_flock(database, repository, holder=holder, wait=wait,
                          held_then=lambda: _owner(database, repository)):
        yield


@contextmanager
def repository_flock(database: Path, repository: str, *, holder: dict | None = None, wait: float = 0,
                     held_then=None):
    """The flock alone, on this machine; `repository_lock` adds the lane-host reads.

    Under the flock, the holder writes pid, command, item or review, repository
    and start time into the lock file, and clears it on release. A refusal
    reads it back. `wait` seconds block on the flock, polled every
    WAIT_POLL_SECONDS, then refuse as `wait=0` refuses at once. `held_then`
    runs once the flock is held; a raise releases it. The key is the
    repository lower-cased, as GitHub compares names. The hub's lock file sits
    beside the database; a satellite host's under its state folder.
    `repos.set_lane_host` holds it while it moves a lane (sd:3075).
    """
    if wait < 0:
        raise WorkflowError("ship lock wait must be zero or more seconds")
    directory = _lock_directory(database)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / (hashlib.sha256(repository.lower().encode()).hexdigest() + ".lock")

    def held() -> str:
        waited = f"; waited {wait:g}s" if wait else ""
        return f"{HELD} ({_holder_text(read_holder(path))}){waited}; retry after it finishes"

    with runner_journal.lock(path, blocking=False, noun="ship", error=WorkflowError, held=held,
                             wait=wait, poll=WAIT_POLL_SECONDS) as descriptor:
        if held_then is not None:
            held_then()
        given = holder or {}
        record = {"pid": os.getpid(), "repository": repository, "started_at": now(),
                  "command": given.get("command") or " ".join([Path(sys.argv[0]).name, *sys.argv[1:]])[:512],
                  "item": given.get("item"), "review": given.get("review")}
        _write_holder(descriptor, record)
        try:
            yield
        finally:
            os.ftruncate(descriptor, 0)
