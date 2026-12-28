"""The hub's RAM disk for the gate's and the tests' temp folders (sd:7557), when it is ready.

A machine's own setup may keep an HFS+ RAM disk at `ROOT`, the path `sd.tmp_disk` names, with FSEvents logging and
Spotlight off, and write `READY` there only after its remount (system sd:7092). Gate trees and test
runs made about 13k of 55k file writes in 30 s under the inherited `TMPDIR`, and fseventsd grew to 17 GB.

`temporary` is the one place both callers ask: `sd_gate_cache.worktree_place` (through `gate_temporary`)
and `tests/__init__.py`;
`reap_places` names where a gate start cleans up.
The disk is ready when `ROOT` is a mount point, holds `READY`, is writable and has `FREE` bytes free.
Any failed probe reads "not ready", never an error, and the inherited temp dir stays: a satellite has
no such disk. A temp dir already inside the disk, or inside an sd folder that names its owner's pid
(`OWNED`), stays too: a check's tests nest in its gate's folder, and a test's gate in its run's (sd:3032).

Dependency-free on purpose: `tests/__init__.py` loads it by path before anything else is imported.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import pathlib
import re
import shutil
import subprocess  # nosec B404
import sys
import tempfile
from collections.abc import Callable, Mapping
from os.path import ismount
from typing import TypeVar

_Made = TypeVar("_Made")



def configured_root(environ: Mapping[str, str]) -> pathlib.Path | None:
    """`sd.tmp_disk` from the machine config, as `sd_lib.machine_config_path` finds it (sd:11263): an absolute
    path, else None. The pack assumes no operator's volume, so with no disk named the feature is off."""
    home = environ.get("XDG_CONFIG_HOME") or str(pathlib.Path(environ.get("HOME") or pathlib.Path.home()) / ".config")
    try:
        loaded = json.loads((pathlib.Path(home) / "sd-ai-command-pack" / "config.json").read_text(encoding="utf-8"))
        value = loaded["config"]["sd"]["tmp_disk"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(value, str) or not os.path.isabs(value) or "\0" in value or "\n" in value:
        return None
    return pathlib.Path(value)


#: The RAM disk's mount point, read once at import; None, and every probe reads "not ready", when unset.
ROOT = configured_root(os.environ)
#: The marker the `tmpdisk` stage writes once the remount set both markers.
READY = ".tmpdisk-ready"
#: The free space the disk needs: a pack gate tree is about 220 MB, and the peak was 646 MB.
FREE = 1024 ** 3
#: The free space a gate for a head that may track a `Cargo.toml` needs: with no warm folder free, its cold
#: `target/` of about 4.5 GB goes into its worktree (sd:10972).
# ponytail: probed once at the gate's start; `volume_hold` holds it per running gate in one queue only.
RUST_FREE = 6 * 1024 ** 3
#: How long `gate_size` waits on `git ls-files`; past it the gate counts as a Rust one.
GIT_SECONDS = 15
#: Where an off-disk gate's folder goes when its temp dir is longer than `LONGEST` (sd:16257). `tempfile` makes the
#: folder there with a random name, for this user only.
SHORT = os.path.realpath("/tmp")  # nosec B108
#: The longest temp dir, in bytes, that leaves room for a unix socket: macOS allows a socket path 103, the gate's
#: folder and its `t` take up to 33, and tsx's `tsx-<uid>/<pid>.pipe` up to 30. launchd's per-user dir is 56.
LONGEST = 40
#: An sd folder that names its owner's pid: a gate's, a test run's (`tests/__init__.py`), or a review's prior report
#: (`lib/sd_pack/sd_ship_review.py`, sd:3059); `sd_gate_cache.reap_temporary` removes it once the pid is gone.
OWNED = re.compile(r"(?:sd-local-gate|sd-tests|sd-ship-verify)-([0-9]{1,9})-[a-z0-9_]+")


def disk_marked() -> bool:
    """Whether `ROOT` is mounted and holds `READY`, whatever its free space; a failed probe is False."""
    if ROOT is None:
        return False
    try:
        return ismount(ROOT) and (ROOT / READY).is_file()
    except (OSError, ValueError):
        return False


def low_note(folder: str | os.PathLike[str]) -> str:
    """What a failed gate's summary leads with when `folder`'s volume has under `FREE` bytes free, else "" (sd:11070).

    Three gates filled the gate volume and each ENOSPC read as a test failure. This is a measurement, never the
    check's text: a test can print a disk error, and the rerun reads `failed_steps`, which stay as they were.
    A failed probe is "".
    """
    try:
        free = shutil.disk_usage(folder).free
    except (OSError, ValueError):
        return ""
    return f"gate volume nearly full, {free // 1024 ** 2} MiB free: " if free < FREE else ""


#: A gate's folder directly in `ROOT`, named for its gate process's pid (`sd_gate_cache.GATE_FOLDER`).
GATE_FOLDER = re.compile(r"sd-local-gate-([0-9]{1,9})-[a-z0-9_]+")


def used_bytes(folder: pathlib.Path) -> int:
    """The bytes `folder`'s files take, as `du` counts them; links are not followed, an unreadable entry counts 0."""
    total = 0
    for top, folders, files in os.walk(folder):  # follows no link, and skips a folder it cannot read
        for name in (*folders, *files):
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(top, name)).st_blocks * 512
    return total


