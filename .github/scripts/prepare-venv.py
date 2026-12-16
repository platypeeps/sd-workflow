#!/usr/bin/env python3
"""`make setup`'s guards, run before `python -m venv` (sd:13616).

Usage: prepare-venv.py VENV PYTHON. VENV is the environment's path, trailing
slashes already stripped by the Makefile; PYTHON is the interpreter that will
build it, which may be a name on PATH. The Makefile runs this script with the
`python3` on PATH, never with PYTHON: PYTHON may not run at all, and that is
one of the refusals below.

The record a worktree borrows by lives inside the environment, so `rm -rf
.venv` takes both. This script handles the two moments where that is not
enough, and every step that fails stops the run:

* The marker `sd-provisioning` is written before the first mutation, so a
  borrow never takes an environment in motion, and the record
  `sd-requirements` is removed after it. The Makefile publishes the record
  again, by rename, after the last pip step.
* A symlinked VENV is detached first, out loud: `python -m venv` refuses a
  symlink, and nothing may be provisioned through a link into another
  checkout (sd:1020). The detach asserts its own result.
* An environment another Python built is emptied, all but the marker, with
  `bin/` last, so a stopped wipe leaves the old interpreter for the next run
  to find and finish (sd:5254). The version is asked of each interpreter, not
  read from `pyvenv.cfg`.

Three refusals come before any mutation: a PYTHON inside the environment, or
inside the target of a link the detach would cut it off from, compared as
physical paths; and a non-empty directory with neither `pyvenv.cfg` nor the
marker, such as `/usr/local`, which is not ours to empty. Every guard acts on
one resolved path: the leaf must be a name, and its parent is resolved once,
so a symlinked parent, `..` and `//` land where the kernel would open
(sd:5254, second round).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

PROBE = 'import sys; print("%d.%d" % sys.version_info[:2])'
MARKER = "sd-provisioning"


class Refused(Exception):
    """A sentence for stderr; nothing after it runs."""


def version(python: str, *, quiet: bool = False) -> str:
    try:
        done = subprocess.run([python, "-c", PROBE], capture_output=True, text=True, check=False)
    except OSError:
        return ""
    if not quiet and done.stderr:
        sys.stderr.write(done.stderr)
    return done.stdout.strip() if done.returncode == 0 else ""


def remove(path: str) -> None:
    """`rm -rf`: a link goes, never what it points at."""
    if os.path.islink(path) or not os.path.isdir(path):
        if os.path.lexists(path):
            os.unlink(path)
    else:
        shutil.rmtree(path)


def prepare(venv: str, python: str) -> None:
    name = venv
    if not venv:
        raise Refused("VENV is empty; there is no path to provision")
    leaf = venv.rsplit("/", 1)[-1]
    if leaf in (".", ".."):
        raise Refused(f"VENV={name} ends in '{leaf}'; name the environment's own directory; nothing was changed")
    parent = os.path.dirname(venv) or "."
    if os.path.lexists(parent):
        if not (os.path.isdir(parent) and os.access(parent, os.X_OK)):
            raise Refused(f"cannot resolve the directory that holds {name}; nothing was changed")
        parent = os.path.realpath(parent)
        venv = f"{parent.rstrip('/')}/{leaf}"
    want = version(python)
    if not want:
        raise Refused(f"{python} did not report its version; nothing was changed")
    found = python if "/" in python else shutil.which(python)
    if found is None:
        raise Refused(f"{python} is not on PATH; nothing was changed")
    if os.path.isdir(venv):
        home = os.path.realpath(os.path.dirname(found))
        root = os.path.realpath(venv)
        if f"{home}/".startswith(f"{root}/"):
            raise Refused(f"{python} lives in {name}, which setup may rebuild or detach; pass a PYTHON from outside it")
    have = ""
    interpreter = os.path.join(venv, "bin", "python")
    if not os.path.islink(venv) and os.path.lexists(interpreter):
        have = version(interpreter, quiet=True) or "unknown (it does not run)"
    if (not os.path.islink(venv) and os.path.isdir(venv)
            and not os.path.isfile(os.path.join(venv, "pyvenv.cfg"))
            and not os.path.isfile(os.path.join(venv, MARKER))):
        try:
            entries = os.listdir(venv)
        except OSError:
            raise Refused(f"cannot list {name}; nothing was changed") from None
        if entries:
            raise Refused(f"{name} is not a virtualenv (no pyvenv.cfg) and is not empty; "
                          "nothing was changed. Pick another VENV")
    if os.path.islink(venv):
        target = os.readlink(venv)
        print(f"detaching {name}, a link to {target}; the environment it points at is left alone", file=sys.stderr)
        os.unlink(venv)
        if os.path.islink(venv):
            raise Refused(f"{name} is still a link; refusing to provision through it")
    os.makedirs(venv, exist_ok=True)
    with open(os.path.join(venv, MARKER), "w", encoding="utf-8") as marker:
        marker.write("make setup is building this environment; nothing may be taken out of it until this file is gone\n")
    for stale in ("sd-requirements", ".sd-requirements.new"):
        try:
            remove(os.path.join(venv, stale))
        except OSError:
            pass
    if have and have != want:
        print(f"recreating {name}: its bin/python is Python {have} and {python} is {want}", file=sys.stderr)
        for entry in os.listdir(venv):
            if entry not in (MARKER, "bin"):
                remove(os.path.join(venv, entry))
        remove(os.path.join(venv, "bin"))


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: prepare-venv.py VENV PYTHON", file=sys.stderr)
        return 2
    try:
        prepare(*argv)
    except Refused as refusal:
        print(f"error: {refusal}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
