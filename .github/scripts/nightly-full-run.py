#!/usr/bin/env python3
"""The nightly full run of the pack's main (sd:11313).

The lane gate runs only the tests a change's paths need (`select-tests.py`),
so a break those paths do not name can land. This runs the gate's own full
check -- `sd-check` in a clean detached worktree, the gate's environment, no
`--base`, so nothing narrows -- at the tip of `--ref` (default
`refs/remotes/origin/main`), and reads no receipt.

Exit 0 on a pass. On a failure, or a check that could not run, it prints the
commit range the run answers for and exits 1, so the job that runs it files
an alert naming it. The range is the commits on the ref from the last
`--hours` (default 26, a nightly schedule plus slack): a night the machine
slept narrows it, and the alert says the window, so a reader widens it.
Recovery is a revert of the commit the range holds, or a fix on top.

Each verdict, pass or fail, is written whole to `RECORD` in the git common
directory, which every worktree of the clone shares. The lane gate narrows
only while that record is a pass that ended in the last `FRESH_HOURS`
(`--fresh` prints `fresh` then, nothing otherwise): before the nightly job
runs, after it stops, and after a failing night, every gate is the full
suite (sd:11313 review). A run that did not happen leaves the record alone,
so an old pass ages out rather than standing.

The run fetches main from `origin` before it reads a ref: a tracking ref
that lags the remote would test an old main and stamp a fresh pass on it,
renewing the backstop for commits no full run saw. A failed fetch leaves
main unknown, so nothing runs and nothing is recorded (sd:11313 review).
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import time
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parents[2]
# bin/ and lib/sd_pack, where its helper modules live (sd:11310), as the executables set them; set here so
# a clean interpreter finds them, while the gate itself still loads only for a run.
sys.path[:0] = [str(ROOT / "bin"), str(ROOT / "lib" / "sd_pack")]
RECORD = "sd-nightly-full-run.json"
MAIN = "refs/remotes/origin/main"
#: How long a nightly pass backs a narrowed gate: two nights, so one missed run does not widen every gate.
FRESH_HOURS = 48
#: A record ending this far past now is a clock that cannot be trusted, not a fresh pass.
SKEW_SECONDS = 300
#: The last lines of `sd-check`'s stderr a failure's alert keeps.
STDERR_LINES = 5


def git(root: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, text=True, capture_output=True,
                          check=True, timeout=60).stdout.strip()


def record_path(root: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")) / RECORD


def write_record(root: pathlib.Path, verdict: str, head: str) -> None:
    """The verdict, written whole and renamed: a kill leaves the old record or the new one."""
    path = record_path(root)
    partial = path.with_name(path.name + ".new")
    partial.write_text(json.dumps({"verdict": verdict, "head": head, "ended": int(time.time())}), encoding="utf-8")
    os.replace(partial, path)


def fresh(root: pathlib.Path, now: float | None = None) -> bool:
    """Whether the record is a pass that ended in the last `FRESH_HOURS`; anything unreadable is not."""
    try:
        record: Any = json.loads(record_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    if not isinstance(record, dict) or record.get("verdict") != "pass":
        return False
    ended = record.get("ended")
    if not isinstance(ended, int) or isinstance(ended, bool):
        return False
    now = time.time() if now is None else now
    return now - FRESH_HOURS * 3600 <= ended <= now + SKEW_SECONDS


def commit_range(root: pathlib.Path, head: str, hours: int) -> str:
    """The commits on `head` from the last `hours`, as `<oldest>^..<head>`, for the alert."""
    landed = git(root, "rev-list", f"--since={hours} hours ago", head).split()
    if not landed:
        return f"no commit in the last {hours} h; head {head[:12]}"
    return f"{landed[-1][:12]}^..{head[:12]} ({len(landed)} commits in the last {hours} h)"


def main(argv: list[str] | None = None, *, root: pathlib.Path = ROOT, run: Any = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ref", default=MAIN, help="what to check (default: %(default)s)")
    parser.add_argument("--hours", type=int, default=26, help="the alert's commit window (default: %(default)s)")
    parser.add_argument("--fresh", action="store_true",
                        help=f"print `fresh` when a pass ended in the last {FRESH_HOURS} h; run nothing")
    args = parser.parse_args(argv)
    if args.fresh:
        if fresh(root):
            print("fresh")
        return 0
    import sd_gate_run  # the gate loads only for a run, so `--fresh` works in any tree

    try:
        git(root, "fetch", "-q", "origin", f"+refs/heads/main:{MAIN}")
    except subprocess.SubprocessError as error:
        stderr = getattr(error, "stderr", None)  # a timeout's is bytes or None
        detail = stderr.strip() if isinstance(stderr, str) and stderr.strip() else str(error)
        print(f"nightly full run: could not fetch origin main, so main is unknown; nothing run or recorded: {detail}")
        return 1
    try:
        head = git(root, "rev-parse", "--verify", f"{args.ref}^{{commit}}")
    except subprocess.CalledProcessError as error:
        print(f"nightly full run: {args.ref} names no commit: {error.stderr.strip()}")
        return 1
    # Read main before the run: the lane may land on main while it runs, and that
    # must not turn a verdict on main into one that is not recorded (sd:11313).
    try:
        on_main = head == git(root, "rev-parse", "--verify", f"{MAIN}^{{commit}}")
    except subprocess.CalledProcessError:
        on_main = False
    try:
        result = sd_gate_run.check_in_worktree(root, head, run=run, reuse=False, record=False)
    except sd_gate_run.GateError as error:
        print(f"nightly full run FAILED at {head[:12]}: the check did not run: {error}")
        print(f"commits: {commit_range(root, head, args.hours)}")
        return 1
    passed = result.get("status") == "success" and result.get("head") == head
    if on_main:  # only a verdict on main may let the lane narrow (sd:11313)
        write_record(root, "pass" if passed else "fail", head)
    else:
        print(f"nightly full run: {args.ref} is not origin/main; nothing recorded")
    if passed:
        print(f"nightly full run: pass at {head[:12]}: {result.get('summary')}")
        return 0
    print(f"nightly full run FAILED at {head[:12]}: {result.get('summary')}")
    # A refusal (exit 2) says why on stderr alone; the summary names only the exit (sd:11511).
    said = [line for line in str(result.get("stderr") or "").splitlines() if line.strip()]
    if said:
        print("sd-check said: " + "\n  ".join(said[-STDERR_LINES:]))
    print(f"commits: {commit_range(root, head, args.hours)}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
