"""One flock pool, for the gate's slots and the review's (sd:13645).

A slot is a kernel `flock` on `<dir>/slot.N.lock`: the kernel drops it when
its holder dies, so no waiter judges a holder dead. The holder writes its pid
into the lock file and `slot.N.info` beside it names it; both are hints for a
waiting line, never evidence. `sd_gate_slots` adds its queue, load rule and
lane markers on top; `sd_review_slots` takes the first free slot.

The kernel lock stays the local truth. `mirror_slots` copies who holds each pool
into one overwriting `heartbeat` row per host, `slots:<host>`, so Health sees
the fleet; it is best effort and bounded, and a hub outage never blocks a
slot taken or given back.
"""

from __future__ import annotations

import datetime
import fcntl
import json
import os
import pathlib
import re
import socket
import sys
import threading
import time
from typing import Any, Mapping, TextIO

#: The most digits a pid read back from a lock file may have (as `sd_gate_slots.parse_count`).
MAX_DIGITS = 18
#: The mirror's bounds: holders kept per pool, characters per label, and seconds a caller waits for the write.
MIRROR_HOLDERS = 16
MIRROR_LABEL = 120
MIRROR_SECONDS = 2.0
MIRROR_PREFIX = "slots:"
#: The variables that point a pool at a private directory; such a pool is not the machine's, and mirrors nothing.
PRIVATE = ("SD_GATE_SLOTS_DIR", "SD_REVIEW_SLOTS_DIR")


def utc_stamp(seconds: float) -> str:
    return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def as_time(value: object) -> float | None:
    """`value` as a time when it is a number a float holds, else None: float() of an int past 308 digits raises."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value)
    except OverflowError:
        return None


def try_lock(fd: int) -> bool:
    """True when this call took the lock on `fd`'s open file without waiting."""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def write_info(lock: pathlib.Path, pid: int, label: str, cwd: str) -> None:
    """`slot.N.info` beside the lock: who holds it, for `status`. Only a hint, as the pid is."""
    info = lock.with_suffix(".info")
    try:
        partial = info.with_name(f"{info.name}.{os.getpid()}")
        partial.write_text(json.dumps({"pid": pid, "label": label, "cwd": cwd, "since": time.time()}),
                           encoding="utf-8")
        os.replace(partial, info)
    except OSError:
        pass


def open_slot_files(where: pathlib.Path, slots: int) -> list[TextIO]:
    """`slot.1.lock` to `slot.<slots>.lock` under `where`, opened; raises `OSError` with none left open."""
    where.mkdir(parents=True, exist_ok=True)
    handles: list[TextIO] = []
    try:
        for number in range(1, slots + 1):
            handles.append(open(where / f"slot.{number}.lock", "a"))
    except OSError:
        for handle in handles:
            handle.close()
        raise
    return handles


def keep_taken_slot(handles: list[TextIO], taken: int | None) -> TextIO | None:
    """Close every handle but the taken one, and return that one."""
    for index, handle in enumerate(handles):
        if index != taken:
            handle.close()
    return handles[taken] if taken is not None else None


def claim_slot(handle: TextIO, lock: pathlib.Path, label: str) -> None:
    """Name this process as the holder: its pid in the lock file, its label in `slot.N.info`."""
    try:
        handle.truncate(0)
        handle.write(f"{os.getpid()}\n")
        handle.flush()
    except OSError:
        pass
    write_info(lock, os.getpid(), label, os.getcwd())


def read_holders(where: pathlib.Path) -> list[dict]:
    """Who holds each slot under `where`; the gate calls it under `queue.lock`, so no admission races the probe.

    A slot is held exactly when this process cannot lock it. Its label shows
    only when `slot.N.info` names the pid the lock file names, so a holder
    that wrote no info never shows an earlier holder's label.
    """
    holders = []
    numbers = {int(match.group(1)) for path in where.glob("slot.*.lock")
               if (match := re.fullmatch(r"slot\.([0-9]+)\.lock", path.name))}
    for number in sorted(numbers):
        lock = where / f"slot.{number}.lock"
        try:
            fd = os.open(lock, os.O_RDWR)
        except OSError:
            continue
        try:
            if try_lock(fd):
                fcntl.flock(fd, fcntl.LOCK_UN)
                continue
            text = lock.read_text(encoding="utf-8", errors="replace").split()
            pid = (int(text[0].lstrip("0") or "0") if text and text[0].isascii() and text[0].isdigit()
                   and len(text[0].lstrip("0")) <= MAX_DIGITS else None)
            try:
                info = json.loads(lock.with_suffix(".info").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                info = {}
            if not isinstance(info, dict) or info.get("pid") != pid:
                info = {}
            since = as_time(info.get("since"))
            if since is None:
                since = lock.stat().st_mtime
            holders.append({"slot": number, "pid": pid, "label": info.get("label", ""),
                            "cwd": info.get("cwd", ""), "since": utc_stamp(since)})
        finally:
            os.close(fd)
    return holders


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
    target = module.default_path(environ.get("HOME"))
    if not target.exists():  # a machine with no database creates none
        return
    connection = module.connect(target)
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
