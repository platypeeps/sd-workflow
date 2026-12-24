#!/usr/bin/env python3
"""Installer coverage gate: 100% line and branch over the installer surface.

The measured set is enumerated from git at run time rather than written here
as a glob. A literal glob drifts in two directions and the gate reports 100%
through both: a new module lands outside the pattern and is never measured,
or code is deleted and the same green 100% then certifies a fraction of what
it used to. Enumeration closes the first. A declared floor closes the second:
the floor has to be lowered by hand, so shrinking what 100% means is a visible
edit in a diff rather than a side effect of deleting a file.

The floor counts statements, because the installer is one file: "at least one
file" catches nothing, since a file gutted to a stub still satisfies it.
MIN_FILES is the cheaper of the two checks: it fails, with a readable message,
when the file is deleted outright.
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
MIN_FILES = 1
MIN_STATEMENTS = 450

# Plain rather than `:(glob)`-magic. Git matches a plain pathspec without
# WM_PATHNAME, so `*` crosses `/` and reaches a module in a subdirectory;
# `:(glob)` would stop it at the separator and silently shrink the measured
# set. tests/test_installer_coverage_gate.py pins that.
PATHSPEC = "bin/sd_install*.py"


def refuse(*lines: str) -> int:
    print(*lines, sep="\n", file=sys.stderr)
    return 1


def main() -> int:
    os.chdir(ROOT)
    venv = ".venv/bin/python"
    python = os.environ.get("PYTHON_BIN") or (venv if os.access(venv, os.X_OK) else sys.executable)

    # `--deduplicate`: an unmerged path sits in the index once per merge stage, and the count is a floor, so a
    # conflict would inflate it past a surface it was written to refuse (item 481).
    listed = subprocess.run(["git", "ls-files", "--deduplicate", "--", PATHSPEC], stdout=subprocess.PIPE, text=True,
                            check=False)
    if listed.returncode:
        return refuse("error: git ls-files failed; cannot enumerate the installer surface.")
    paths = listed.stdout.splitlines()
    if len(paths) < MIN_FILES:
        return refuse(
            f"error: installer surface is {len(paths)} tracked file(s), below the declared floor of {MIN_FILES}.",
            "A 100% gate over a shrunken surface certifies less while still reporting green.",
            "If the removal is intended, lower MIN_FILES in this script in the same pull request.")
    print(f"diagnostic: installer coverage over {len(paths)} tracked file(s) (floor {MIN_FILES})", file=sys.stderr)

    # What is enumerated here is what the report covers; what was traced is `.coveragerc` [run] include, a
    # hand-written list. A path coverage never traced carries no data and never reaches the report, and the
    # other files then score 100% on their own. Compare the two.
    with tempfile.NamedTemporaryFile("w", encoding="utf-8") as surface:
        surface.write(listed.stdout)
        surface.flush()
        if subprocess.run([python, ".github/scripts/check-coverage-include.py", "--root", str(ROOT), "--paths-from",
                           surface.name], check=False).returncode:
            return 1

    # One report for both checks: a second read could pass one and fail the other.
    report = subprocess.run([python, "-m", "coverage", "report", "--include=" + ",".join(paths),
                             "--fail-under=100"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            check=False)
    if report.returncode:
        return refuse(report.stdout.rstrip("\n"))
    print(report.stdout, end="", flush=True)
    totals = [row[1] for line in report.stdout.splitlines() if (row := line.split())[:1] == ["TOTAL"] and len(row) > 1]
    if not totals or not totals[0].isdecimal():
        return refuse("error: could not read the statement count from the coverage report.")
    statements = int(totals[0])
    if statements < MIN_STATEMENTS:
        return refuse(
            f"error: installer surface is {statements} statement(s), below the declared floor of {MIN_STATEMENTS}.",
            "A 100% gate over a gutted file certifies less while still reporting green.",
            "If the shrink is intended, lower MIN_STATEMENTS in this script in the same pull request.")
    print(f"diagnostic: installer surface is {statements} statement(s) (floor {MIN_STATEMENTS})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
