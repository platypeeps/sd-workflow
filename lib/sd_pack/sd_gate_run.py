"""The local gate's run: `sd-check` at the exact head, in a clean worktree, with no way to post.

`sd_local_gate` posts what this returns as the `sd/local-gate` status, and
`sd-review --gate-check` reads it as the review's deterministic gate; this
module is the half they share, so the review lane imports no code that
posts (sd:2041).

The worktree, not the operator's checkout: an uncommitted file, an untracked
build product or a stale virtualenv in the checkout must not be what passed.
The one file copied in is `CLAUDE.local.md`, when the checkout has it and does
not track it, because that block is where a repository may say how it spells
`check`; it is configuration, never code under test.

Given a database, a run reuses a passing receipt `sd_gate_receipts` holds for
the same head (or declared tree) and binding instead of running the check again
(sd:2041, sd:1912); that module's docstring names the binding, its short window,
its trust boundary and the tree key. A reused pass says so in its summary.

Given a base ref, the run passes `--base` to `sd-check`, so a repository that
declares a docs-only scope (`sd_check_scope`, sd:2072) runs only its docs
command for a change that touches only docs paths, and the summary says
`(docs-only)`.

The child gets the caller's environment minus the variables that choose Python
packages (`PYTHONPATH`, `PYTHONHOME`, `VIRTUAL_ENV`, `CONDA_PREFIX`,
`__PYVENV_LAUNCHER__`), minus `PATH` entries inside the operator's checkout,
and minus any `PATH` entry whose parent holds `pyvenv.cfg`, a virtualenv's
`bin` wherever it lives. So an editable install cannot import the dirty
checkout, and no virtualenv's interpreter answers for `python3`.

It also gets `SD_LOCAL_GATE=1` (`GATE_VARIABLE`), and that is the gate's
contract with the repository under test: this run is the gate, so build what
the check needs here and borrow nothing from the operator. The pack's own
Makefile reads it to provision a pinned in-tree virtualenv (sd:1918); a
repository that does not read it runs as it always did.

Every git in the run, the gate's own and the check's, reads `core.fsmonitor=false`
(`sd_lib.without_fsmonitor`, sd:2993), and `sd-check` leads a process group, so
stopping the gate stops the check and frees its slot (sd:2978).
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import subprocess
import sys
from typing import Any, Callable, Mapping

import sd_gate_cache
import sd_gate_fix
import sd_gate_receipts
import sd_gate_slots
import sd_lib
import sd_tmpdisk

BIN = pathlib.Path(__file__).resolve().parents[2] / "bin"
#: GitHub truncates nothing and refuses a description past 140 characters.
DESCRIPTION_LIMIT = 140
#: What a failed summary ends with before the local file holding the whole output; a posted status leaves it out.
WHOLE_OUTPUT = " whole output: "
#: How much longer the child may take than `sd-check` needs to report its own timeout.
REPORT_GRACE_SECONDS = 60
#: The tail of `sd-check`'s own stderr the receipt keeps, as `sd-check` tails each check's.
STDERR_TAIL_CHARS = 4000
LOCAL_BLOCK = "CLAUDE.local.md"
#: Variables the child must not inherit from the caller: Python package selectors, forced colour, a speculative mark
#: (only `speculative` sets it, in the child, sd:13046), and the operator's Rust build folder, which
#: `sd_gate_cache.cargo_target` replaces with the gate's own (sd:2493).
DROPPED_ENVIRONMENT = ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "CONDA_PREFIX", "__PYVENV_LAUNCHER__", "FORCE_COLOR",
                       "CLICOLOR_FORCE", "PY_COLORS", "CARGO_TARGET_DIR", sd_gate_slots.SPECULATIVE_VARIABLE)
#: Session variables, by name or prefix: dropped so two sessions' passes at one head bind equal (sd:1912, D1; fnm's per-shell folder, sd:2602; `jev`'s per-run id, sd:3013).
SESSION_ENVIRONMENT = ("CLAUDECODE", "TERM_SESSION_ID", "PWD", "OLDPWD", "SHLVL", "_", "FNM_MULTISHELL_PATH", "JEV_RUN")
SESSION_PREFIXES = ("CLAUDE_", "HERDR_", "ITERM_")
#: Set in the child: the gate captures output, and the caller's terminal colour must not change a result (sd:2076).
NO_COLOUR_ENVIRONMENT = {"NO_COLOR": "1", "PYTHON_COLORS": "0"}
#: Set to "1" in the child: the run is the gate, so the check provisions rather than borrows.
GATE_VARIABLE = "SD_LOCAL_GATE"


class GateError(RuntimeError):
    """`git` could not set up or read the gate's worktree; the check did not run."""


