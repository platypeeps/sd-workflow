"""`sd gate` and `sd repo detect` (pack sd:11310)."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys

import sd_gate_slots
import sd_lib
import sd_repo_detect
import sd_repo_policy
import sd_store
from sd_main_base import Refusal, UsageError


def cmd_gate(args: argparse.Namespace) -> int:
    """`sd gate run|status` -- the sd:2262 gate queue, with the machine's `sd.gate_*` settings.

    `sd gate post` is the merge gate itself, run outside `sd-ship merge`; see `gate_post`.
    """
    if args.command_name == "post":
        return gate_post(args)
    if args.command_name == "check":
        return gate_check(args)
    environ = dict(os.environ)
    try:
        slots, _ = sd_gate_slots.configured(environ, sd_lib.core_setting("gate_slots", environ))
        rule = sd_gate_slots.load_rule(environ, sd_lib.core_setting("gate_load_max", environ),
                                       sd_lib.core_setting("gate_settle_seconds", environ))
    except ValueError as error:
        raise UsageError(str(error)) from None
    return sd_gate_slots.gate_verb(args, environ, slots, rule)


def gate_post(args: argparse.Namespace) -> int:
    """`sd gate post --head SHA` (sd:1989): run `sd-check` at SHA and post `sd/local-gate` there.

    For a repository's own merge path under `repo.ci = local`, where no
    `sd-ship merge` runs the gate. The run and the post are `sd-ship merge`'s
    own (`sd_local_gate.post_head`). Prints the result as JSON and exits 0
    when it posted `success`, 1 when it posted `failure`; a refusal posts
    nothing, prints no JSON and exits 1.

    With `--slot-timeout`, a wait for a gate slot that outlasts it exits
    `sd_gate_slots.RUN_NO_SLOT` (75), as `sd gate run --max-wait` does: no
    check ran past a precheck, which runs before the wait; nothing is posted,
    no JSON is printed. A slot once held is never taken back, so the check
    that holds one runs to its end (pack sd:13837). Without the flag the wait
    ends at `sd_lib.GATE_SLOT_SECONDS` and the gate posts `failure`.
    """
    import sd_local_gate  # the GitHub client and the gate load only for this verb
    from sd_ship_remote import Refusal as ShipRefusal
    root = sd_lib.repo_root(None)
    if root is None:
        raise Refusal("cwd is not inside a Git repository")
    try:
        result = sd_local_gate.post_head(root, args.head, base=args.base, slot_timeout=args.slot_timeout)
    except ShipRefusal as refusal:
        raise Refusal(str(refusal)) from None
    except sd_local_gate.SlotRanOut as error:
        print(f"error: {error} (exit {sd_gate_slots.RUN_NO_SLOT})", file=sys.stderr)
        return sd_gate_slots.RUN_NO_SLOT
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("status") == "success" else 1


def gate_check(args: argparse.Namespace) -> int:
    """`sd gate check` (sd:1912): run the local gate's check at HEAD and record its pass.

    A builder's plain `make check` leaves nothing a gate can trust. This runs
    the gate's own check -- a clean worktree at the committed HEAD, the gate's
    environment -- and a pass leaves the receipt `sd-ship prepare`'s gate and
    then the merge gate read at the same head and binding. Uncommitted work is
    not checked. Posts nothing. Prints the result as JSON and exits 0 on a
    pass, 1 otherwise.
    """
    import sd_gate_run  # the gate's run, which posts nothing; needed only here
    root = sd_lib.repo_root(None)
    if root is None:
        raise Refusal("cwd is not inside a Git repository")
    head = sd_lib.git_output(["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], root)
    if not head:
        raise Refusal("HEAD names no commit; commit first, then retry")
    database = args.database
    if database is None and (library := sd_lib.import_sd_db().module) is not None:
        database = library.default_path(os.environ.get("HOME"))
    if database is not None:
        build_first(database)
    try:
        with sd_store.opened(args.database):  # the repository's row and the child check read it too
            result = sd_gate_run.check_in_worktree(root, head, base=sd_gate_run.base_ref(args.base), database=database,
                                                   slot_timeout=sd_lib.GATE_SLOT_SECONDS)  # sd:2607
    except sd_gate_run.GateError as error:
        raise Refusal(str(error)) from None
    print(json.dumps(result, indent=2, sort_keys=True))
    scope = (result.get("report") or {}).get("scope")
    # Why no narrower scope applied (sd:2863). Not "full check": a check may still narrow itself (sd:11467).
    if isinstance(scope, dict) and scope.get("mode") == "full":
        print(f"sd gate check: check scope not narrowed: {scope.get('reason')}", file=sys.stderr)
    return 0 if result.get("status") == "success" else 1


def build_first(database: pathlib.Path) -> None:
    """Meet the hub's build refusal before `sd gate check` does any work, and follow none after (review of build/sd-3780).

    A satellite a build behind reads on the relaxed handshake (sd:13608), so its gate ran every check and met
    the refusal at its receipt write, where `sd`'s follow ran the whole gate again and left its worktree.
    A strict read here meets it first, in this verb alone: no other gate runs under a follow. The follow
    re-runs the verb before any check, or the refusal ends it in one line, as every refusal of `sd` does.
    Past the read the follow is off: a hub that moves builds while the checks run refuses the receipt,
    and the pass stands without one (`receipt_error`), not after a second run.
    """
    import sd_gate_receipts  # noqa: PLC0415 -- the gate loads only for this verb
    refused = sd_gate_receipts.build_refusal(database)
    if refused:
        raise Refusal(f"the hub refuses this build, so no check ran: {refused}")
    sd_lib.on_mismatch = None
    if sd_lib.import_sd_db().module is not None:
        from sd_db import hub  # noqa: PLC0415 -- the copy the gateway imported
        hub.on_mismatch = None


def repo_detect(args: argparse.Namespace) -> int:
    """`sd repo detect` (sd:12017): the policy this repository's files propose, beside the effective one.

    The repository is the one cwd is in, as for every command; `sd -C DIR repo detect` reads another.
    Prints one JSON object and writes nothing; `sd db repo declare PATH policy JSON` applies a proposal.
    A row or owner preset that does not read refuses, as every policy reader does.
    """
    root = sd_lib.repo_root(None)
    if root is None:
        raise Refusal("cwd is not inside a Git repository")
    found = sd_repo_detect.detect(root)
    try:
        declared = sd_lib.repo_declaration(root, "policy")
    except sd_lib.ConfigError as error:
        raise Refusal(str(error)) from None
    found["effective"] = sd_repo_policy.effective(declared)
    found["problems"] = sd_repo_policy.problems(found["proposed"])
    print(json.dumps({"path": str(root), **found}, indent=2, sort_keys=True))
    return 0
