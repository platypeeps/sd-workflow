"""The local CI gate: `sd-check` at the exact head, reported as a commit status.

A repository whose `repo.ci` row says `local` runs no GitHub Actions (sd:1843).
Its evidence is produced on this machine instead: `sd-ship merge` checks the
reviewed head out into a clean, detached `git worktree`, runs `sd-check` there,
and posts the result to that commit as the `sd/local-gate` status
(`sd_lib.LOCAL_GATE_CONTEXT`). `every_check` and `ready` in
`lib/sd_pack/sd_ship_remote.py` then read that status where they would have read the
`pull_request` workflow runs.

The run itself -- the worktree, the scrubbed environment, `SD_LOCAL_GATE=1`,
receipt reuse and the docs-only scope -- is `sd_gate_run`, which posts
nothing; `sd-review --gate-check` runs the same code for `sd-ship prepare`.

A success is posted only for the commit the worktree held when `sd-check`
finished. `post` refuses any other SHA, so a result cannot be carried to a
head that was never checked. One caller names another commit to check, `at`:
the merge of a rebase head into a base that moved, whose status goes on the
head, as GitHub holds no such commit (sd:13039).

Every merge attempt posts a fresh status, from a run or from a receipt; a
reused pass says so in its description, and a run in full keeps `reuse_miss`,
why no receipt stood (sd:2602). The description carries
`inputs <digest>` as provenance: a digest of the head, the copied
`CLAUDE.local.md` (or its absence) and the pack's own `bin/` files. Anyone
with write access can post a status, so `local_gate_passed` trusts only one
the authenticated account posted.

This is a self-hosted runner, not a hermetic build. The gate guarantees a clean
tree at the exact head, a scrubbed Python environment and no virtualenv on
`PATH`. The rest of `PATH`, the interpreter running `sd-ship` and the system
tools are this machine's image; the repository's own `check` entrypoint owns a
hermetic environment if it needs one. When the checkout under test is the pack
itself and `sd-ship` runs from it, the gate's own `bin/` is that checkout.

`sd gate post --head SHA` (`post_head`, sd:1989) runs this same gate and post
outside `sd-ship merge`, for a repository's own merge path: a Dependabot merge
or a script that merges by itself gets no `sd/local-gate` otherwise, and its
required check never reports. It reads and writes no receipt, so it always runs.
"""

from __future__ import annotations

import pathlib
from typing import Any

import sd_lib
from sd_gate_run import (
    DESCRIPTION_LIMIT,
    WHOLE_OUTPUT,
    GateError,
    Run,
    base_ref,
    check_in_worktree,
    gate_inputs,
)
from sd_ship_remote import GitHub, Refusal, origin_slug
from sd_ship_review import FAILING_TAIL_CHARS, failing_check_tails

CONTEXT = sd_lib.LOCAL_GATE_CONTEXT


def post_gate_status(api: Any, head: str, result: dict[str, Any], inputs: str, at: str | None = None) -> dict[str, Any]:
    """Post `result` as `sd/local-gate` on `head`, bound to `inputs`; refuse a SHA the run did not check.

    `at` is the commit the run was asked to check, `head` itself by default."""
    checked = at or head
    if result.get("head") != checked:
        raise Refusal(f"the local gate checked {str(result.get('head'))[:12]}, not {checked[:12]}; "
                      "no status is posted for a commit that was not checked",
                      code="local_gate_mismatch", boundary="ci", state="retryable_failure",
                      next_action="Retry merge from the reviewed head.")
    state = "success" if result.get("status") == "success" else "failure"
    # The summary's local output path stays out of a status anyone who reads the repository sees (sd:2608).
    summary = str(result.get("summary") or state).split(WHOLE_OUTPUT, 1)[0]
    description = f"{checked[:12]} inputs {inputs}: {summary}"[:DESCRIPTION_LIMIT]
    return api.api(f"{api.prefix}/statuses/{head}", method="POST",
                   body={"state": state, "context": CONTEXT, "description": description})


class SlotRanOut(Exception):
    """The gate's wait for a slot ended at a bound the caller set: no check ran past a precheck, which runs
    before the wait, and nothing was posted."""