def gate_of(cwd: str) -> pathlib.Path | None:
    """The gate folder directly in `ROOT` whose worktree (`<gate folder>/tree`) holds `cwd`, or None."""
    if not cwd or ROOT is None:
        return None
    try:
        parts = pathlib.Path(cwd).resolve().relative_to(ROOT.resolve()).parts
    except (OSError, RuntimeError, ValueError):
        return None
    return ROOT / parts[0] if len(parts) > 1 and GATE_FOLDER.fullmatch(parts[0]) and parts[1] == "tree" else None


@functools.lru_cache(maxsize=256)
def gate_size(folder: pathlib.Path) -> int:
    """The room the gate in `folder` needs: `RUST_FREE` when its worktree (`<folder>/tree`) tracks a
    `Cargo.toml`, else `FREE` (sd:11441). A read that fails counts as a Rust gate, as `sd_gate_cache.worktree_place`
    counts one. A gate's folder name holds its pid and a random part and its head never moves, so one read a gate.
    """
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_CEILING_DIRECTORIES"] = str(folder)  # a tree that is no checkout reads no repository around it
    try:
        done = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(folder / "tree"),  # nosec B603 B607
                               "ls-files", "-z", "--deduplicate", "--", ":(glob)**/Cargo.toml"],
                              capture_output=True, timeout=GIT_SECONDS, check=False, env=env)
    except (OSError, subprocess.SubprocessError):
        return RUST_FREE
    return FREE if done.returncode == 0 and not done.stdout else RUST_FREE


def volume_hold(head: str, holding: list[str], size: Callable[[pathlib.Path], int] = gate_size) -> str:
    """Why the queue's head, run in `head`, may not start yet for room on `ROOT`, or "" when it may (sd:11100).

    Three gates started on a 20 GiB disk while it was nearly empty, then each grew and ENOSPC failed two.
    Free space at a start is no reservation, so each gate that holds a slot keeps its `size` less what its
    folder already takes, and the head starts when its own `size` is free beyond those holds (sd:11441: a
    pack gate needs `FREE`, a Rust one `RUST_FREE`). `holding` is the cwd
    of each slot holder in the head's own queue, and nothing else counts: a holder never waits, so no two
    gates wait on each other, where a gate in another queue, a nested gate's parent or a folder left on the
    disk could (review round 2). Only a head and a holder in a gate's worktree on the disk
    (`<gate folder>/tree`) count: a check run elsewhere, or a test's in a gate's `TMPDIR`, grows no gate
    there. With no such holder nothing waits, so a disk other files fill never stalls the queue; an unmarked
    disk or a failed probe holds nothing either.
    """
    own = gate_of(head) if disk_marked() else None
    if own is None:
        return ""
    # ponytail: walks each holder's folder at every poll of the head; keep a size per gate if it shows.
    running = {folder for cwd in holding if (folder := gate_of(cwd)) is not None and folder != own}
    try:
        free = shutil.disk_usage(ROOT).free  # type: ignore[arg-type]  # `own` read the disk marked
    except (OSError, ValueError):
        return ""
    if not running:
        return ""
    held = sum(max(0, size(folder) - used_bytes(folder)) for folder in running)
    need = size(own)
    if free - held >= need:
        return ""
    return (f"gate volume {free // 1024 ** 2} MiB free, {held // 1024 ** 2} MiB held for "
            f"{len(running)} running gate(s); a gate needs {need // 1024 ** 2} MiB")


def disk_ready(free: int = FREE) -> bool:
    """Whether `ROOT` is a mounted, marked, writable disk with `free` bytes free; a failed probe is False."""
    if ROOT is None:
        return False
    try:
        return disk_marked() and os.access(ROOT, os.W_OK) and shutil.disk_usage(ROOT).free >= free
    except (OSError, ValueError):
        return False


