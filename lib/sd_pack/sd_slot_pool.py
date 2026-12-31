"""One flock pool, for the gate's slots and the review's (sd:13645).

A slot is a kernel `flock` on `<dir>/slot.N.lock`: the kernel drops it when
its holder dies, so no waiter judges a holder dead. The holder writes its pid
into the lock file and `slot.N.info` beside it names it; both are hints for a
waiting line, never evidence. `sd_gate_slots` adds its queue, load rule and
lane markers on top; `sd_review_slots` takes the first free slot.

The kernel lock stays the local truth. `mirror_slots` copies who holds each pool
into one overwriting `heartbeat` row per host, `slots:<host>`, when a gate slot
is taken or given back (a review writes none), so Health sees
the fleet; it is best effort and bounded, and a hub outage never blocks a
slot taken or given back.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import pathlib
import socket
import sys
import threading
import time
from typing import Any, Callable, Iterator, Mapping

# The pool's primitives live in `sd_gate_slots`, which stays stdlib only; one definition for both pools.
from sd_gate_slots import (  # noqa: F401 - re-exported for `sd_review_slots`
    SPECULATIVE_VARIABLE,
    as_time,
    claim_slot,
    directory,
    keep_taken_slot,
    open_slot_files,
    read_holders,
    try_lock,
    utc_stamp,
    write_info,
)

#: The mirror's bounds: holders kept per pool, characters per label, and seconds a caller waits for the write.
MIRROR_HOLDERS = 16
MIRROR_LABEL = 120
MIRROR_SECONDS = 2.0
MIRROR_PREFIX = "slots:"
#: The variables that point a pool at a private directory; such a pool is not the machine's, and mirrors nothing.
PRIVATE = ("SD_GATE_SLOTS_DIR", "SD_REVIEW_SLOTS_DIR")


# -- one slot free of speculation (sd:16560) ----------------------------------------------------------------------
# Two speculative gates started before the claimed entry's prepare queued. They held both slots through its review,
# and its own gate waited.

#: In the gate's slot folder; every lane whose claimed entry runs holds it shared, and the kernel drops a dead one's.
ENTRY_LOCK = "entry.lock"


@contextlib.contextmanager
def entry_runs(environ: Mapping[str, str]) -> Iterator[None]:
    """Keep one gate slot free of speculation while a lane's claimed entry runs.

    A lock that cannot be opened reserves nothing, with a warning: no lane run fails for the want of load control.
    """
    path, fd = directory(environ) / ENTRY_LOCK, None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        fcntl.flock(fd, fcntl.LOCK_SH)
    except OSError as error:
        sys.stderr.write(f"warning: cannot hold {path} ({error}); no slot stays free of speculation\n")
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)


def entry_running(where: pathlib.Path) -> bool:
    """Whether a lane holds `ENTRY_LOCK` in `where`; one that cannot be opened reserves nothing."""
    try:
        fd = os.open(where / ENTRY_LOCK, os.O_RDWR)
    except OSError:
        return False
    try:
        return not try_lock(fd)
    finally:
        os.close(fd)


def speculation_hold(slots: int, environ: Mapping[str, str],
                     room: Callable[[str, list[str]], str]) -> Callable[[str, list[str]], str]:
    """`room`, a gate's own admission check, behind the free slot's rule when `environ` marks the gate speculative.

    Any gate that holds a slot counts, a builder's or a sibling lane's too: the entry needs one that is free.
    The queue asks its head alone, under its one lock, so no two speculative gates pass on one count.
    """
    if environ.get(SPECULATIVE_VARIABLE) != "1":
        return room
    where = directory(environ)

    def spare_slot_room(head: str, holding: list[str]) -> str:
        held = sum(holder["slot"] <= slots for holder in read_holders(where))  # a lowered cap leaves higher ones
        if held + 1 >= slots and entry_running(where):
            return "one slot stays free of speculation while a lane's entry runs"
        return room(head, holding)
    return spare_slot_room


# -- the mirror ---------------------------------------------------------------------------------------------------


def _pools(environ: Mapping[str, str]) -> dict[str, pathlib.Path]:
    import sd_gate_slots  # noqa: PLC0415 - each imports this module
    import sd_review_slots  # noqa: PLC0415

    return {"gate": sd_gate_slots.directory(environ), "review": sd_review_slots.review_slot_directory(environ)}


def _line(value: Any) -> str:
    """One bounded line of text: whitespace folded, cut at `MIRROR_LABEL`."""
    text = " ".join(str(value or "").split())
    return text if len(text) <= MIRROR_LABEL else text[:MIRROR_LABEL - 3] + "..."


def slot_summary(environ: Mapping[str, str], host: str) -> dict:
    """What `mirror_slots` writes: per pool, its holders (at most `MIRROR_HOLDERS`, each line bounded) and how many more."""
    pools: dict[str, Any] = {}
    for name, where in _pools(environ).items():
        held = read_holders(where) if where.is_dir() else []
        pools[name] = {"held": [{"slot": row["slot"], "pid": row["pid"], "label": _line(row["label"]),
                                 "since": row["since"]} for row in held[:MIRROR_HOLDERS]],
                       "more": max(0, len(held) - MIRROR_HOLDERS)}
    return {"host": _line(host), "at": utc_stamp(time.time()), "pools": pools}


def _default_mirror(environ: Mapping[str, str]) -> bool:
    """Whether a slot taken or given back mirrors by itself: only the machine's pools, not a private directory."""
    return not any(environ.get(name) for name in PRIVATE)


