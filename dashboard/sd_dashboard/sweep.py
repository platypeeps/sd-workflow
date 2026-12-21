"""A detached run under one lock, for the realm and place pages, and the HOA sweep's last run.

`spawn` starts a headless run in the background: the state folder's `lock`, taken without waiting (a second start is a
409 naming when the first began), then the runner in a session of its own, holding the lock's descriptor, so the lock is
released only when the run exits. Its stdout and stderr go to `<state>/start.log`: a run that dies before it writes its
record leaves its reason there. `place_tiles`, `research_experiments` and the hoa, research and mail plugins start runs
with it.

`status` reads the HOA sweep's last run (sd:5095) for the execution journal, with the hoa checkout's `SCRIPT status
--json`, bounded by `SECONDS`, and whether this dashboard's lock is held; the hoa plugin starts it. A start newer than the
record's own start, with the lock free, means the run ended without a record of its own: that reads `failed`, naming
`start.log`, never the older run's outcome (`_judged`). The Work and Personal sweeps are the mail plugin's (sd:13652).
"""

from __future__ import annotations

import datetime
import fcntl
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

__all__ = ["COMMAND", "SCRIPT", "SECONDS", "spawn", "state_dir", "status"]

SCRIPT = "tools/sweep.py"
COMMAND = f"python3 {SCRIPT} run"
#: How long `SCRIPT status --json` may take before the read names it as not read.
SECONDS = 10
DASHBOARD = Path(__file__).resolve().parent.parent


def state_dir(realm: str = "hoa") -> Path:
    """`st_state_dir <realm>-sweep`: what a realm sweep's start and its run write."""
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


def spawn(state: Path, place: Path, argv: list[str], command: str, what: str, prepare=None):
    """Any headless run: `state`'s lock without waiting, then `argv` in `place`, in its own session,
    holding the lock. `prepare()` runs under the lock before the start, so a refused start writes nothing of its own.
    `what` names the run in the 409 (`A work sweep`); `research_experiments` starts its runs here too (sd:5296)."""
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


def _held(state: Path, name: str = "lock") -> str | None:
    """The lock's start time while a run holds it, else None. A lock file not there is not held. `name` is another
    lock in `state`, such as a run's own."""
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


def status(place: Path | None) -> dict:
    """The HOA sweep's state: `running`, `last` (the record), `error`, `command`, `repo`, `start_log`."""
    state = state_dir()
    out = {"running": False, "last": None, "error": "", "command": COMMAND, "repo": str(place or ""),
           "start_log": str(state / "start.log")}
    if place is None:
        out["error"] = "no checkout: no repo named hoa is registered"
        return out
    script = place / SCRIPT
    if not script.is_file():
        out["error"] = f"{SCRIPT} is not in the checkout"
        return out
    try:
        done = subprocess.run([sys.executable, str(script), "status", "--json"], cwd=place, capture_output=True,
                              text=True, timeout=SECONDS, check=False)
        record = json.loads(done.stdout) if done.returncode == 0 else None
        if record is not None and not isinstance(record, dict):
            raise TypeError("the status is not an object")
    except subprocess.TimeoutExpired:
        record, out["error"] = None, f"{SCRIPT} status ran past its {SECONDS} seconds"
    except OSError as error:
        record, out["error"] = None, f"{SCRIPT} status did not start: {error}"
    except (ValueError, TypeError) as error:
        record, out["error"] = None, f"{SCRIPT} status printed no record: {error}"
    else:
        if record is None:
            out["error"] = f"{SCRIPT} status exited {done.returncode}: {(done.stderr.strip().splitlines() or [''])[0]}"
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
