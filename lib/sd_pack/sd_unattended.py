"""`sd_install.py --jobs on|off`: the build dispatcher and the merge lane as launchd jobs (sd:15152).

One step, macOS only, that needs no other repository. Each job runs a command
of the installed checkout: `sd builds dispatch` every two minutes, which bounds
its own tick, and `sd-ship lane run --hosted` every five, which ends once each
lane's runner started. A supervisor and a lane runner lead their own sessions,
so neither a job's end nor `off` stops work already under way.

`on` refuses while another launchd job runs either command, or both would run
twice. It unloads a job before it rewrites its plist, so a loaded job is always
the one on disk, and a run cut short is finished by the next `on` or `off`.
"""

from __future__ import annotations

import hashlib
import os
import pathlib
import plistlib
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator, Mapping
from typing import Any, TextIO
from xml.parsers.expat import ExpatError

import sd_fleet

PREFIX = "com.sd-workflow."
#: Label, seconds between starts, and the command in the checkout's `bin/`.
JOBS = ((f"{PREFIX}build-dispatch", 120, ("sd", "builds", "dispatch")),
        (f"{PREFIX}lane-run", 300, ("sd-ship", "lane", "run", "--hosted")))
#: What another job that runs either one shows: the command itself, or a wrapper's job name.
#: shortcut: a wrapper that names neither passes; match its script's text if one turns up.
RUNS = re.compile(r"\bsd\b\W*\s(?:-.*\s)?\w+ dispatch\b|\blane run\b|\b(?:build-dispatch|lane-run)\b")
#: What a job keeps of the shell that turned it on: where its files are and where its tools are, never a key.
KEPT = ("PATH", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "SYSTEM_TOOLS_CONFIG", "SYSTEM_TOOLS_ROOT")
#: Each start reads the builders' login from env.sh, so no plist holds it (sd:15638). A machine without the file runs on.
SHELL_ENV = 'f="$HOME/.config/shell/env.sh"; [ ! -f "$f" ] || . "$f" >/dev/null 2>&1; exec "$@"'
#: The variable that marks a plist as this step's, a digest of the file's bytes without it; any edit breaks it.
MARK = "SD_JOBS_STEP"
LAUNCHCTL_SECONDS = 30
#: launchd gives a job 20 s after its TERM; an unload is done once its label is gone.
UNLOAD_SECONDS = 30
NOT_LOADED = 113


class JobError(Exception):
    """launchd did not do what the step asked; the message names the job."""


#: Where macOS keeps every user's jobs; a test points it at an empty folder.
SHARED = (pathlib.Path("/Library/LaunchAgents"), pathlib.Path("/Library/LaunchDaemons"))


def launch_agents(home: pathlib.Path) -> pathlib.Path:
    return home / "Library" / "LaunchAgents"


def plist_path(home: pathlib.Path, label: str) -> pathlib.Path:
    return launch_agents(home) / f"{label}.plist"


def installed(home: pathlib.Path) -> bool:
    return any(plist_path(home, label).exists() for label, _, _ in JOBS)


def step_wrote(path: pathlib.Path) -> bool:
    """Whether `path` is free or holds a plist as this step wrote it; an edited one, or any other file, is the operator's."""
    if path.is_symlink():
        return False
    try:
        body = path.read_bytes()
        job = plistlib.loads(body)
    except FileNotFoundError:
        return True
    except (OSError, ValueError, plistlib.InvalidFileException, ExpatError):
        return False
    kept = job.get("EnvironmentVariables") if isinstance(job, dict) else None
    mark = kept.get(MARK) if isinstance(kept, dict) else None
    return isinstance(mark, str) and hashlib.sha256(body.replace(mark.encode(), b"", 1)).hexdigest() == mark


