"""Which host holds which registered checkout (sd:13614).

Each machine's `sd services list --record` job lists the registered checkouts on its disk in its machine reading,
the `machine-health:<host>` heartbeat. Health's Missing checkouts area and `repo remove` (P8) read those lists here:
a repository is missing only when this machine's disk and every other host's fresh reading leave it out.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

from .repos import registered

#: A machine's health reading, one heartbeat per host (sd:9757); it lists the checkouts it holds (sd:13614).
MACHINE_PREFIX = "machine-health:"


def present_here(connection: sqlite3.Connection) -> list[str]:
    """The registered repositories with a checkout on this machine, by row key.

    A key that is no path (`owner/name`) names no checkout and is left out.
    """
    return [row["path"] for row in registered(connection)
            if str(row["path"]).startswith(("~", "/")) and Path(os.path.expanduser(row["path"])).is_dir()]


def items_of(connection: sqlite3.Connection, key: str) -> list[sqlite3.Row]:
    """Every item that names repo `key`, as `id` and `status`, oldest first: what a prune of it must account for."""
    return connection.execute("SELECT id, status FROM item WHERE repo = ? ORDER BY id", (key,)).fetchall()


#: How long a machine reading answers when it names no interval: the job's default (`sd services list --record`).
READING_SECONDS = 3600
#: How far a host's clock may run ahead of this one: a reading dated less than this after a registration may have
#: been taken before it, whatever the clock here says by now (lane review of build/sd-3787).
CLOCK_SKEW_SECONDS = 3600


def _when(stamp: Any) -> Any:
    from datetime import datetime

    return datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))


def unlisted_since(connection: sqlite3.Connection, read_at: Any) -> set[str]:
    """The registered repo keys a reading taken at `read_at` could not list: those registered or re-registered
    after it, or whose times do not read. A host that registered and cloned one since its reading has not listed it
    yet, so its silence about one of these proves no absence (sd:13614 review round 4). A re-registration keeps
    `created_at` and moves `updated_at` (`writes.upsert_repo`), so the later of the two counts (lane review). Two
    hosts' clocks differ, so only a reading more than `CLOCK_SKEW_SECONDS` later answers."""
    from datetime import timedelta

    keys = set()
    for row in connection.execute("SELECT path, created_at, updated_at FROM repo"):
        try:
            registered_at = max(_when(row["created_at"]), _when(row["updated_at"]))
            if registered_at + timedelta(seconds=CLOCK_SKEW_SECONDS) < _when(read_at):
                continue
        except (TypeError, ValueError, OverflowError):
            pass
        keys.add(row["path"])
    return keys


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


def checkout_readings(connection: sqlite3.Connection, now: str
                      ) -> tuple[dict[str, list[str]], dict[str, str], dict[str, str]]:
    """`({host: [repo key, ...]}, {host: why}, {host: stamp})`: the checkouts each host's newest machine reading
    lists, at any age, then the hosts that cannot answer for a checkout they leave out, and why, then when each
    listing host read. A reading that lists none (one from before sd:13614, or one not parsed) cannot answer, nor
    can one older than its interval or dated after `now`: the host may have cloned since, so its silence proves no absence. Nor can a
    reading answer for a repo registered after it (`unlisted_since`). A host the database names with no reading
    (`known_hosts`) cannot answer either: the hosts are never taken from the readings alone.
    """
    from .usage import newest_heartbeats

    read_at: dict[str, str] = {}
    listed: dict[str, list[str]] = {}
    unread: dict[str, str] = {}
    for host, (stamp, body) in sorted(newest_heartbeats(connection, MACHINE_PREFIX).items()):
        reading = body if isinstance(body, dict) else {}
        keys = reading.get("checkouts")
        if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
            unread[host] = f"{host}'s machine reading lists no checkouts"
            continue
        listed[host] = keys
        read_at[host] = stamp
        try:
            interval = int(reading.get("interval_seconds") or READING_SECONDS)
            age = (_when(now) - _when(stamp)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            unread[host] = f"{host}'s machine reading of {stamp} has no readable time"
            continue
        if age > interval:
            unread[host] = f"{host}'s machine reading of {stamp} is older than its interval of {interval} s"
        elif age < 0:
            # A clock ahead of this one may date a list taken before a registration after it (lane review).
            unread[host] = f"{host}'s machine reading of {stamp} is dated after now ({now})"
    for host in known_hosts(connection) - {*listed, *unread}:
        unread[host] = f"{host} has recorded no machine reading"
    return listed, unread, read_at


def checkout_hosts(connection: sqlite3.Connection, here: str, now: str
                   ) -> tuple[dict[str, list[str]], dict[str, str], list[str]]:
    """`({repo key: [host, ...]}, {host: why}, [host, ...])`: the hosts holding each registered checkout, this one
    (`here`) read live and every other from its newest fresh machine reading; then the other hosts that cannot
    answer (`checkout_readings`), whose stale list counts for nothing here; then the other hosts whose reading
    answered, from the same read. A host whose reading predates a repo's registration counts as holding it: it
    may have cloned it since (`unlisted_since`).
    """
    held: dict[str, list[str]] = {row["path"]: [] for row in registered(connection)}
    for key in present_here(connection):
        held[key].append(here)
    listed, unread, read_at = checkout_readings(connection, now)
    unread.pop(here, None)
    for host, keys in listed.items():
        if host == here or host in unread:
            continue
        for key in {*keys, *unlisted_since(connection, read_at[host])}:
            if key in held:
                held[key].append(host)
    return held, unread, sorted({*listed} - {here, *unread})