def local_gate(api: Any, root: pathlib.Path, head: str, *, base: str | None = None,
               database: pathlib.Path | None = None, slot_timeout: int | None = None,
               at: str | None = None, run: Run | None = None) -> dict[str, Any]:
    """Run `sd-check` at `head`, or reuse its receipt, and post the result; `base` is the base branch.

    `at` is the commit to check in its place, a merge of `head` (sd:13039); the status still goes on `head`.

    `slot_timeout` bounds the wait for a gate slot (pack sd:13837): past it, `SlotRanOut`, and no status is
    posted, since a gate that never ran is neither a pass nor a failure. Its message says what ran: a
    precheck runs before the wait, so the wait can run out after one passed. Without the bound the wait
    is `GATE_SLOT_SECONDS` and a wait that ran out still posts `failure`, as before.
    `run` is `check_in_worktree`'s, for a caller that must be able to end the check.
    """
    inputs = gate_inputs(root, at or head)
    # The merge gate only reads prepare's receipt; its own pass records none (sd:2041).
    result = merge_gate_run(root, at or head, base, database, slot_timeout or sd_lib.GATE_SLOT_SECONDS, run)
    if slot_timeout and sd_lib.slot_ran_out(result):
        # The row's status is read, not its presence: only a row that says pass is said to have passed.
        precheck = (result.get("report") or {}).get("precheck")
        ran = ("the precheck passed" if isinstance(precheck, dict) and precheck.get("status") == "pass"
               else "a precheck ran and did not read as passed") + ", the checks after it did not run"
        ran = ran if precheck else "no check ran"
        raise SlotRanOut(f"no gate slot came free within --slot-timeout {slot_timeout}s; {ran}; no status is posted")
    post_gate_status(api, head, result, inputs, at)
    return {**result, "inputs": inputs}


def merge_gate_run(root: pathlib.Path, head: str, base: str | None, database: pathlib.Path | None,
                   slot_timeout: int = sd_lib.GATE_SLOT_SECONDS, run: Run | None = None) -> dict[str, Any]:
    """The merge gate's `check_in_worktree`: it reads receipts and records none."""
    try:
        return check_in_worktree(root, head, base=base_ref(base), database=database, record=False,
                                 slot_timeout=slot_timeout, run=run)  # sd:2611: queue apart
    except GateError as error:
        raise Refusal(str(error), code="command_failed", boundary="runtime", state="retryable_failure",
                      next_action="Inspect the command error, resolve its cause, then retry.") from None


def post_head(root: pathlib.Path, head: str, *, base: str | None = None, api: Any = None,
              slot_timeout: int | None = None) -> dict[str, Any]:
    """Run the gate at `head` and post `sd/local-gate` there: `sd gate post` (sd:1989).

    `head` is any name for a commit this checkout has; the status goes to its
    full SHA. `base` narrows the run to a declared docs-only scope against
    that branch, as `sd-ship merge` passes the PR's target. With no `base`
    every check runs: this verb does not know the PR's target, and a head
    bound for a release branch can read as docs-only against the default
    branch while carrying unchecked code. A base whose
    remote-tracking ref is missing refuses, since `sd-check --base` would fail
    and that failure would be posted as the gate's. `api` is the GitHub
    client, `origin`'s by default. `slot_timeout` is `local_gate`'s (pack sd:13837).
    """
    commit = sd_lib.git_output(["rev-parse", "--verify", "--quiet", f"{head}^{{commit}}"], root)
    if not commit:
        raise Refusal(f"{head} names no commit in this checkout; nothing is posted",
                      code="invalid_input", boundary="input", state="retryable_failure",
                      next_action="Fetch the commit, then retry with its SHA.")
    ref = base_ref(base)
    if ref and sd_lib.git_output(["rev-parse", "--verify", "--quiet", ref], root) is None:
        raise Refusal(f"the base {ref} is not in this checkout; nothing is posted",
                      code="invalid_input", boundary="input", state="retryable_failure",
                      next_action="Fetch origin or name another --base, then retry.")
    if api is None:
        api = GitHub(root, origin_slug(root))
    return local_gate(api, root, commit, base=base, slot_timeout=slot_timeout)


def refuse_failure(result: dict[str, Any], head: str, kept: str) -> None:
    """Refuse a failed gate naming each failing check and its own tail, and where the report is kept (sd:2066).

    The status description is cut to 140 characters, so `sd-check fail
    (check fail)` was all a merge said, and finding the failing step meant
    running the gate again. `kept` names the record that holds the whole report.
    """
    if result.get("status") != "failure":
        return
    named = failing_check_tails((result.get("report") or {}).get("checks"))
    stderr = str(result.get("stderr") or "").strip()
    said = "\n".join(named or [f"sd-check: {stderr[-FAILING_TAIL_CHARS:]}"] * bool(stderr))
    raise Refusal(f"repo.ci is local and {CONTEXT} is failure on {head}: {result.get('summary') or 'sd-check failed'}"
                  + (f"\n{said}" if said else "") + f"\nThe whole sd-check report is kept in {kept}.",
                  code="ci_not_passing", boundary="ci", state="retryable_failure",
                  next_action="Fix the failing check, push, then retry merge.")
