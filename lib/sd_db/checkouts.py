"""Which host holds which registered checkout (sd:13614).

Each machine's `sd services list --record` job lists the registered checkouts on its disk in its machine reading,
the `machine-health:<host>` heartbeat. Health's Missing checkouts area and `repo remove` (P8) read those lists here:
a repository is missing only when this machine's disk and every other host's fresh reading leave it out, each
reading of the registry row as it stands (`uncovered`): rows are compared, never two machines' clocks.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

from .repos import registered

#: A machine's health reading, one heartbeat per host (sd:9757); it lists the checkouts it holds (sd:13614).
MACHINE_PREFIX = "machine-health:"


def present_here(connection: sqlite3.Connection, rows: list[sqlite3.Row] | None = None) -> list[str]:
    """The registered repositories with a checkout on this machine, by row key: of `rows`, else of the registry.

    A key that is no path (`owner/name`) names no checkout and is left out, and so is a directory with no `.git`
    (sd:15011): a folder in a checkout's place is none. A linked worktree's `.git` is a file, and counts.
    """
    return [row["path"] for row in (registered(connection) if rows is None else rows)
            if str(row["path"]).startswith(("~", "/")) and (Path(os.path.expanduser(row["path"])) / ".git").exists()]


def listing(connection: sqlite3.Connection) -> tuple[list[str], dict[str, list]]:
    """`(checkouts, registry)`: the checkouts on this disk and the registry they were read against, from one read,
    `{repo key: [rowid, created_at, updated_at]}`: a registration or re-registration after it changes a repo's
    entry, so the reading answers for none it did not read."""
    rows = list(connection.execute("SELECT rowid, * FROM repo ORDER BY path"))
    return present_here(connection, rows), {row["path"]: [row["rowid"], row["created_at"], row["updated_at"]]
                                            for row in rows}


def uncovered(connection: sqlite3.Connection, reading: Any) -> set[str]:
    """The registered repo keys `reading` cannot answer for: each whose row it did not read as it stands now,
    being registered, re-registered or changed since, or all when it records no registry. The registry rows are
    compared, never two machines' clocks (lane review at f269a2b8c)."""
    mark = reading.get("registry") if isinstance(reading, dict) else None
    mark = mark if isinstance(mark, dict) else {}
    return {row["path"] for row in connection.execute("SELECT rowid, path, created_at, updated_at FROM repo")
            if mark.get(row["path"]) != [row["rowid"], row["created_at"], row["updated_at"]]}


def items_of(connection: sqlite3.Connection, key: str) -> list[sqlite3.Row]:
    """Every item that names repo `key`, as `id` and `status`, oldest first: what a prune of it must account for."""
    return connection.execute("SELECT id, status FROM item WHERE repo = ? ORDER BY id", (key,)).fetchall()


#: How long a machine reading answers when it names no interval: the job's default (`sd services list --record`).
READING_SECONDS = 3600


def clock(connection: sqlite3.Connection) -> str:
    """Now on the database's clock, in `writes.now`'s shape: the hub's, over a remote connection too. A reading is
    stamped and aged on it, so no machine's own clock ages one (lane review: a satellite 2 h ahead read fresh)."""
    return connection.execute("SELECT strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now')").fetchone()[0]


def _when(stamp: Any) -> Any:
    from datetime import datetime

    return datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))


def known_hosts(connection: sqlite3.Connection) -> set[str]:
    """Every host the database names (sd:13614 lane review): each repo's lane host, and each host a machine reading,
    a build dispatcher's beat (`build-dispatch@<host>`) or a slot mirror (`slots:<host>`) is keyed by. Any of them
    may hold a checkout, whether or not it has recorded a reading. The slot mirror keys by the raw host name, so
    `ship.this_host`'s rule makes it the lane host name; a key with no name names no host.
    """
    from .build_base import HEARTBEAT
    from .reads import slot_heartbeats
    from .usage import newest_heartbeats

    hosts = {row[0] for row in connection.execute("SELECT DISTINCT lane_host FROM repo WHERE lane_host IS NOT NULL")}
    hosts.update(newest_heartbeats(connection, MACHINE_PREFIX), newest_heartbeats(connection, f"{HEARTBEAT}@"))
    hosts.update(str(key).partition(":")[2].split(".")[0].lower() for key, _, _ in slot_heartbeats(connection))
    return hosts - {""}


def checkout_readings(connection: sqlite3.Connection
                      ) -> tuple[dict[str, list[str]], dict[str, str], dict[str, set[str]]]:
    """`({host: [repo key, ...]}, {host: why}, {host: {repo key, ...}})`: the checkouts each host's newest machine
    reading lists, at any age, then the hosts that cannot answer for a checkout they leave out, and why, then the
    repos each listing host's reading cannot answer for (`uncovered`). A reading that lists none (one from before
    sd:13614, or one not parsed) cannot answer, nor can one older than its interval: the host may have cloned
    since, so its silence proves no absence. The age is read on the database's clock (`clock`), the one
    `record_reading` stamps with; a stamp ahead of it has no age and cannot answer. The age only withholds an answer; whether a reading saw a repo's
    registration is read from the registry it recorded. A host the database names with no reading (`known_hosts`)
    cannot answer either: the hosts are never taken from the readings alone.
    """
    from .usage import newest_heartbeats

    now = clock(connection)
    blind: dict[str, set[str]] = {}
    listed: dict[str, list[str]] = {}
    unread: dict[str, str] = {}
    for host, (stamp, body) in sorted(newest_heartbeats(connection, MACHINE_PREFIX).items()):
        reading = body if isinstance(body, dict) else {}
        keys = reading.get("checkouts")
        if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
            unread[host] = f"{host}'s machine reading lists no checkouts"
            continue
        listed[host] = keys
        blind[host] = uncovered(connection, reading)
        try:
            interval = int(reading.get("interval_seconds") or READING_SECONDS)
            age = (_when(now) - _when(stamp)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            unread[host] = f"{host}'s machine reading of {stamp} has no readable time"
            continue
        if age < 0:
            unread[host] = f"{host}'s machine reading of {stamp} is stamped ahead of the database clock, {now}"
        elif age > interval:
            unread[host] = f"{host}'s machine reading of {stamp} is older than its interval of {interval} s"
    for host in known_hosts(connection) - {*listed, *unread}:
        unread[host] = f"{host} has recorded no machine reading"
    return listed, unread, blind


def checkout_hosts(connection: sqlite3.Connection, here: str
                   ) -> tuple[dict[str, list[str]], dict[str, list[str]], dict[str, str], list[str]]:
    """`({repo key: [host, ...]}, {repo key: [host, ...]}, {host: why}, [host, ...])`: the hosts holding each
    registered checkout, this one (`here`) read live and every other from its newest fresh machine reading; then
    the hosts whose reading did not read the repo's current registration (`uncovered`), which may hold it whatever
    they list, and confirm nothing (sd:15020); then the other hosts that cannot answer (`checkout_readings`), whose
    stale list counts for nothing here; then the other hosts whose reading answered, from the same read.
    """
    held: dict[str, list[str]] = {row["path"]: [] for row in registered(connection)}
    unsure: dict[str, list[str]] = {key: [] for key in held}
    for key in present_here(connection):
        held[key].append(here)
    listed, unread, blind = checkout_readings(connection)
    unread.pop(here, None)
    for host, keys in listed.items():
        if host == here or host in unread:
            continue
        for key in held:
            if key in blind[host]:
                unsure[key].append(host)
            elif key in keys:
                held[key].append(host)
    return held, unsure, unread, sorted({*listed} - {here, *unread})