def _write(connection: Any, environ: Mapping[str, str], host: str) -> None:
    """Replace `slots:<host>` with this moment's summary; with no `connection`, the machine's database, if it has one."""
    body = slot_summary(environ, host)
    if connection is not None:
        _replace(connection, host, body)
        return
    import sd_lib  # noqa: PLC0415 - optional: no library is no mirror

    module = sd_lib.import_sd_db().module
    if module is None:
        return
    from sd_db import database, hub, remote  # noqa: PLC0415

    home = environ.get("HOME")
    named = hub.read(home)
    if named is None:
        target = database.default_path(home)
        if not target.exists():  # a machine with no database creates none
            return
        connection = database.connect(target)
    else:
        # Dialled here, not through `Hub.open`: its `on_mismatch` hook re-execs the process (`sd_lib`), which a
        # mirror thread inside a gate must never do. A mismatch is this write's error, one stderr line.
        connection = remote.connect(named.host, named.port, None, token=named.token, write=True,
                                    busy_timeout=database.BUSY_TIMEOUT, timeout=hub.CONNECT_TIMEOUT,
                                    answer_timeout=hub.ANSWER_TIMEOUT + database.BUSY_TIMEOUT / 1000,
                                    address=named.address)
    try:
        _replace(connection, host, body)
    finally:
        connection.close()


def _replace(connection: Any, host: str, body: dict) -> None:
    import sd_lib  # noqa: PLC0415

    sd_lib.import_sd_db()
    from sd_db import writes  # noqa: PLC0415

    writes.replace_state(connection, "heartbeat", key=MIRROR_PREFIX + _line(host), body=body)


def mirror_slots(environ: Mapping[str, str], *, connection: Any = None, host: str | None = None) -> None:
    """Best effort: write who holds each pool, waiting at most `MIRROR_SECONDS`; a failure is one stderr line.

    With `connection` the write runs here (a sqlite connection belongs to its thread). Without one it runs on a
    daemon thread against the machine's database, and only for the machine's pools (`_default_mirror`).
    """
    name = host or socket.gethostname()
    if connection is not None:
        _write(connection, environ, name)
        return
    if not _default_mirror(environ):
        return

    def _work() -> None:
        try:
            _write(None, environ, name)
        except Exception as error:  # noqa: BLE001 - the mirror is reporting; the slot is the work
            print(f"warning: slot mirror not written: {type(error).__name__}: {error}", file=sys.stderr)

    worker = threading.Thread(target=_work, name="slot mirror", daemon=True)
    worker.start()
    worker.join(MIRROR_SECONDS)
