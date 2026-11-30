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
"""

from __future__ import annotations

import argparse
import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "bin"))

import sd_gate_run  # noqa: E402


def git(root: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, text=True, capture_output=True,
                          check=True, timeout=60).stdout.strip()


def commit_range(root: pathlib.Path, head: str, hours: int) -> str:
    """The commits on `head` from the last `hours`, as `<oldest>^..<head>`, for the alert."""
    landed = git(root, "rev-list", f"--since={hours} hours ago", head).split()
    if not landed:
        return f"no commit in the last {hours} h; head {head[:12]}"
    return f"{landed[-1][:12]}^..{head[:12]} ({len(landed)} commits in the last {hours} h)"


def main(argv: list[str] | None = None, *, root: pathlib.Path = ROOT,
         run: sd_gate_run.Run | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--ref", default="refs/remotes/origin/main", help="what to check (default: %(default)s)")
    parser.add_argument("--hours", type=int, default=26, help="the alert's commit window (default: %(default)s)")
    args = parser.parse_args(argv)
    try:
        head = git(root, "rev-parse", "--verify", f"{args.ref}^{{commit}}")
    except subprocess.CalledProcessError as error:
        print(f"nightly full run: {args.ref} names no commit: {error.stderr.strip()}")
        return 1
    try:
        result = sd_gate_run.check_in_worktree(root, head, run=run, reuse=False, record=False)
    except sd_gate_run.GateError as error:
        result = {"head": head, "status": "failure", "summary": f"the check did not run: {error}"}
    if result.get("status") == "success" and result.get("head") == head:
        print(f"nightly full run: pass at {head[:12]}: {result.get('summary')}")
        return 0
    print(f"nightly full run FAILED at {head[:12]}: {result.get('summary')}")
    print(f"commits: {commit_range(root, head, args.hours)}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