def gate_git(root: pathlib.Path, *args: str) -> str:
    """`git <args>` in `root`, stripped; `GateError` on any failure, since a gate must not guess. No fsmonitor (sd:2993)."""
    try:
        result = subprocess.run(["git", *args], cwd=root, text=True, capture_output=True, timeout=60, check=False,
                                env=sd_lib.without_fsmonitor(os.environ))
    except (OSError, subprocess.SubprocessError) as error:
        raise GateError(f"git could not finish: {error}") from None
    if result.returncode:
        raise GateError((result.stderr or result.stdout or "git failed").strip()[:2000])
    return result.stdout.strip()


def untracked_local_block(root: pathlib.Path) -> pathlib.Path | None:
    """The main checkout's untracked `CLAUDE.local.md`, as the review reads it (sd:2859); the one file the worktree gets copied in."""
    local = sd_lib.local_block_path(root)
    if local.is_file() and sd_lib.git_output(["ls-files", "--error-unmatch", LOCAL_BLOCK], root) is None:
        return local
    return None


def gate_inputs(root: pathlib.Path, head: str, tree: str | None = None, own: bool = False) -> str:
    """A 12-hex digest of what a gate run depends on beyond the commit's own tree; `tree` replaces `head` under a tree key.
    `own`, the pack gating itself, leaves out the checkout's `bin/` (sd:2613); else every pack `bin/` file."""
    digest = hashlib.sha256((f"head {head}" if tree is None else f"tree {tree}").encode() + b"\n")
    # The parsed block, not its bytes: a hub and a satellite each keep their own copy (sd:2854).
    digest.update(b"local " + sd_lib.local_policy_digest(untracked_local_block(root)).encode() + b"\n" + b"pack tree\n" * own)
    for path in [] if own else sd_gate_receipts.pack_files(BIN):
        digest.update(f"pack {path.name}\n".encode() + path.read_bytes())
    return digest.hexdigest()[:12]


def gate_environment(root: pathlib.Path, environ: dict[str, str] | None = None) -> dict[str, str]:
    """The caller's environment without package selectors, forced colour, the operator's `CARGO_TARGET_DIR`,
    session variables, `PATH` entries in `root`, no folder (fnm's per-shell link, sd:2772) or venv `bin`s; each resolved.

    Plus `SD_LOCAL_GATE=1`, `NO_COLOR=1` and `PYTHON_COLORS=0`, whatever the caller had them set to,
    and `core.fsmonitor=false` for every git the check runs in the fresh worktree (sd:2993).
    """
    source = os.environ if environ is None else environ
    env = {key: value for key, value in source.items()
           if key not in DROPPED_ENVIRONMENT + SESSION_ENVIRONMENT and not key.startswith(SESSION_PREFIXES)}
    env["PATH"] = os.pathsep.join(sd_gate_receipts.gate_path(env.get("PATH", ""), root))
    env.update({GATE_VARIABLE: "1", **NO_COLOUR_ENVIRONMENT})
    return sd_lib.without_fsmonitor(env)


#: How a caller runs the `sd-check` child: `(argv, env, cwd, timeout)` to `(exit code or None, stdout, stderr)`.
Run = Callable[[list[str], dict[str, str], pathlib.Path, int], tuple[int | None, str, str]]


def run_child(argv: list[str], env: dict[str, str], cwd: pathlib.Path, timeout: int,
              started: Callable[[int | None], None] | None = None) -> tuple[int | None, str, str]:
    """`sd-check` as a process group's leader, so stopping this process stops it and frees its slot (sd:2978).

    `started` hears the group's id, as `sd_lib.run_group` gives it (sd:3361).
    At its deadline, the stderr slot keeps what the child wrote, stdout then stderr (sd:3418).
    """
    try:
        result = sd_lib.run_group(argv, cwd=cwd, env=env, timeout=timeout, started=started)
    except sd_lib.GroupTimeout as error:
        return None, f"sd-check could not finish: {error}", error.stdout + error.stderr
    except (OSError, subprocess.SubprocessError) as error:
        return None, f"sd-check could not finish: {error}", ""
    return result.returncode, result.stdout, result.stderr


def base_ref(branch: str | None) -> str | None:
    """The ref a pull request's base branch is compared at: the remote-tracking one, as `sd-ship` fetches it."""
    return f"refs/remotes/origin/{branch}" if branch else None