def within(path: os.PathLike[str] | str) -> bool:
    """Whether `path` resolves to `ROOT` or below it."""
    if ROOT is None:
        return False
    try:
        return pathlib.Path(path).resolve().is_relative_to(ROOT.resolve())
    except (OSError, RuntimeError, ValueError):
        return False


def owned_inside(path: os.PathLike[str] | str) -> bool:
    """Whether `path` lies in an `OWNED` folder: a gate's, a test run's or a review's."""
    return any(OWNED.fullmatch(part) for part in pathlib.Path(path).parts)


def reap_places(inherited: str) -> list[str]:
    """Where a gate start reaps: the disk when it is marked, whatever its free space, then `SHORT` and `inherited`.

    Only placing a folder needs room: a disk that dead gates filled is reaped, so the next gate lands on it
    again (sd:7557 review). A nested `inherited` reaps only itself, as `temporary` keeps it.
    """
    if within(inherited) or owned_inside(inherited):
        return [inherited]
    return list(dict.fromkeys([*([str(ROOT)] if disk_marked() else []), SHORT, inherited]))


def temporary(inherited: str | None = None) -> str:
    """Where an sd temp folder goes: `ROOT` when it is ready, else `inherited` (`tempfile.gettempdir()`).

    `inherited` stays when it already lies on the disk or in an `OWNED` folder, so a nested run stays
    inside the folder its parent cleans up.
    """
    inherited = inherited or tempfile.gettempdir()
    if within(inherited) or owned_inside(inherited) or not disk_ready():
        return inherited
    return str(ROOT)


def system_temporary() -> str | None:
    """The per-user system temp dir, whatever `TMPDIR` says, as macOS names it (`CS_DARWIN_USER_TEMP_DIR`);
    None where it names none or names one on the disk. Only macOS has the disk, so no fixed path stands in."""
    try:
        # A Python may register no name for it (the hub's 3.15 does not): 65537 is `_CS_DARWIN_USER_TEMP_DIR`
        # in macOS's <unistd.h>, the value `getconf DARWIN_USER_TEMP_DIR` reads (sd:7557 lane review).
        named = os.confstr(os.confstr_names.get("CS_DARWIN_USER_TEMP_DIR", 65537))
    except (ValueError, OSError):
        return None
    return os.path.normpath(named) if named and not within(named) else None


def gate_temporary(inherited: str, *, rust: bool) -> str | None:
    """Where a gate places its folder: `temporary`, but off the disk when it is not ready, or, for a head that
    may track a `Cargo.toml`, has less than `RUST_FREE` free (sd:10972): `inherited` as before, or, where it lies
    on the disk itself (a nested run's), the system's own temp dir (sd:7557 review). None, where the system names
    none: `tempfile`'s default.
    """
    placed = temporary(inherited)
    if within(placed) and not disk_ready(RUST_FREE if rust else FREE):
        return off_disk(inherited)
    return placed


def off_disk(inherited: str) -> str | None:
    """`inherited`, or the system's own temp dir where `inherited` lies on the disk; None: `tempfile`'s default."""
    return system_temporary() if within(inherited) else inherited


def socket_room(place: str | None) -> str | None:
    """`place`, or `SHORT` where `place` is too long for a unix socket under the check's `TMPDIR` (sd:16257).

    A place on the disk or in an `OWNED` folder stays, as its parent cleans it up; so does any place where a
    sandbox refuses `SHORT`.
    """
    if place is None or within(place) or owned_inside(place) or len(os.fsencode(place)) <= LONGEST:
        return place
    return SHORT if os.access(SHORT, os.W_OK) else place


def placed(make: Callable[[str | None], _Made], place: str | None, inherited: str) -> _Made:
    """`make(place)`, or `make(off_disk(inherited))` when `place` lies on the disk and making the folder there fails.

    The probe and the write are two steps: between them the system's `tmpdisk` stage may recycle the disk
    (EACCES) or detach it (ENOENT), and a gate start raised (sd:11002). An error off the disk still raises.
    """
    try:
        return make(place)
    except OSError as error:
        if place is None or not within(place):
            raise
        fallback = off_disk(inherited)
        print(f"sd tmpdisk: {place} refused a folder ({error.strerror or error}); using "
              f"{fallback or 'the default temp dir'} (sd:11002)", file=sys.stderr)
        return make(fallback)