def launchctl(*arguments: str, environ: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
    program = shutil.which("launchctl", path=environ.get("PATH"))
    if program is None:
        raise JobError("there is no launchctl on PATH; the jobs run on macOS only")
    try:
        return subprocess.run([program, *arguments], capture_output=True, text=True, errors="replace", check=False,
                              stdin=subprocess.DEVNULL, timeout=LAUNCHCTL_SECONDS, env=dict(environ))
    except (OSError, subprocess.SubprocessError) as error:
        raise JobError(f"launchctl {arguments[0]} did not answer: {error}") from None


def loaded(label: str, environ: Mapping[str, str]) -> bool:
    done = launchctl("print", f"gui/{os.getuid()}/{label}", environ=environ)
    if done.returncode not in (0, NOT_LOADED):
        raise JobError(f"launchctl cannot say whether {label} is loaded (exit {done.returncode}): {done.stderr.strip()}")
    return done.returncode == 0


def others(home: pathlib.Path, environ: Mapping[str, str]) -> Iterator[str]:
    """Each launchd job but ours that runs the dispatcher or the lane, by its plist, or its label once loaded."""
    ours = [label for label, _, _ in JOBS]  # a list: a broken plist's label may not hash
    for folder in (launch_agents(home), *SHARED):
        for path in sorted(folder.glob("*.plist")):
            try:
                job = plistlib.loads(path.read_bytes())
            except (OSError, ValueError, plistlib.InvalidFileException, ExpatError):
                continue  # launchd loads no such file either
            if not isinstance(job, dict) or job.get("Label") in ours:
                continue
            arguments = job.get("ProgramArguments")
            words = [job.get("Label"), job.get("Program"), *(arguments if isinstance(arguments, list) else [])]
            if RUNS.search(" ".join(word for word in words if isinstance(word, str))):
                yield f"{job.get('Label')} ({path})"
    listed = launchctl("list", environ=environ)
    if listed.returncode:
        raise JobError(f"launchctl cannot list the loaded jobs (exit {listed.returncode}): {listed.stderr.strip()}")
    for line in listed.stdout.splitlines():
        label = line.rpartition("\t")[2]
        if label not in ours and RUNS.search(label) and not plist_path(home, label).exists():
            yield f"{label} (loaded)"


def job_plist(label: str, seconds: int, command: tuple[str, ...], checkout: pathlib.Path, home: pathlib.Path,
             environ: Mapping[str, str], log: pathlib.Path) -> bytes:
    kept = {"HOME": str(home), **{name: environ[name] for name in KEPT if environ.get(name)}}
    job = {
        "Label": label,
        "ProgramArguments": ["/bin/bash", "-c", SHELL_ENV, label,
                             sys.executable, str(checkout / "bin" / command[0]), *command[1:]],
        "WorkingDirectory": str(home),
        "EnvironmentVariables": kept,
        "StartInterval": seconds,
        "RunAtLoad": True,
        # The default type throttles the job, and a gate in it ran about 8 times slower.
        "ProcessType": "Interactive",
        # launchd's 256 open files end Claude Code at its start.
        "SoftResourceLimits": {"NumberOfFiles": 65536},
        # shortcut: the log is never rotated, a line a tick; rotate it if one passes some megabytes.
        "StandardOutPath": str(log), "StandardErrorPath": str(log)}
    kept[MARK] = ""
    kept[MARK] = hashlib.sha256(plistlib.dumps(job)).hexdigest()
    return plistlib.dumps(job)


def unload(label: str, environ: Mapping[str, str]) -> None:
    if not loaded(label, environ):
        return
    done = launchctl("bootout", f"gui/{os.getuid()}/{label}", environ=environ)
    limit = time.monotonic() + UNLOAD_SECONDS
    while loaded(label, environ):  # bootout answers before the job's process ends
        if time.monotonic() >= limit:
            raise JobError(f"{label} is still loaded (launchctl bootout: exit {done.returncode} {done.stderr.strip()})")
        time.sleep(0.2)


def load(label: str, body: bytes, home: pathlib.Path, environ: Mapping[str, str]) -> bool:
    """Whether the job had to be loaded: one loaded from the same bytes keeps running."""
    path = plist_path(home, label)
    if path.is_file() and path.read_bytes() == body and loaded(label, environ):
        return False
    unload(label, environ)
    path.parent.mkdir(parents=True, exist_ok=True)
    sd_fleet.replace_whole(path, body.decode("utf-8"), through=False)
    domain = f"gui/{os.getuid()}"
    launchctl("enable", f"{domain}/{label}", environ=environ)  # a label once disabled does not bootstrap
    done = launchctl("bootstrap", domain, str(path), environ=environ)
    if not loaded(label, environ):
        raise JobError(f"launchd did not load {label} (exit {done.returncode}): {done.stderr.strip()}")
    return True


def turn_on(checkout: pathlib.Path, home: pathlib.Path, state: pathlib.Path, environ: Mapping[str, str],
            out: TextIO, *, dry_run: bool = False) -> int:
    logs, began = state / "sd" / "jobs", False
    try:
        if found := list(others(home, environ)):
            print(f"error: {', '.join(found)} already runs the dispatcher or the lane; each would run twice. "
                  "Remove it first; nothing was changed", file=out)
            return 1
        if theirs := [str(path) for label, _, _ in JOBS if not step_wrote(path := plist_path(home, label))]:
            print(f"error: {', '.join(theirs)} is not as this step wrote it; move it away first; nothing was changed", file=out)
            return 1
        for _, _, command in JOBS:
            program = checkout / "bin" / command[0]
            if not program.is_file():
                raise JobError(f"there is no {program}; run --user from the checkout to serve from")
        if dry_run:
            print(f"would load {' and '.join(label for label, _, _ in JOBS)}, run from {checkout}", file=out)
            return 0
        logs.mkdir(parents=True, exist_ok=True)
        began = True
        for label, seconds, command in JOBS:
            log = logs / f"{label.removeprefix(PREFIX)}.log"
            new = load(label, job_plist(label, seconds, command, checkout, home, environ, log), home, environ)
            print(f"{label}: {'on' if new else 'already on'}, every {seconds // 60} minutes, log {log}", file=out)
    except (JobError, OSError) as error:
        print(f"error: {error}", file=out)
        if began:  # one job without the other builds what nothing merges
            print("turning both jobs off:", file=out)
            turn_off(home, environ, out)
        return 1
    return 0


def follow(ctx: Any, out: TextIO) -> int:
    """After an install: jobs this step wrote for another checkout are loaded again from this one.
    They keep the variables and the log folder they were turned on with; the installing shell's may differ (sd:15747)."""
    if ctx.sandboxed or ctx.dry_run:
        return 0
    paths = [path for label, _, _ in JOBS if (path := plist_path(ctx.home, label)).exists() and step_wrote(path)]
    jobs = [plistlib.loads(path.read_bytes()) for path in paths]
    if all(any(pathlib.Path(word).parent == ctx.checkout / "bin" for word in job["ProgramArguments"]) for job in jobs):
        return 0
    environ = {name: value for name, value in ctx.environ.items() if name not in KEPT}
    environ |= {name: value for name, value in jobs[0]["EnvironmentVariables"].items() if name in KEPT}
    return turn_on(ctx.checkout, ctx.home, pathlib.Path(jobs[0]["StandardOutPath"]).parents[2], environ, out)


def turn_off(home: pathlib.Path, environ: Mapping[str, str], out: TextIO, *, dry_run: bool = False) -> int:
    """Unload both jobs and remove their plists; each is tried, and one that stays loaded keeps its plist.
    A plist this step did not write stays, and so does its job; one still loaded is an error."""
    code = 0
    for label, _, _ in JOBS:
        path = plist_path(home, label)
        try:
            if not step_wrote(path):
                if loaded(label, environ):
                    raise JobError(f"{label} still runs, and {path} is not as this step wrote it; "
                                   f"run `launchctl bootout gui/{os.getuid()}/{label}`, then this again")
                print(f"{label}: left alone, {path} is not as this step wrote it", file=out)
                continue
            if dry_run:
                print(f"would unload {label} and remove {path}", file=out)
                continue
            unload(label, environ)
            path.unlink(missing_ok=True)
            print(f"{label}: off", file=out)
        except (JobError, OSError) as error:
            print(f"error: {error}", file=out)
            code = 1
    return code
