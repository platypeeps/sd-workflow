"""Run sweep: one click runs a realm's standard sweep, headless, end to end. Two realms (`REALMS`), work and personal
(sd:5096, sd:5097), on the Tasks page's Work and Personal views: `realm_sweep run <realm>` from this checkout. It
leaves a brief, sd followups and Gmail drafts, and commits to no repository.

This module only starts a run and reads it back, as `adversarial` starts the gate. `start` answers
`POST /api/tasks/sweep {"realm"}` in two steps, and answers 202 at once:

1. The realm's lock, `<state>/lock`, taken without waiting: a second start of that realm while a run holds it is a 409
   naming when it started. Each realm has its own state folder, so the Work and Personal sweeps may run together.
2. The runner, `REALM_RUNNER`, in a session of its own, holding the lock's descriptor, so the lock is released only when
   the run exits. Its stdout and stderr go to `<state>/start.log`: a run that dies before it writes its record leaves
   its reason there.

`status` answers `GET /api/tasks/sweep/status` (and `/api/tasks`' `sweeps`) with `realm_sweep.status`, read in process,
plus whether this dashboard's lock is held. A start newer than the record's own start, with the lock free, means the
run ended without a record of its own: that reads `failed`, naming `start.log`, never the older run's outcome.

`state_dir`, `spawn`, `_held` and `_judged` name no realm: a plugin page's own sweep, such as the hoa plugin's, runs
through them (sd:14967), as the research plugin's experiments do through `spawn`.
"""

from __future__ import annotations

import datetime
import fcntl
import os
import subprocess
import sys
import threading
from pathlib import Path

__all__ = ["REALMS", "REALM_RUNNER", "request_realm", "spawn", "start", "state_dir", "status"]

REALMS = ("work", "personal")
#: The Work and Personal runner, before its `run <realm>`; it runs from `DASHBOARD`.
REALM_RUNNER = (sys.executable, "-m", "sd_dashboard.realm_sweep")
DASHBOARD = Path(__file__).resolve().parent.parent


def state_dir(realm: str) -> Path:
    """`st_state_dir <realm>-sweep`: what the dashboard's starts, and the Work and Personal runs, write."""
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / "system" / f"{realm}-sweep"


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _environment() -> dict:
    """The server's environment, with `~/.local/bin` on PATH: the run calls `sd` and `sd-ship`, which install there,
    and the LaunchAgent's PATH (`runtime.LAUNCH_PATH`) may not hold that folder."""
    environment = dict(os.environ)
    local = str(Path.home() / ".local" / "bin")
    parts = environment.get("PATH", "").split(":")
    if local not in parts:
        environment["PATH"] = ":".join([part for part in parts if part] + [local])
    return environment


def _command(realm: str) -> str:
    """The run's command as the page shows it."""
    return f"python3 -m sd_dashboard.realm_sweep run {realm}"


def start(realm: str):
    """Steps 1 and 2: `(202, {"started", "repo", "command"})`, or `(409, {"error"})` while a run holds the lock."""
    return spawn(state_dir(realm), DASHBOARD, [*REALM_RUNNER, "run", realm], _command(realm), f"A {realm} sweep")


def spawn(state: Path, place: Path, argv: list[str], command: str, what: str, prepare=None):
    """Steps 1 and 2, for any headless run: `state`'s lock without waiting, then `argv` in `place`, in its own session,
    holding the lock. `prepare()` runs under the lock before the start, so a refused start writes nothing of its own.
    `what` names the run in the 409 (`A work sweep`); the research plugin starts its runs here too (sd:5296)."""
    state.mkdir(parents=True, exist_ok=True)
    handle = open(state / "lock", "a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.seek(0)
            return 409, {"error": f"{what} is already running (started {handle.read().strip() or 'at an unknown time'}); "
                                  f"one runs at a time. Wait for it to end, then start the next."}
        started = _now()
        handle.seek(0)
        handle.truncate()
        handle.write(started)
        handle.flush()
        if prepare is not None:
            prepare()
        with open(state / "start.log", "w", encoding="utf-8") as log:
            log.write(f"{started} {command} in {place}\n")
            log.flush()
            # SD_RUN_LOCK_FD names the held lock, so a runner can hand it to its own children (hoa_download).
            from . import runner_environment
            runner = subprocess.Popen(argv, cwd=str(place),
                                      stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                      pass_fds=(handle.fileno(),), start_new_session=True,
                                      env=runner_environment(_environment()) | {"SD_RUN_LOCK_FD": str(handle.fileno())})
        # Reaped here when it ends, so a long-lived server keeps no zombie; a restart hands it to launchd instead.
        threading.Thread(target=runner.wait, name=what, daemon=True).start()
        return 202, {"started": started, "repo": str(place), "command": command}
    finally:
        handle.close()


def request_realm(values: dict):
    """`POST /api/tasks/sweep`'s checks: one field, `realm`, work or personal."""
    realm = values.get("realm")
    if set(values) != {"realm"} or realm not in REALMS:
        raise ValueError("Run sweep takes one field, realm: work or personal.")
    return lambda connection: start(realm)


def _held(state: Path, name: str = "lock") -> str | None:
    """The lock's start time while a run holds it, else None. A lock file not there is not held. `name` is another
    lock in `state`, such as a Work or Personal run's own `sweep.lock`."""
    try:
        handle = open(state / name, encoding="utf-8")
    except FileNotFoundError:
        return None
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return handle.read().strip() or "an unknown time"
        fcntl.flock(handle, fcntl.LOCK_UN)
        return None


def _since(text) -> datetime.datetime | None:
    try:
        return datetime.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


def status(realm: str) -> dict:
    """The sweep's state for the page: `running`, `last` (the record), `error`, `command`, `repo`, `start_log`."""
    from . import realm_sweep

    state = state_dir(realm)
    out = {"running": False, "last": None, "error": "", "command": _command(realm), "repo": str(DASHBOARD),
           "start_log": str(state / "start.log")}
    try:
        record = realm_sweep.status(realm)
    except (OSError, ValueError) as error:
        record, out["error"] = None, f"{state / 'last.json'} did not read: {error}"
    return _judged(out, state, record)


def _judged(out: dict, state: Path, record: dict | None) -> dict:
    """`out` with `running` and `last`: a start of ours newer than the record's, with the lock free, reads failed."""
    out["running"] = bool(_held(state)) or bool(record and record.get("running"))
    try:
        began = (state / "lock").read_text(encoding="utf-8").strip()
    except OSError:
        began = ""
    ours, theirs = _since(began), _since((record or {}).get("started") or "")
    if not out["running"] and ours and (theirs is None or ours > theirs) and not out["error"]:
        record = {"state": "failed", "started": began, "exit": None, "log": out["start_log"],
                  "reason": f"the sweep started at {began} ended without a record of its own; see {out['start_log']}"}
    out["last"] = record
    return out