def check_argv(tree: pathlib.Path, own: bool, timeout: int, base: str | None, slot_timeout: int, only: str | None) -> list[str]:
    """The gate's `sd-check` argv: the tree's own when the pack gates itself (sd:2613); `--only` runs the pack's, as a tree's own may predate the name (sd:11147)."""
    runner = tree / "bin" if own and only is None else BIN
    return [sys.executable, str(runner / "sd-check"), "--json", "--timeout", str(timeout),
            *(["--base", base] if base else []), *(["--slot-timeout", str(slot_timeout)] * (slot_timeout > 0)),
            *(["--only", only] if only else [])]


def check_in_worktree(root: pathlib.Path, head: str, *, timeout: int | None = None, base: str | None = None,
                      database: pathlib.Path | None = None, run: Run | None = None,
                      environ: Mapping[str, str] | None = None, reuse: bool = True,
                      record: bool = True, slot_timeout: int = 0, only: str | None = None,
                      handover: pathlib.Path | None = None, speculative: bool = False) -> dict[str, Any]:
    """`sd-check --json` in a clean detached worktree of `head`; the worktree is removed after.

    Returns `{"head", "status", "exit_code", "summary", "report", "stderr"}`,
    where `head` is the commit the worktree held after the run, read back
    rather than assumed. The worktree is gone once this returns, so the
    receipt keeps what `sd-check` said (sd:1872); only the status description
    posted to GitHub is cut short.

    `base` is a ref for `sd-check --base`; `environ` is what the gate's
    environment is made from, the process's own by default. With a `database`, a matching
    receipt answers instead of a run (the result then carries `reused`), and a
    passing run leaves one when its binding held from before the run to after;
    otherwise the result's `receipt_skipped` names what moved (sd:2612).
    `reuse=False` never reads one and `record=False` never writes one (the merge gate).
    `only` is `sd-check --only`: one check, which takes no base and leaves no receipt (sd:11147).
    `handover` is the lane's hand-over folder (sd:11885): a pass handed over there answers when no receipt
    does, and a pass is held for `sd_gate_receipts.hand_over`; `handover_refused` names a file that did not.
    `speculative` queues the child's slot wait behind every other waiter (sd:13046); only the child's
    environment carries it, so the binding, and the receipt prepare reuses, is the same as without it.
    """
    sd_gate_receipts._held = None  # a pass belongs to the gate that ran last
    timeout = timeout or sd_lib.gate_check_seconds(environ)
    if only is not None and (base is not None or database is not None):
        raise GateError(f"--only {only} runs one check: no base scope and no receipt")
    with sd_gate_cache.gate_folder(root, head) as parent:  # sd:2739, sd:7557
        tree = pathlib.Path(parent) / "tree"
        gate_git(root, "worktree", "add", "--detach", str(tree), head)
        try:
            if not os.path.lexists(tree / LOCAL_BLOCK):  # the digested block only, an empty one for no file; a tracked copy, even a link, is the tree's
                (tree / LOCAL_BLOCK).write_text(sd_lib.local_policy_text(sd_lib.read_local_block(local) if (local := untracked_local_block(root)) else {}), encoding="utf-8")
            env = gate_environment(root, None if environ is None else dict(environ))
            try:
                content, fork = sd_gate_receipts.tree_key(tree, base)
                own = sd_gate_receipts.gates_itself(root, tree, BIN)
            except sd_lib.DatabaseUnreadable as error:
                # Unknown key and runner: no receipt is read or written, and no check runs under a guess (sd:5109).
                return {"head": head, **check_reading(None, f"the gate_reuse declaration cannot be read: {error}")}
            gated = sd_gate_receipts.Worktree(root, tree, head, base, env, content, fork, own,
                                              gate_inputs(root, head, content, own))
            identity = sd_gate_receipts.gate_binding(tree, head, gated.inputs, base, env, fork) if database is not None else None
            answer, miss, refused = sd_gate_receipts.standing_pass(database, handover, gated, identity, reuse=reuse)
            if answer is not None:
                return {"head": gate_git(tree, "rev-parse", "HEAD"), **answer}
            temporary = sd_gate_cache.check_temporary(parent)  # one folder for every child the gate starts

            def checked_run(argv: list[str], extra: Mapping[str, str]) -> dict[str, Any]:
                """One `sd-check` child in the worktree, `extra` added to its environment only, as `check_reading` reads it."""
                with sd_gate_cache.cargo_environment(root, tree, env) as child:
                    marked = {sd_gate_slots.SPECULATIVE_VARIABLE: "1"} if speculative else {}
                    code, output, errors = (run or run_child)(argv, {**child, "TMPDIR": temporary, **marked, **extra},
                                                              tree, timeout + slot_timeout + REPORT_GRACE_SECONDS)
                return check_reading(code, output, errors, sd_tmpdisk.low_note(parent))  # sd:11070

            # sd:14153: after a gate failed only in tests, a test-only fix runs the precheck, then `make test` on the
            # failed and touched test files through the runner's own selection (`sd_gate_fix`).
            scoped = sd_gate_fix.fix_plan(database, gated, identity, reuse=reuse, only=only)
            reading = checked_run(check_argv(tree, own, timeout, *sd_gate_fix.fix_scope(scoped, base, slot_timeout, only)), {})
            reading = sd_gate_fix.fix_reading(scoped, identity, reading, lambda extra: checked_run(
                check_argv(tree, own, timeout, None, slot_timeout, sd_gate_fix.TEST_CHECK), extra))
            checked = gate_git(tree, "rev-parse", "HEAD")
            if record and database and identity and reading["status"] == "success" and checked == head:
                sd_gate_receipts.record_gate_pass(database, gated, identity, reading)
                sd_gate_receipts.hold(handover, gated, identity, reading)
            sd_gate_fix.record_failure(database, gated, identity, reading, scoped, record=record, checked=checked)
        finally:
            # The administrative entry goes with the directory; the temporary
            # directory's own cleanup removes whatever the removal left.
            sd_lib.git_output(["worktree", "remove", "--force", str(tree)], root)
    return {"head": checked, **reading, **({"reuse_miss": miss} if miss else {}),  # sd:2602; never in the receipt
            **({"handover_refused": refused} if refused else {})}


def named_checks(report: dict[str, Any]) -> str:
    """The checks a summary names: any precheck (sd:2604) and each that ran, or, in a docs-only run, the scope and the docs row."""
    rows = [entry for entry in [report.get("precheck"), *(report.get("checks") or [])] if isinstance(entry, dict)]
    scope = report.get("scope")
    if not (isinstance(scope, dict) and scope.get("mode") == "docs-only"):
        return ", ".join(summary_row(row) for row in rows if row.get("status") != "absent")
    # The three names read `skipped` in a docs-only run; the scope is what a reader needs.
    if report.get("status") == "pass":
        return "docs-only"
    return "docs-only: " + ", ".join(summary_row(row) for row in rows if row.get("name") == "docs")


def summary_row(row: dict[str, Any]) -> str:
    """One check as a summary names it; a failed one adds the steps sd-check says failed (sd:2608)."""
    steps = row.get("failed_steps") if row.get("status") == "fail" else None
    return f"{row.get('name')} {row.get('status')}" + (f": {'; '.join(map(str, steps))}" if isinstance(steps, list) and steps else "")


def check_reading(code: int | None, output: str, errors: str = "", volume: str = "") -> dict[str, Any]:
    """`sd-check`'s answer as a status, a one-line summary, and what it said.

    Only exit 0 with an overall `pass` is a success. `absent` (no entrypoint),
    `skipped`, a configuration fault (exit 2) and a timeout all fail: nothing
    that did not run the repository's checks may stand in for them.

    `report` is the parsed `sd-check --json` object, whose per-check output
    `sd-check` has already tailed, or None when there was none to parse.
    `stderr` is the tail of `sd-check`'s own stderr, which is where a
    configuration fault (exit 2) says what is wrong. `volume` (`sd_tmpdisk.low_note`) leads a failure's summary, inside the limit.
    """
    try:
        report = json.loads(output) if code in (0, 1) else None
    except ValueError:
        report = None
    if not isinstance(report, dict):
        report = None
    overall = report.get("status") if report else None
    named = named_checks(report or {})
    said = {"report": report, "stderr": errors[-STDERR_TAIL_CHARS:]}
    if code == 0 and overall == "pass":
        return {"status": "success", "exit_code": code, "summary": f"sd-check pass ({named})", **said}
    if code is None:
        return {"status": "failure", "exit_code": code, "summary": volume + output[:DESCRIPTION_LIMIT - len(volume)], **said}
    words = f"sd-check {overall or 'error'}" + (f" ({named})" if named else f" (exit {code})")
    words = volume + (words if len(words) <= DESCRIPTION_LIMIT - len(volume) else words[:DESCRIPTION_LIMIT - len(volume) - 5].rstrip() + " ...)")  # the report keeps every step
    kept = [row["output_path"] for row in (report or {}).get("checks") or [] if isinstance(row, dict) and row.get("output_path")]
    words += f"{WHOLE_OUTPUT}{kept[0]}" if kept else ""  # where the lane log's reader finds the whole output, uncut
    return {"status": "failure", "exit_code": code, "summary": words, **said}
