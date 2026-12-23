"""Lane trains: the speculative gate, stacking, landing a train and its members, the train pull request.

Part of `sd_lane`, split by verb (pack sd:11310); it imports lower lane siblings only.
It also holds the merge refusal and prepare step helpers a train reads.
"""

from __future__ import annotations

import contextlib
import functools
import json
import math
import os
import pathlib
import re
import signal
import sys
import tempfile
import threading
import time
from collections.abc import Collection
from typing import Any, Callable

import sd_lib
import sd_ship_workflow
from sd_lane_base import (
    CANCEL_SECONDS,
    CLAIM_LOST,
    DEPTH,
    HUB_UNAVAILABLE,
    NOT_PUT_BACK,
    PUBLISH_UNKNOWN,
    REASON_CHARS,
    RUNNER_MERGE_MANUAL,
    RUNNER_MERGE_UNKNOWN,
    SLOT_WAIT,
    TRAIN,
    TRAIN_SENT,
    Gate,
    LaneError,
    Queue,
    Ship,
    Stop,
    hub_database,
    lane_base,
    lane_git,
    on_hub,
    publish_git,
    read_queue,
    refresh_waiting,
    require_sd_db,
    runnable,
    runner_write,
    stamp_now,
    this_host,
    update,
)
from sd_lane_checks import left_stop
from sd_lane_git import at_head, catch_up_of, clean_merge, origin_default, read_git
from sd_lane_queue import TRAIN_LANDED


def default_runner_merge(root: pathlib.Path) -> str:
    """`repo.runner_merge` of the repository `root` is a checkout of, `auto` or `manual` (sd:3132).

    Resolved as `sd-ship`'s `row_merges` resolves it: `registered_for`, then
    the row's remote must name the GitHub repository the origin names. Raises
    `LaneError` with the reason when it cannot tell: no `sd_db`, a database
    that does not answer, no row, a row for another repository, or another
    value. A doubt never reads as `auto`.
    """
    imported = sd_lib.import_sd_db()
    if imported.module is None:
        raise LaneError(str(imported.problem), code=RUNNER_MERGE_UNKNOWN)
    from sd_db.database import connect, default_path  # noqa: PLC0415
    from sd_db.protection import github_slug  # noqa: PLC0415
    from sd_db.repos import policy_merge, registered_for  # noqa: PLC0415

    origin = lane_git(root, "config", "--get", "remote.origin.url")
    try:
        connection = connect(default_path(), write=False, check_build=True)
    except Exception as error:  # noqa: BLE001 -- every fault is "cannot tell", which merges nothing
        raise LaneError(f"the database did not answer: {error}", code=HUB_UNAVAILABLE if hub_fault_of(error)
                        else RUNNER_MERGE_UNKNOWN) from None
    try:
        row = sd_lib.repo_row(connection, registered_for(connection, str(root.resolve()), origin))
        value = None if row is None else policy_merge(row["declarations"])  # pack sd:7366: `policy.merge`
        own = github_slug(origin) if origin else None
        if row is None or own is None or github_slug(row["remote"] or "") != own:
            why = f"no repo row has the remote {origin}"
        elif value not in ("auto", "manual"):
            why = f"the repo row says {value!r}, neither auto nor manual"
        else:
            return str(value)
    except Exception as error:  # noqa: BLE001 -- as above
        if hub_fault_of(error):
            raise LaneError(f"{type(error).__name__}: {error}", code=HUB_UNAVAILABLE) from None
        why = f"{type(error).__name__}: {error}"
    finally:
        connection.close()
    raise LaneError(why, code=RUNNER_MERGE_UNKNOWN)


def merge_refusal(entry: dict[str, Any]) -> dict[str, Any] | None:
    """Why the runner may not merge `entry`, as a code and a reason; None when it may (sd:3132).

    The one authority check: `--manual` on the entry, or `repo.runner_merge`
    `auto` for its repository. `default_runner_merge` is read at the call, so
    a suite can replace it.
    """
    if entry.get("authority") == "manual":
        return None
    try:
        setting = default_runner_merge(pathlib.Path(entry["worktree"]))
    except Exception as error:  # noqa: BLE001 -- an unread setting authorises nothing
        hub = getattr(error, "code", None) == HUB_UNAVAILABLE  # put back as a hub fault, not stopped `prepared`
        return {"code": RUNNER_MERGE_UNKNOWN,
                "reason": f"repo.runner_merge cannot be read ({error}), and the entry has no --manual; merge by hand",
                **({"hub_fault": True, "step": "prepare"} if hub else {})}
    if setting == "auto":
        return None
    return {"code": RUNNER_MERGE_MANUAL, "reason": "repo.runner_merge is manual and the entry has no --manual; "
                                                   "merge by hand"}


def blocker_code(answer: dict[str, Any]) -> str | None:
    """The code of the blocker `sd-ship` answered with, or None."""
    return ((answer.get("workflow") or {}).get("blocker") or {}).get("code")


def coded(answer: dict[str, Any]) -> dict[str, str]:
    """`{"code": ...}` from an `sd-ship` answer's blocker, for a failed entry; `{}` when it names none."""
    code = blocker_code(answer)
    return {"code": code} if isinstance(code, str) and code else {}


def delivery_held(answer: dict[str, Any]) -> dict[str, Any]:
    """The fields that keep a merge `sd-ship` answered with its delivery pending from reading complete.

    The merge landed, so the entry is merged; its item is not delivered
    until the operator acts on the blocker (review of sd:9923). `{}` for
    any other answer.
    """
    if answer.get("delivery_pending") is not True:
        return {}
    why = (answer.get("workflow") or {}).get("next_action") or answer.get("delivery_error") or "no step named"
    return {"delivery_pending": True, "reason": f"merged; delivery pending: {why}"[:REASON_CHARS], **coded(answer)}


def answered_hub_fault(answer: dict[str, Any]) -> bool:
    """Whether `sd-ship` answered with a hub fault, which the next run retries (sd:3239)."""
    return blocker_code(answer) == sd_ship_workflow.HUB_UNAVAILABLE


def answered_retryable(answer: dict[str, Any]) -> bool:
    """Whether prepare refused retryably and says it spent no review pass; the next run retries it once (sd:3478).

    A refusal that does not say what it spent spent an unknown count, so it is not retried.
    """
    blocker = (answer.get("workflow") or {}).get("blocker") or {}
    spent = answer.get("passes_spent")
    return (blocker.get("retryable") is True and blocker.get("code") not in NOT_PUT_BACK
            and type(spent) is int and spent == 0)


def prepare_step(entry: dict[str, Any], worktree: pathlib.Path, log: pathlib.Path, ship: Ship,
                 renewed: Callable[[], None], deadline: float = math.inf,
                 defer: bool = False) -> tuple[dict[str, Any], pathlib.Path]:
    """`sd-ship prepare`'s answer and its log; the body and acceptance texts go to private temporary files.

    `defer` is a train member's: a head that needs the gate alone leaves it
    to the train's tip gate (`--defer-gate`, sd:13236).

    An incomplete review gets the one `--retry-review` an operator would
    give it, and no second (sd:3037); `renewed` renews the claim's lease
    first (`renew`, sd:3481). Each prepare's gate waits for a slot at most
    the run's budget left, read as it starts (`slot_wait_seconds`, pack sd:7412).
    """
    prepare_log = log.with_name(f"{log.name}.log")
    with tempfile.TemporaryDirectory(prefix="sd-lane-texts-") as private:  # 0700, removed with the step
        body = pathlib.Path(private) / "body.md"
        body.write_text(str(entry.get("body") or ""), encoding="utf-8")
        claim = [f"--{entry['claim']}"]
        if isinstance(entry.get("acceptance"), str):
            (pathlib.Path(private) / "acceptance.md").write_text(entry["acceptance"], encoding="utf-8")
            claim += ["--acceptance-file", str(pathlib.Path(private) / "acceptance.md")]
        closes = [part for number in entry.get("closes") or () for part in ("--item", str(number))]
        argv = ["-C", str(worktree), "prepare", "--item", str(entry["item"]), *closes, *claim, "--catch-up",
                "--title", entry["title"], "--body-file", str(body), "--json", *(["--defer-gate"] if defer else [])]
        prepared = ship([*argv, "--slot-timeout", str(slot_wait_seconds(deadline, clock()))], prepare_log)
        if blocker_code(prepared) == "review_incomplete":
            renewed()
            prepare_log = log.with_name(f"{log.name}-retry.log")
            prepared = ship([*argv, "--slot-timeout", str(slot_wait_seconds(deadline, clock())), "--retry-review"],
                            prepare_log)
    return prepared, prepare_log


def prepare_stop(entry: dict[str, Any], worktree: pathlib.Path, prepared: dict[str, Any]) -> dict[str, Any] | None:
    """The end prepare's answer gives the entry, or None at `ready_to_send`.

    An answer `merged` reconciled a merge that landed before its runner died
    at `step: merge` (sd:3482): the entry is merged at that commit, and no
    merge runs, when the merged head is the entry's head or prepare's
    catch-up of it. Any other head's merge, an earlier head's included, is
    an earlier pull request's, and fails the entry; so does a read that
    cannot tell.
    """
    if prepared.get("ok") and prepared.get("phase") == "merged":
        merged_head, expected = str(prepared.get("head") or ""), str(entry["expected_head"])
        try:
            ours = bool(merged_head) and (merged_head == expected or catch_up_of(worktree, merged_head, expected))
        except LaneError as error:  # unknown is not "ours"
            return {"status": "failed", "step": "prepare", "phase": "merged",
                    "reason": f"prepare answered sd-ship's merge of {merged_head}; whether it is of {expected} "
                              f"is unknown: {error}"[:REASON_CHARS]}
        if ours:
            return {"status": "merged", "merge_commit": prepared.get("merge_commit"), "reconciled": True,
                    **delivery_held(prepared)}
        return {"status": "failed", "step": "prepare", "phase": "merged",
                "reason": f"prepare answered sd-ship's merge of {merged_head or 'an unrecorded head'}, not this "
                          f"entry's head {expected} or its catch-up; read the ship receipt before enqueueing it again"}
    if prepared.get("ok") and prepared.get("phase") == "ready_to_send":
        return None
    return {"status": "failed", "step": "prepare", "phase": prepared.get("phase"),
            "reason": str(prepared.get("error") or prepared.get("code") or "prepare did not reach ready_to_send")[:REASON_CHARS],
            **({"hub_fault": True} if answered_hub_fault(prepared) else
               {"slot_wait": True} if blocker_code(prepared) == SLOT_WAIT else
               {"retryable": True} if answered_retryable(prepared) else {}), **coded(prepared)}


class SpeculativeGate(threading.Thread):
    """A speculative gate's thread, which a stopped run cancels (sd:3361).

    The gate's `sd-check` runs as a process group's leader; `started` records
    that group while it runs. `cancel_gate` ends the group and waits a bounded time,
    so a stopped run frees its runner lock instead of waiting on the check. A
    group that starts after the cancel is ended at once.
    """

    def __init__(self, target: Callable[[], None], name: str, follower: tuple[str, str] = ("", ""),
                 chain: tuple[str, ...] = (), deadline: float = math.inf) -> None:
        super().__init__(target=target, name=name)
        self.follower, self.chain = follower, chain  # the gated entry's (id, head); the ids predicted to land first
        self.deadline = deadline  # read as the gate launches: one past it runs none (sd:9899)
        self.why = "the run stopped, so it ended this gate (sd:3361)"
        self.cancelled = False
        self.landed: list[str] = []  # the chain's ids this run saw merge, in order (note #72581)
        self.group: int | None = None
        self.below: dict[int, sd_lib.Table | None] = {}  # each group's read before its first signal (pack sd:9392)
        self.guard = threading.RLock()  # `signal_gate` may run in a SIGTERM handler while this thread holds it

    def started(self, group: int | None) -> None:
        """Record the gate's group, or None as it ends; one that starts after the cancel is ended here.

        That late group gets its own read and its full grace from its own
        TERM (`sd_lib.end_late_group`, pack sd:9392), outside the guard, so
        a signal to the gate waits on none of it, and unrecorded, so none
        cuts that grace short."""
        with self.guard:
            late = self.cancelled and group is not None
            self.group = None if late else group
        if late and group is not None:
            sd_lib.end_late_group(group)

    def signal_gate(self, number: int) -> None:
        """Mark the gate cancelled and send `number` to its group, if one runs.

        Each group's first signal reads the groups below it first, and the
        SIGKILL reaches what each read found, and what a walk from each
        group's members finds now (`sd_lib.kill_below`, pack sd:9392). A
        signal that lands in the read still sends `number` to the group.
        """
        with self.guard:
            self.cancelled = True
            if (group := self.group) is not None and group not in self.below:
                self.below[group] = sd_lib.read_or_term(sd_lib.process_table, lambda: end_group(group, number))
            try:
                if number == signal.SIGKILL:  # a cleared group leaves what was read (rule 1)
                    self.kill_left()
            finally:
                if self.group is not None:  # registered, so unreaped: the number is its own
                    end_group(self.group, number)

    def cancel_gate(self) -> bool:
        """End the gate's group, SIGTERM then SIGKILL, each followed by up to `CANCEL_SECONDS`; whether it ended.

        A gate that ended on the SIGTERM still has the sessions read below
        it then killed: its leader's exit left them to no one (`kill_left`).
        Once the TERM is out, the SIGKILL step runs whatever interrupts the
        read or the wait, then the interruption goes on (pack sd:9392)."""
        ended = False
        try:
            self.signal_gate(signal.SIGTERM)
            with contextlib.suppress(RuntimeError):  # not started yet: `started` ends a group that starts later
                self.join(CANCEL_SECONDS)
            ended = not self.is_alive()
        finally:
            if ended:
                self.kill_left()
            else:
                self.signal_gate(signal.SIGKILL)
        if ended:
            return True
        with contextlib.suppress(RuntimeError):
            self.join(CANCEL_SECONDS)
        return not self.is_alive()

    def kill_left(self) -> None:
        """SIGKILL each session read below the gate's groups before their first signal that is still that session."""
        with self.guard:
            if not self.below:
                return
            table, interrupted = sd_lib.read_after()
            # A copy: `signal_gate` from a SIGTERM handler may add to it here (pack sd:9600).
            for group, below in list(self.below.items()):
                sd_lib.kill_below(group, below, table)
            if interrupted is not None:
                raise interrupted


end_group = sd_lib.signal_group


def gate_run() -> Any:
    """`sd_gate_run.run_child` that tells the speculative gate running it about its group (sd:3361)."""
    import sd_gate_run  # noqa: PLC0415 -- the gate loads only for a speculation
    current = threading.current_thread()
    hook = current.started if isinstance(current, SpeculativeGate) else None
    return functools.partial(sd_gate_run.run_child, started=hook)


def default_gate(root: pathlib.Path, head: str, base: str) -> dict[str, Any]:
    """`sd gate check`'s run at `head` against `base`, which leaves the receipt prepare reads.

    It waits for its slot behind every other waiter, the claimed entry's prepare among them (sd:13046)."""
    import sd_gate_run  # noqa: PLC0415 -- the gate loads only for a speculation
    library = sd_lib.import_sd_db().module
    if library is None:
        raise LaneError("no sd_db library, so a pass would leave no receipt")
    result = sd_gate_run.check_in_worktree(root, head, base=base, database=library.default_path(os.environ.get("HOME")),
                                           run=gate_run(), slot_timeout=sd_lib.GATE_SLOT_SECONDS, speculative=True)
    if result.get("status") == "success":  # a red gate fails the entry at its turn whatever a review says
        result["early_review"] = review_landing(root, head, base)
    return result


#: What an early review records of `sd-review`'s answer beside the verdict: who read it, what it held back, the
#: base a reader that read the checkout stands for (ruling #129933), and the lens it read through (sd:13401).
EARLY_FIELDS = ("reviewed_by", "rebuttals", "covers_from", "lens")


def review_landing(root: pathlib.Path, head: str, base: str,
                 review: Callable[[list[str], pathlib.Path], str] | None = None) -> dict[str, Any]:
    """sd:13935. The lane's review of the predicted landing `head` from `base`, run while the entry waits.

    `head` is the entry's predicted catch-up commit P, `base` the predicted landing L of the entries
    ahead. `sd-review --scope branch --challenge --base L` reads L..P in a scratch worktree, the diff the
    entry's prepare would review at its turn, with the builder precheck for its gate: the speculative
    gate just ran the full one. Its verdict is recorded under `sd_lib.early_review_key`, bound to the
    trees of P and L, and `sd_ship_review.early_review` lets a passing one cover the real catch-up
    that holds those trees (operator ruling 2026-12-13). A blocking verdict stands on the entry's
    `speculation`, a turn early. Content already reviewed under the same binding is not reviewed
    again, so a later run's speculation spends no second pass. Any fault reviews nothing: the entry is
    reviewed in full at its turn.
    """
    try:
        return landing_review_of(root, head, base, review or run_review)
    except Exception as error:  # an early review that fails stops nothing; prepare reviews in full
        return {"status": "error", "reason": f"{type(error).__name__}: {error}"[:600]}


def run_review(argv: list[str], tree: pathlib.Path) -> str:
    """`argv` in `tree` as a process group a stopped run's cancel ends (sd:3361); its stdout."""
    current = threading.current_thread()
    hook = current.started if isinstance(current, SpeculativeGate) else None
    try:
        done = sd_lib.run_group(argv, cwd=tree, env=dict(os.environ), timeout=sd_lib.gate_check_seconds(), started=hook)
    except sd_lib.GroupTimeout:
        raise LaneError(f"the review passed {sd_lib.gate_check_seconds()}s and was stopped") from None
    return done.stdout


def landing_inputs(root: pathlib.Path, head: str, base: str) -> str | tuple[Any, str, str, dict[str, Any], list[str]]:
    """What an early review needs, (library, repository, branch, binding, trees), or why it cannot run."""
    library = sd_lib.import_sd_db().module
    github = sd_lib.github_head(root)
    branch = lane_git(root, "symbolic-ref", "--quiet", "--short", "HEAD")
    binding = sd_lib.lead_review_binding(root)
    trees = [lane_git(root, "rev-parse", "--verify", "--quiet", f"{commit}^{{tree}}") for commit in (head, base)]
    if library is None:
        return "no sd_db library, so no verdict could be recorded"
    if github is None:
        return "origin is not one github.com repository"
    if not branch:
        return "the entry's worktree is on no branch"
    if binding is None:
        return "the review binding does not read"
    read = [tree for tree in trees if tree]
    if len(read) != len(trees):
        return "the predicted commits do not read"
    return library, f"{github[0]}/{github[1]}", branch, binding, read


def landing_review_of(root: pathlib.Path, head: str, base: str,
                    review: Callable[[list[str], pathlib.Path], str]) -> dict[str, Any]:
    inputs = landing_inputs(root, head, base)
    if isinstance(inputs, str):
        return {"status": "skipped", "reason": inputs}
    library, repository, branch, binding, trees = inputs
    key = sd_lib.early_review_key(repository, branch)
    database = library.default_path(os.environ.get("HOME"))
    with contextlib.closing(library.connect(database)) as connection:
        row = connection.execute("SELECT body FROM state WHERE id = (SELECT MAX(id) FROM state "
                                 "WHERE kind = 'checkpoint' AND key = ?)", (key,)).fetchone()
    try:
        last = json.loads(row["body"]) if row else None
    except ValueError:
        last = None
    if (isinstance(last, dict) and [last.get("tree"), last.get("base_tree")] == trees
            and not last.get("lens")  # the review below is plain, and one kind answers for itself alone (sd:13401)
            and sd_lib.same_review_binding(last.get("binding"), binding)):
        return {"status": last.get("status"), "reason": "this content's early review is recorded", "head": last.get("head")}
    argv = [sys.executable, str(sd_lib.pack_file("sd-review")), "--scope", "branch", "--challenge", "--precheck-only",
            "--json", "--database", str(database), "--base", base, "--branch", branch]  # the scratch tree is on none
    with tempfile.TemporaryDirectory(prefix="sd-lane-review-") as parent:
        tree = pathlib.Path(parent) / "tree"
        if scratch_git(root, "worktree", "add", "--quiet", "--detach", str(tree), head) is None:
            return {"status": "skipped", "reason": "the scratch worktree could not be made"}
        try:
            output = review(argv, tree)
        finally:
            scratch_git(root, "worktree", "remove", "--force", str(tree))
    result = json.loads(output)
    why = early_refusal(result, head, base, binding)
    if why is not None:
        return {"status": "skipped", "reason": why}
    status = result["status"]
    blockers = [row for row in result.get("findings") or () if isinstance(row, dict)
                and row.get("disposition") == "blocking"] if status == "blocking" else []
    import sd_ship_review  # noqa: PLC0415 -- the review code loads only for an early review
    held = sd_ship_review.held_back(result)
    body = {"repository": repository, "branch": branch, "head": head, "base": base, "tree": trees[0],
            "base_tree": trees[1], "status": status, "binding": result["binding"], "challenge": True,
            "copilot_automatic": ((result.get("remote_reviews") or {}).get("copilot") or {}).get("automatic"),
            **{name: result.get(name) for name in EARLY_FIELDS},
            **({"findings": blockers} if status == "blocking" else {"held": held})}
    with contextlib.closing(library.connect(database)) as connection:
        library.record_state(connection, "checkpoint", key=key, body=body)
    return {"status": status, "blockers": len(blockers), "head": head}


def early_refusal(result: Any, head: str, base: str, binding: dict[str, Any]) -> str | None:
    """Why `sd-review`'s answer cannot stand as the early verdict, or None: checked before any field is used."""
    if not isinstance(result, dict) or result.get("status") not in ("clean", "advisory", "blocking"):
        return f"the review ended {result.get('status') if isinstance(result, dict) else 'unreadable'}"
    subject = result.get("subject")
    if not isinstance(subject, dict) or (subject.get("head"), subject.get("base")) != (head, base):
        return "the review read another diff than the predicted landing's"
    requested, completed = result.get("requested_reviews"), result.get("completed_reviews")
    if type(requested) is not int or type(completed) is not int or not 1 <= requested <= completed \
            or result.get("review_shortfall"):
        return "the review fell short of its policy"
    if not isinstance(result.get("binding"), dict) or sd_lib.review_binding_moved(result["binding"], binding):
        return "the review binding moved during the review"
    if not isinstance(result.get("findings"), list):
        return "the review named no findings list"
    if result.get("covers_from") != base:  # only readers handed patches, so none read a whole file (ruling #129933)
        return "no reader read the whole files"
    return None


def scratch_git(tree: pathlib.Path, *args: str) -> str | None:
    """`git` for a speculation: stripped stdout, or None on any failure.

    No hook runs, since what a hook does is not what prepare's merge makes.
    It runs through the gate's `gate_git`, whose bound a worktree of the whole
    tree, or a fetch, needs on a loaded machine; `sd_lib`'s 15 s is too short.
    """
    import sd_gate_run  # noqa: PLC0415 -- the gate loads only for a speculation
    try:
        return sd_gate_run.gate_git(tree, "-c", "core.hooksPath=/dev/null", *args)
    except sd_gate_run.GateError:
        return None


class OutOfBudget(Exception):
    """A setup step that would start past the run's deadline (`budget_git`); its setup skips with `OUT_OF_BUDGET`."""


def budget_git(deadline: float, tree: pathlib.Path, *args: str) -> str | None:
    """`scratch_git`, started only before `deadline`, else `OutOfBudget`: each step may take a minute (sd:9899).

    Cleanup (`merge --abort`, `worktree remove`) calls `scratch_git` itself, so it runs past the deadline.
    """
    if clock() >= deadline:
        raise OutOfBudget
    return scratch_git(tree, *args)


def catch_up_in(tree: pathlib.Path, ref: str, message: str, deadline: float = math.inf) -> bool:
    """Merge `ref` into the scratch worktree's HEAD as `sd-ship prepare --catch-up` does; False on a conflict."""
    if budget_git(deadline, tree, "merge", "--no-ff", "--no-edit", "--no-verify", "-m", message, ref) is not None:
        return True
    scratch_git(tree, "merge", "--abort")
    return False


def predict(ahead: list[dict[str, Any]], following: dict[str, Any], deadline: float = math.inf) -> dict[str, Any]:
    """`{"head", "base"}` for `following`'s gate once the `ahead` entries land in order, or `{"skipped": why}`.

    `base` stands in for the last entry's squash merge: the chain of each
    entry's catch-up merge's tree, as a commit on the one before, from the
    fetched base branch (`landings`). `head` is `following`'s catch-up merge
    onto `base`, so its tree is the one `following`'s prepare will gate.
    A fetch that crosses `deadline` builds nothing more.
    """
    import sd_gate_receipts  # noqa: PLC0415 -- the declaration reader loads only for a speculation
    root = pathlib.Path(following["worktree"])
    for row, whose in [*((row, f"sd:{row['item']}'s") for row in ahead), (following, "its")]:
        if lane_git(pathlib.Path(row["worktree"]), "rev-parse", "HEAD") != row["expected_head"]:
            return {"skipped": f"{whose} worktree's HEAD moved from the queued head"}
    try:
        branch = lane_base(root)
    except LaneError as error:
        return {"skipped": str(error)}
    remote = f"refs/remotes/origin/{branch}"
    if not branch:
        return {"skipped": "origin/HEAD names no base branch"}
    if scratch_git(root, "fetch", "--quiet", "--no-tags", "origin", f"refs/heads/{branch}:{remote}") is None:
        return {"skipped": f"origin/{branch} could not be fetched"}
    if clock() >= deadline:
        return {"skipped": OUT_OF_BUDGET}
    fork = lane_git(root, "rev-parse", "--verify", "--quiet", remote)
    with tempfile.TemporaryDirectory(prefix="sd-lane-speculate-") as parent:
        tree = pathlib.Path(parent) / "tree"
        if not fork or scratch_git(root, "worktree", "add", "--quiet", "--detach", str(tree), fork) is None:
            return {"skipped": "the scratch worktree could not be made"}
        try:
            landed = landings(tree, ahead, following, fork, branch, deadline)
            if "skipped" in landed:
                return landed
            try:
                keyed = sd_gate_receipts.keyed_by_tree(tree)
            except sd_lib.DatabaseUnreadable as error:
                return {"skipped": f"{sd_gate_receipts.REUSE_DECLARATION} cannot be read: {error}"}
            if not keyed:
                return {"skipped": f"no tree key in {sd_gate_receipts.REUSE_DECLARATION}, so prepare could not reuse a pass"}
            head = budget_git(deadline, tree, "rev-parse", "HEAD")
        except OutOfBudget:
            return {"skipped": OUT_OF_BUDGET}
        finally:
            scratch_git(root, "worktree", "remove", "--force", str(tree))
    return {"head": head, "base": landed["base"]} if head else {"skipped": "the merged head could not be read"}


def landings(tree: pathlib.Path, ahead: list[dict[str, Any]], following: dict[str, Any], fork: str,
             branch: str, deadline: float = math.inf) -> dict[str, Any]:
    """In the scratch `tree`, each `ahead` entry's landing as a commit on the one before, from `fork`.

    It leaves `following`'s catch-up onto the last landing checked out, and
    answers `{"base": that landing}`, or `{"skipped": why}` on a conflict.
    A step that would start past `deadline` raises `OutOfBudget`.
    """
    landed, onto, message = fork, f"origin/{branch}", f"Merge origin/{branch}"

    def merged_onto(row: dict[str, Any], whose: str) -> str | None:
        if budget_git(deadline, tree, "checkout", "--quiet", "--detach", row["expected_head"]) is None:
            return "the predicted landing could not be built"
        return None if catch_up_in(tree, landed, message, deadline) else f"{whose} conflicts with {onto}"
    for row in ahead:
        why = merged_onto(row, f"sd:{row['item']}")
        if why is not None:
            return {"skipped": why}
        landed = budget_git(deadline, tree, "commit-tree", "HEAD^{tree}", "-p", landed, "-m",
                            f"sd-ship lane: sd:{row['item']} as predicted to land") or ""
        if not landed:
            return {"skipped": "the predicted landing could not be built"}
        onto = f"sd:{row['item']}'s predicted landing"
    why = merged_onto(following, "it")
    return {"base": landed} if why is None else {"skipped": why}


def speculate(entry: dict[str, Any], queue: Queue, gate: Gate,
              gates: list[SpeculativeGate] | tuple[()] = (), deadline: float = math.inf) -> list[SpeculativeGate]:
    """The next entries' gates on the landings predicted ahead of them, not yet started.

    The caller holds each before it starts it, so a SIGTERM during the start still ends it (sd:5776).

    Up to `DEPTH` followers: the next entry on `entry`'s landing, the one
    after it on both (pack sd:7412). An entry the runner may not merge
    (`merge_refusal`) stops prepared and never lands, so nothing past it is
    predicted. A follower one of `gates` already gated is skipped, so no
    entry is gated twice, and at most `DEPTH` gates run at once. Past
    `deadline` none is set up, and one whose setup crosses it starts no
    gate: its machine time is prepare's (`OUT_OF_BUDGET`). The clock is
    read again before each prediction starts, after the queue read and
    after the prediction before it.
    """
    if clock() >= deadline:
        return []
    try:
        if freeze_of(queue) is not None:  # sd:13166: a freeze lets one entry run, so nothing is gated beside it
            return []
        rows = read_queue(queue)
    except LaneError:  # a hub fault here left the claimed entry running under a runner that raised (sd:4184)
        return []
    followers = [row for row in rows if runnable(row)][:DEPTH]
    gated = {held.follower for held in gates}
    running = sum(held.is_alive() for held in gates)
    chain, made = [entry], list[SpeculativeGate]()
    for following in followers:
        if merge_refusal(chain[-1]) is not None:
            break
        if (following["id"], following["expected_head"]) not in gated:
            made += speculate_one(chain, following, queue, gate, busy=running + len(made) >= DEPTH,
                                  deadline=deadline)
        chain.append(following)
    return made


def speculate_one(chain: list[dict[str, Any]], following: dict[str, Any], queue: Queue, gate: Gate,
                  busy: bool, deadline: float = math.inf) -> list[SpeculativeGate]:
    """`following`'s gate once the `chain` entries land, as a list of one, or none.

    `busy` says `DEPTH` speculative gates still run. Any entry with no
    worktree of its own on this host gets no gate (sd:3283). What happened
    goes on `following` as `speculation`, and the gate's whole result to a
    log beside the others.
    """
    host, chain = this_host(), list(chain)  # the caller's list grows on after this returns

    def record_speculation(fields: dict[str, Any]) -> None:
        def on_follower(entries: list[dict[str, Any]]) -> None:
            for row in entries:
                if row["id"] == following["id"]:
                    row["speculation"] = {"after": chain[-1]["item"], "depth": len(chain), **fields}
        with contextlib.suppress(LaneError, OSError):  # a note that cannot be written stops nothing
            update(queue, on_follower)
    def own_tree_here(row: dict[str, Any]) -> bool:
        return tree_here(row, host)
    items = " or ".join(f"sd:{row['item']}" for row in [*chain, following])
    try:
        plan = ({"skipped": f"{DEPTH} earlier speculative gates still run"} if busy else
                {"skipped": OUT_OF_BUDGET} if clock() >= deadline else
                {"skipped": f"no worktree on this host for {items}; a lane worktree is made only when its entry runs"}
                if not all(own_tree_here(row) for row in [*chain, following]) else
                predict(chain, following, deadline))
    except Exception as error:  # a speculation that cannot be set up gates nothing; the lane goes on
        plan = {"skipped": f"{type(error).__name__}: {error}"[:600]}
    if "skipped" not in plan and clock() >= deadline:
        plan = {"skipped": OUT_OF_BUDGET}
    if "skipped" in plan:
        record_speculation({"status": "skipped", "reason": plan["skipped"]})
        return []
    log = queue.lane / "logs" / f"speculate-{following['item']}-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}.log"
    record_speculation({"status": "running", **plan, "log": str(log), "log_host": this_host()})

    def run_gate() -> None:
        if clock() >= thread.deadline:  # setup ended in time, but the launch came late
            record_speculation({"status": "skipped", "reason": OUT_OF_BUDGET})
            return
        try:
            result = gate(pathlib.Path(following["worktree"]), plan["head"], plan["base"])
            fields = {"status": result.get("status"), "summary": str(result.get("summary"))[:300],
                      "receipt": "recorded" if result.get("receipt_revision") is not None else
                      result.get("receipt_skipped") or result.get("receipt_error") or "none",
                      **({"review": result["early_review"]} if isinstance(result.get("early_review"), dict) else {})}
        except Exception as error:
            result = fields = {"status": "error", "reason": f"{type(error).__name__}: {error}"[:600]}
        if thread.cancelled:
            fields = {"status": "cancelled", "reason": thread.why}
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(json.dumps(result, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
        record_speculation({**plan, "log": str(log), "log_host": this_host(), **fields})
    thread = SpeculativeGate(run_gate, f"sd-lane-speculate-{following['item']}",
                             (following["id"], following["expected_head"]), tuple(row["id"] for row in chain),
                             deadline)
    return [thread]


def tree_here(row: dict[str, Any], host: str) -> bool:
    """Whether `row` was enqueued on `host` and its worktree is here: only then is it predicted (sd:3283)."""
    return row.get("enqueued_on") == host and pathlib.Path(str(row.get("worktree") or "")).is_dir()


def lane_train(environ: dict[str, str] | None = None) -> int:
    """This machine's `sd.lane_train`, entries one train gates at once, 1 to 9; `TRAIN` when unset (sd:9899).

    A value that does not match, or a config that cannot be read, is the
    default, as `lane_parallel` reads: a bad file never stops a run.
    """
    try:
        value = sd_lib.file_setting("lane_train", environ)
    except sd_lib.ConfigError:
        return TRAIN
    return int(value) if value else TRAIN


def train_members(entry: dict[str, Any], queue: Queue, size: int) -> list[dict[str, Any]]:
    """`entry` and the pending entries after it one train stacks, up to `size`, or none for a train of one.

    Each member has its worktree on this host. An entry the runner may not
    merge (`merge_refusal`) never lands, so it ends the train.
    """
    rows, host = read_queue(queue), this_host()
    if size < 2 or not tree_here(entry, host):
        return []
    members = [entry]
    for row in (row for row in rows if runnable(row) and row["id"] != entry["id"]):
        if len(members) >= size or merge_refusal(members[-1]) is not None or not tree_here(row, host) \
                or TRAIN_SENT in row or row.get("resume"):  # `sent_train_settled` or `resumed_merge` at its own claim
            break
        members.append(row)
    return members if len(members) > 1 else []


def stack(tree: pathlib.Path, members: list[dict[str, Any]], fork: str, branch: str,
          deadline: float = math.inf) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], str]]]:
    """In the scratch `tree`, each member's catch-up onto the landing before it, from `fork` (sd:9899).

    Answers the placed members, each `{"row", "head", "base"}`: `head` is
    its catch-up merge, the tree its prepare gates, and `base` the landing
    under it, as `landings` predicts one. A member that conflicts with the
    stack drops out with why; the next member stacks without it. A step
    that would start past `deadline` raises `OutOfBudget`, and
    `train_stack` skips.
    """
    landed, placed, dropped = fork, list[dict[str, Any]](), list[tuple[dict[str, Any], str]]()
    for row in members:
        onto = f"sd:{placed[-1]['row']['item']}'s predicted landing" if placed else f"origin/{branch}"
        if budget_git(deadline, tree, "checkout", "--quiet", "--detach", "--force", row["expected_head"]) is None:
            dropped.append((row, "its queued head could not be checked out"))
            continue
        if not catch_up_in(tree, landed, f"Merge origin/{branch}", deadline):
            dropped.append((row, f"it conflicts with {onto}"))
            continue
        head = budget_git(deadline, tree, "rev-parse", "HEAD")
        after = budget_git(deadline, tree, "commit-tree", "HEAD^{tree}", "-p", landed, "-m",
                           f"sd-ship lane: sd:{row['item']} as predicted to land")
        if not head or not after:
            dropped.append((row, "its predicted landing could not be built"))
            continue
        placed.append({"row": row, "head": head, "base": landed})
        landed = after
    return placed, dropped


def receipt_of(result: dict[str, Any]) -> Any:
    """What a gate result says of its receipt, as a speculation records it."""
    return ("recorded" if result.get("receipt_revision") is not None else
            result.get("receipt_skipped") or result.get("receipt_error") or "none")


def mark_train(queue: Queue, fields: dict[str, dict[str, Any]], items: list[int]) -> None:
    """Write each member's `train` record from `fields`, by entry id; a write that fails stops nothing."""
    def on_members(entries: list[dict[str, Any]]) -> None:
        for row in entries:
            if row["id"] in fields:
                row["train"] = {"items": items, "at": stamp_now(), **fields[row["id"]]}
    with contextlib.suppress(LaneError, OSError):
        update(queue, on_members)


#: Why a train or speculation set up past the run's deadline gates nothing: the time left is prepare's.
OUT_OF_BUDGET = "the run's budget ran out during the setup, so its time left is the claimed entry's prepare"


def train_stack(members: list[dict[str, Any]], deadline: float = math.inf) -> dict[str, Any]:
    """`{"fork", "placed", "dropped"}` for the members stacked on the fetched base, or `{"skipped": why}`.

    Each costly step starts only before `deadline`: the members' read
    may cross it before the fetch, and a fetch or stack that crosses it
    skips the train.
    """
    if clock() >= deadline:
        return {"skipped": OUT_OF_BUDGET}
    import sd_gate_receipts  # noqa: PLC0415 -- the declaration reader loads only for a train
    root = pathlib.Path(members[0]["worktree"])
    try:
        branch = lane_base(root)
    except LaneError as error:
        return {"skipped": str(error)}
    remote = f"refs/remotes/origin/{branch}"
    if not branch or scratch_git(
            root, "fetch", "--quiet", "--no-tags", "origin", f"refs/heads/{branch}:{remote}") is None:
        return {"skipped": "origin/HEAD could not be fetched"}
    if clock() >= deadline:
        return {"skipped": OUT_OF_BUDGET}
    fork = lane_git(root, "rev-parse", "--verify", "--quiet", remote)
    with tempfile.TemporaryDirectory(prefix="sd-lane-train-") as parent:
        tree = pathlib.Path(parent) / "tree"
        if not fork or scratch_git(root, "worktree", "add", "--quiet", "--detach", str(tree), fork) is None:
            return {"skipped": "the scratch worktree could not be made"}
        try:
            if not sd_gate_receipts.keyed_by_tree(tree):
                return {"skipped": f"no tree key in {sd_gate_receipts.REUSE_DECLARATION}, so prepare could not "
                                   "reuse a pass"}
            placed, dropped = stack(tree, members, fork, branch, deadline)
        except OutOfBudget:
            return {"skipped": OUT_OF_BUDGET}
        except sd_lib.DatabaseUnreadable as error:
            return {"skipped": f"{sd_gate_receipts.REUSE_DECLARATION} cannot be read: {error}"}
        finally:
            scratch_git(root, "worktree", "remove", "--force", str(tree))
    if clock() >= deadline:
        return {"skipped": OUT_OF_BUDGET}
    return {"fork": fork, "placed": placed, "dropped": dropped}


def gate_top(top: dict[str, Any], gate: Gate, thread: SpeculativeGate) -> dict[str, Any]:
    """The top's `train` record once its gate ran on the landing under it, as its prepare will gate it.

    The gate's own receipt is the top's: no result is replayed under
    another binding, so a pass whose receipt the gate withheld leaves none.
    A train cancelled before its gate starts runs none.
    """
    record = {"after": list(thread.chain), "head": top["head"], "base": top["base"]}
    if thread.cancelled:
        return {**record, "status": "cancelled", "reason": thread.why}
    if clock() >= thread.deadline:  # setup ended in time, but the launch came late
        return {**record, "status": "skipped", "reason": OUT_OF_BUDGET}
    try:
        result = gate(pathlib.Path(top["row"]["worktree"]), top["head"], top["base"])
    except Exception as error:  # a gate that cannot run gates nothing; the top's prepare gates it
        return {**record, "status": "error", "reason": f"{type(error).__name__}: {error}"[:600]}
    return {**record, "status": "cancelled" if thread.cancelled else result.get("status"),
            "summary": str(result.get("summary"))[:300], "receipt": receipt_of(result),
            **({"reason": thread.why} if thread.cancelled else {})}


def stacked_top(members: list[dict[str, Any]], queue: Queue, deadline: float = math.inf) -> dict[str, Any] | None:
    """The placed top of the members' stack, built here in the runner's thread, or None for no train gate.

    The git work runs where `predict` runs a speculation's, so a TERM ends
    it and the gate never starts. A member that conflicts drops out, so the
    top is gated past it, where a speculation stops at the conflict; a
    member below the top gets no record, as its speculation and prepare
    gate its own tree. What else happened goes on the members as `train`.
    """
    items = [row["item"] for row in members]
    try:
        stacked = train_stack(members, deadline)
    except Exception as error:  # a train that cannot stack gates nothing; each member ships alone
        stacked = {"skipped": f"{type(error).__name__}: {error}"[:600]}
    if "skipped" in stacked:
        mark_train(queue, {row["id"]: {"status": "skipped", "reason": stacked["skipped"]} for row in members}, items)
        return None
    placed = stacked["placed"]
    mark_train(queue, {row["id"]: {"status": "dropped", "reason": f"{why}; it rides the next train"}
                       for row, why in stacked["dropped"]}, items)
    return {**placed[-1], "below": tuple(held["row"]["id"] for held in placed[:-1])} if len(placed) > 1 else None


def start_train(entry: dict[str, Any], queue: Queue, gate: Gate, environ: dict[str, str],
                gates: list[SpeculativeGate], deadline: float = math.inf) -> SpeculativeGate | None:
    """The train `entry` heads, as a gate thread not yet started, or None for no train gate (sd:9899).

    The stack is built before the thread exists (`stacked_top`); the
    thread runs only the gate, whose group a cancel ends. Its `follower`
    is the top, so the speculation that starts after it does not gate that
    entry twice, and a top one of `gates` already holds gets no second
    train. Its `chain` is the members below, so one that does not merge
    cancels the gate (`settle_gates`). A stack that crosses `deadline`
    starts none (`train_stack`), nor does a claim while `DEPTH` gates
    still run: the train counts against the speculation's limit, which
    counts the train in turn once it starts.
    """
    try:
        if freeze_of(queue) is not None:  # sd:13166: a freeze lets one entry run alone, with no train gate
            return None
        members = train_members(entry, queue, lane_train(environ))
    except LaneError:  # a hub fault: the claimed entry ships alone
        return None
    held = {gated.follower for gated in gates}
    if not members or (members[-1]["id"], members[-1]["expected_head"]) in held:
        return None
    if sum(gated.is_alive() for gated in gates) >= DEPTH:  # the speculation's limit: a train is one of them
        mark_train(queue, {row["id"]: {"status": "skipped", "reason": f"{DEPTH} earlier speculative gates still run"}
                           for row in members}, [row["item"] for row in members])
        return None
    top = stacked_top(members, queue, deadline)
    if top is None or (top["row"]["id"], top["row"]["expected_head"]) in held:
        return None
    items = [row["item"] for row in members]
    thread = SpeculativeGate(lambda: mark_train(queue, {top["row"]["id"]: gate_top(top, gate, thread)}, items),
                             f"sd-lane-train-{entry['item']}", (top["row"]["id"], top["row"]["expected_head"]),
                             top["below"], deadline)
    return thread


#: The branch a train pull request lands from, named by its tip (sd:9923).
TRAIN_BRANCH = "sd-train/{}"
#: The fence's refusal of a train whose member left the queue after the last read (sd:9923).
TRAIN_LEFT = "train_member_left"
#: A member row's mark, the head the train prepares it from; dropped once the row follows (round 3 of sd:9923).
TRAIN_PREPARING = "train_preparing"
#: The head that prepare answered for a marked row no read could follow; the claim takes it from origin (round 5).
TRAIN_PLACED = "train_placed"
#: A joined train member: its row, worktree, prepared head, the landing it joined onto and the merge it wrote.
Joined = tuple[dict[str, Any], pathlib.Path, str, str, str]


def land_as_train(entry: dict[str, Any], queue: Queue, ship: Ship, head: str, logs: pathlib.Path,
                  renewed: Callable[[], None], deadline: float = math.inf,
                  fence: Callable[[list[dict[str, Any]], str], None] = lambda members, tip: None) -> dict[str, Any] | None:
    """Land `entry` and the pending entries after it as one train pull request, or None for no train (sd:9923).

    `entry` is prepared at `head`. It joins first, onto the fetched base,
    and a join it cannot make ends the train before any other prepare.
    Each member after it prepares as its own claim would, then joins onto
    the landing before it; one that stops or refuses drops out and stays
    pending. With two or more joined, each still pending at its queued
    head, `land_train` gates the tip once and merges the train pull
    request, and each member after `entry` reconciles at once. Anything
    short of that lands nothing: `entry` merges alone, and each member's
    next claim prepares it again. Each member's `train` record says how
    it went; the answer goes on `entry`.
    """
    try:
        if freeze_of(queue) is not None:  # sd:13166: inside a freeze the excepted entry merges alone; no
            return None  # member is prepared or joined, so no frozen entry moves
        members = train_members(entry, queue, lane_train(queue.environ))
    except LaneError:  # a hub fault: the claimed entry merges alone
        return None
    members = members[:next((index for index, row in enumerate(members) if merge_refusal(row)), len(members))]
    if len(members) < 2:
        return None
    if clock() >= deadline:  # the time left is the claimed entry's merge
        return {"status": "skipped", "reason": OUT_OF_BUDGET}
    items, tree = [row["item"] for row in members], pathlib.Path(entry["worktree"])
    base = train_base(tree)
    if base is None:
        return {"status": "skipped", "reason": "origin/HEAD could not be fetched"}
    onto, why = join_member(entry, tree, head, base[1], ship, logs)
    if onto is None:
        return {"status": "skipped", "reason": f"sd:{entry['item']} did not join: {why}"}
    joined: list[Joined] = [(entry, tree, head, base[1], onto)]
    record: dict[str, dict[str, Any]] = {}
    for row in members[1:]:
        if clock() >= deadline:
            record[row["id"]] = {"status": "skipped", "reason": OUT_OF_BUDGET}
            break
        if waiting := refresh_waiting(queue.environ):  # each member is a prepare the refresh waits out (sd:13983)
            record[row["id"]] = {"status": "skipped", "reason": waiting}
            break
        renewed()
        row, placed, why = prepared_member(row, queue, ship, logs, renewed, deadline)
        if placed is not None:
            landing, why = join_member(row, pathlib.Path(row["worktree"]), placed, onto, ship, logs)
        if placed is None or landing is None:
            record[row["id"]] = {"status": "dropped", "reason": f"{why}; it rides the next train"}
            continue
        joined.append((row, pathlib.Path(row["worktree"]), placed, onto, landing))
        onto = landing
    answer = land_joined(joined, queue, ship, onto, base[0], logs, record, renewed, fence, deadline)
    mark_train(queue, record, items)
    return answer


def land_joined(joined: list[Joined], queue: Queue, ship: Ship, tip: str,
                branch: str, logs: pathlib.Path, record: dict[str, dict[str, Any]],
                renewed: Callable[[], None] = lambda: None,
                fence: Callable[[list[dict[str, Any]], str], None] = lambda members, tip: None,
                deadline: float = math.inf) -> dict[str, Any]:
    """`land_as_train`'s landing of the joined members at `tip`, each member's outcome written into `record`.

    A tip whose gate fails is bisected (`bisect_red`, sd:13236): the green
    prefix lands from its own gated tip, the first red member is recorded
    `red`, and the rest ride the next train. The red member is not failed
    here: no claim holds it, and its own claim's prepare gates it alone.
    """
    items = [row["item"] for row, *_ in joined]
    if len(joined) < 2:
        return {"status": "skipped", "items": items, "reason": "fewer than two members joined"}
    why = train_stop(joined, queue, renewed)
    if why is not None:
        return {"status": "skipped", "items": items, "reason": why}

    def fenced() -> str | None:
        try:
            fence([row for row, *_ in joined[1:]], tip)
        except LaneError as error:
            if error.code != TRAIN_LEFT:
                raise
            return str(error)
        return None
    # The rejoins take minutes, so the queue is read after them, and the fence reads it again in its own write.
    database = hub_database(queue.environ)
    landed = land_train(joined[0][1], tip, branch, items, lambda: train_stop(joined, queue, renewed) or fenced(),
                        checks=lambda: rejoin_stop(joined, ship, logs), database=database)
    if landed.get("red"):
        green, gated, why = bisect_red(joined, branch, database, deadline)
        if why:
            landed = {**landed, "reason": f"{landed.get('reason')}; its bisection stopped: {why}"[:600]}
        else:
            red = joined[green][0]
            record[red["id"]] = {"status": "red", "reason": f"the train gate turned red when sd:{red['item']} "
                                                            "joined; its own claim gates it alone"}
            for row, *_ in joined[green + 1:]:
                record[row["id"]] = {"status": "dropped",
                                     "reason": f"sd:{red['item']} turned the train red; it rides the next train"}
            joined, items = joined[:green], items[:green]
            landed = {**landed, "red_item": red["item"]}
            if len(joined) >= 2 and gated is not None:  # the lambdas read the prefix: `joined` is rebound
                tip = gated["tip"]
                landed = {**land_train(joined[0][1], tip, branch, items,
                                       lambda: train_stop(joined, queue, renewed) or fenced(),
                                       checks=lambda: rejoin_stop(joined, ship, logs), database=database,
                                       gated=gated), "red_item": red["item"]}
    if landed.get("status") != "merged":
        for row, *_ in joined[1:]:
            record[row["id"]] = {"status": "unknown" if landed.get("status") == "unknown" else "failed",
                                 "reason": str(landed.get("reason"))[:REASON_CHARS]}
        return {**landed, "items": items, "tip": tip}
    for row, tree, _head, *_ in joined[1:]:  # each reconciles now; a stop here leaves it to its next claim's prepare
        record[row["id"]] = {"status": "landed", "pull": landed.get("pull"), "reconciled": False}
        try:  # a member's failure is its own: the landed train stays the claimed entry's answer
            merged = ship(["-C", str(tree), "reconcile", "--item", str(row["item"]), "--json"],  # never a merge
                          logs.with_name(f"train-merge-{row['item']}-{logs.name}.log"))
        except Stop:
            raise
        except Exception as error:
            record[row["id"]]["reason"] = f"{type(error).__name__}: {error}"[:REASON_CHARS]
            continue
        held = delivery_held(merged)
        record[row["id"]].update(merge_commit=merged.get("merge_commit"), **held,
                                 reconciled=bool(merged.get("ok") and merged.get("phase") == "merged" and not held))
    return {**landed, "items": items, "tip": tip}


def train_stop(joined: list[Joined], queue: Queue,
                renewed: Callable[[], None]) -> str | None:
    """Why the joined train may not land now, or None: read again before the gate and right before the merge.

    A gate takes minutes, and a hold, cancel, freeze or lost claim that
    starts inside it must stop the merge it was gating (review of sd:9923).
    """
    try:
        renewed()
        frozen = freeze_stop(queue, [row["item"] for row, *_ in joined])
        if frozen is not None:
            return frozen
        rows = {row["id"]: row for row in read_queue(queue)}
        refused = merge_refusal(joined[0][0])
        if refused is not None:
            return f"sd:{joined[0][0]['item']}: {refused['reason']}"
        gone = [row["item"] for row, *_ in joined[1:]
                if not runnable(rows.get(row["id"]) or {}) or merge_refusal(rows[row["id"]]) is not None
                or rows[row["id"]].get("expected_head") != row["expected_head"]]
        if gone:
            return f"{', '.join(f'sd:{item}' for item in gone)} left the queue, moved or is held during the train"
        for row, *_ in joined:
            left = left_stop(row, queue, "merge")
            if left is not None:
                return f"sd:{row['item']}: {left.get('reason')}"
    except Stop:
        raise
    except LaneError as error:
        return f"the train could not be read again: {error}"
    return None


def rejoin_stop(joined: list[Joined], ship: Ship, logs: pathlib.Path) -> str | None:
    """Why a member does not join again onto the same landing as the same commit, or None (review of sd:9923).

    Each join runs the member's merge checks: its pull request open at its
    head, its approvals, its own checks, the freeze and the base. The gate
    takes minutes, so they are read again right before the merge; a join is
    dated by its parents, so an unchanged member writes the commit gated.
    """
    for row, tree, head, onto, commit in joined:
        again, why = join_member(row, tree, head, onto, ship, logs)
        if again != commit:
            return f"sd:{row['item']} {'joined as ' + again if again else 'no longer joins: ' + why} after the train gate"
    return None


def train_base(tree: pathlib.Path) -> tuple[str, str] | None:
    """`(branch, commit)` of the lane's base (`lane_base`) fetched now, or None."""
    try:
        branch = lane_base(tree)
    except LaneError:
        return None
    remote = f"refs/remotes/origin/{branch}"
    if not branch or scratch_git(
            tree, "fetch", "--quiet", "--no-tags", "origin", f"refs/heads/{branch}:{remote}") is None:
        return None
    commit = lane_git(tree, "rev-parse", "--verify", "--quiet", remote)
    return (branch, commit) if commit else None


def prepared_member(row: dict[str, Any], queue: Queue, ship: Ship, logs: pathlib.Path, renewed: Callable[[], None],
                    deadline: float) -> tuple[dict[str, Any], str | None, str]:
    """A pending member's row and prepared head, as its own claim would prepare it, or None with why not.

    The row is marked `TRAIN_PREPARING` before the prepare and follows the
    head the prepare left after it (`follow_prepare`); a mark or a follow
    that cannot be written drops the member, and a refusal before the
    prepare writes nothing.
    """
    tree = pathlib.Path(row["worktree"])
    try:
        if not at_head(tree, row["expected_head"]):
            return row, None, "its worktree moved from the queued head"
    except LaneError as error:
        return row, None, str(error)
    try:
        left = left_stop(row, queue, "merge")
    except LaneError as error:
        return row, None, str(error)
    if left is not None:
        return row, None, str(left.get("reason"))
    if not mark_row(queue, row, {TRAIN_PREPARING: row["expected_head"]}, drop=(TRAIN_PLACED,)):
        return row, None, "its row could not be marked before its prepare"
    prepared, _ = prepare_step(row, tree, logs.with_name(f"train-prepare-{row['item']}-{logs.name}"), ship,
                               renewed, deadline, defer=True)
    stopped = prepare_stop(row, tree, prepared)
    placed = None if stopped is not None else str(prepared.get("head"))
    followed = follow_prepare(queue, row, placed)
    if followed is None:
        return row, None, "its row could not follow its prepare; its own claim settles it"
    if stopped is not None:
        return followed, None, f"its prepare stopped: {stopped.get('reason') or stopped.get('status')}"
    return followed, placed, ""


def mark_row(queue: Queue, row: dict[str, Any], fields: dict[str, Any], drop: tuple[str, ...] = ()) -> bool:
    """Write `fields` on `row`, and drop `drop`, while it is pending at the head the train read; False when not."""
    def on_row(entries: list[dict[str, Any]]) -> bool:
        mine = next((each for each in entries if each["id"] == row["id"]), None)
        if mine is None or mine.get("status") != "pending" or mine.get("expected_head") != row["expected_head"]:
            return False
        mine.update(fields)
        for key in drop:
            mine.pop(key, None)
        return True
    try:
        return bool(update(queue, on_row))
    except Stop:
        raise
    except (LaneError, OSError):
        return False


def follow_prepare(queue: Queue, row: dict[str, Any], placed: str | None) -> dict[str, Any] | None:
    """`row` queued at the head its train prepare left, its mark dropped, or None when that write failed.

    The train prepares a member it has not claimed, and that prepare moves
    the branch: a catch-up merge, or under a rebase policy a rewrite that
    is force-pushed. A row left at the old head skips `HEAD_MOVED` on its
    next claim. The row moves only while it is pending at the head the
    train read, so a re-enqueue in between wins. A write that fails, or a
    head no read could see, leaves the mark, and the member's own claim
    settles it (`settle_mark`).
    """
    new = prepared_head(pathlib.Path(row["worktree"]), str(row.get("branch") or ""), row["expected_head"], placed)
    if new is None:  # unknown: the mark stays for the member's claim (round 4 of sd:9923)
        if placed:  # and names the head prepare answered, which no tree comparison has to guess (round 5)
            mark_row(queue, row, {TRAIN_PLACED: placed})
        return None
    if not mark_row(queue, row, {"expected_head": new}, drop=(TRAIN_PREPARING, TRAIN_PLACED)):
        return None
    return {**row, "expected_head": new}


def prepared_head(tree: pathlib.Path, branch: str, expected: str, placed: str | None) -> str | None:
    """The published head a member's train prepare left for `expected`, `expected`, or None (round 3 of sd:9923).

    `origin/<branch>` when it is the catch-up merge prepare pushed
    (`catch_up_of`), or when the worktree is at it and it is the head
    `sd-ship prepare` answered ready or prepare's rebase of `expected`
    (`rebase_of`). A rewrite only in the worktree stays out of the shared
    queue: another lane host could not fetch it. None is unknown, never
    "did not move": `origin` did not answer while the worktree is off
    `expected`, or a read of the commits failed (class pass of sd:9923).
    """
    listed = publish_git(tree, "ls-remote", "origin", f"refs/heads/{branch}") if branch else None
    try:
        if listed is None or listed.returncode != 0:
            return expected if read_git(tree, "rev-parse", "HEAD").stdout.strip() == expected else None
        tip = (listed.stdout.split() or [""])[0]
        if not tip or tip == expected:
            return expected
        if catch_up_of(tree, tip, expected):
            return tip
        at_tip = read_git(tree, "rev-parse", "HEAD").stdout.strip() == tip
        return tip if at_tip and (tip == placed or rebase_of(tree, tip, expected)) else expected
    except LaneError:
        return None


def settle_mark(queue: Queue, entry: dict[str, Any], token: str, root: pathlib.Path) -> dict[str, Any]:
    """The claimed `entry` at the head a train's prepare of it pushed, its `TRAIN_PREPARING` mark dropped.

    A train that prepared the member and could not write the head after
    leaves the mark (`follow_prepare`), as does a train fence that could
    not read its lead's (`advance`). `origin/<branch>` is that head when
    it is the head prepare answered (`TRAIN_PLACED`), or the catch-up or
    rebase of the marked head; anything else keeps
    the queued head, and `checkout_for` skips a move as before. A fetch
    with no answer raises `PUBLISH_UNKNOWN`.
    """
    if TRAIN_PREPARING not in entry:
        return entry
    expected, new = entry["expected_head"], entry["expected_head"]
    if entry[TRAIN_PREPARING] == expected:
        main = sd_lib.main_worktree_root(root)
        tip = fetched_tip(main, str(entry.get("branch") or ""))
        if tip and tip != expected and (tip == entry.get(TRAIN_PLACED) or catch_up_of(main, tip, expected)
                                        or rebase_of(main, tip, expected)):
            new = tip

    def drop_mark(entries: list[dict[str, Any]]) -> None:
        row = held(entries, entry, token)
        row["expected_head"] = new
        for key in (TRAIN_PREPARING, TRAIN_PLACED, "head_unknown"):
            row.pop(key, None)
    runner_write(queue, drop_mark)
    return {key: value for key, value in {**entry, "expected_head": new}.items()
            if key not in (TRAIN_PREPARING, TRAIN_PLACED)}


def rebase_of(tree: pathlib.Path, commit: str, expected: str) -> bool:
    """Whether `commit` is `expected` as a rebase policy's prepare rewrites it (sd:6790).

    That prepare makes the branch linear on `origin`'s default branch and
    amends messages, so no parent links the two heads. It is read by what
    it holds: a chain with no merge from a commit on the default branch,
    whose tree is the clean merge of that commit and `expected`. A commit
    that adds or drops a change, a merge in the chain, or a base that never
    landed is no rewrite. Only the train asks, right after its own prepare
    of a member: an amend a builder made is still a move (sd:3413).
    """
    # ponytail: a clean rebase whose tree differs from the three-way merge reads as no rewrite, and the
    # member then skips as moved; compare patch ids per commit if a rebase repository ever meets it.
    found = read_git(tree, "merge-base", commit, origin_default(tree)[1], ok=(0, 1))
    base = found.stdout.strip()
    if found.returncode != 0 or not base or base == commit:
        return False
    if read_git(tree, "rev-list", "--min-parents=2", "--max-count=1", f"{base}..{commit}").stdout.strip():
        return False
    return clean_merge(tree, commit, base, expected)


def sent_train_settled(queue: Queue, entry: dict[str, Any], token: str, root: pathlib.Path) -> dict[str, Any]:
    """The claimed `entry` once the train pull request its `TRAIN_SENT` names can merge no more (review of sd:9923).

    A train merge sent and not read back, or a runner that died at `step:
    train`, leaves that pull request unsettled. Merged: the prepare
    reconciles it. Open: the lane deletes its own train branch, which
    closes it, and reads again. Closed: nothing more can land from it.
    Only then is the mark dropped and a lone merge possible; a read with
    no answer, or a pull request still open, raises `PUBLISH_UNKNOWN`, and
    the entry waits at its place. A merged train leaves `TRAIN_LANDED` in
    the mark's place, so every later claim knows that only a reconcile
    ends the entry (`kept_landed`). A mark of another shape proves
    nothing: it stays, and the entry is put back, then held.
    """
    branch = entry.get(TRAIN_SENT)
    if TRAIN_SENT not in entry:
        return entry
    if not isinstance(branch, str) or not re.fullmatch(TRAIN_BRANCH.format("[0-9a-f]+"), branch):
        raise LaneError(f"sd:{entry['item']}'s train mark names no train branch ({str(branch)[:80]!r}), so nothing "
                        "proves its train did not land; read its pull requests before enqueueing it again")
    main = sd_lib.main_worktree_root(root)
    state = train_state(main, branch)
    if state == "open":
        scratch_git(main, "push", "--quiet", "origin", "--delete", branch)
        state = train_state(main, branch)
    if state == "open":
        raise LaneError(f"train pull request from {branch} is still open; close it, and the next run "
                        "settles the entry", code=PUBLISH_UNKNOWN)

    landed = {TRAIN_LANDED: branch} if state == "merged" else {}

    def drop_sent(entries: list[dict[str, Any]]) -> None:
        row = held(entries, entry, token)
        row.pop(TRAIN_SENT, None)
        row.update(landed)
    runner_write(queue, drop_sent)
    return {**{key: value for key, value in entry.items() if key != TRAIN_SENT}, **landed}


def train_state(root: pathlib.Path, branch: str) -> str:
    """`merged`, `open` or `closed`: the pull requests from `branch`, read from GitHub now.

    Any of them merged is `merged`, else any open is `open`. Only proof
    answers: a read that fails, an element of another shape (it may be
    the open one), or no pull request from `branch` at all, which the
    fence saw opened, raises `PUBLISH_UNKNOWN` (class pass of sd:9923).
    """
    import sd_ship_remote  # noqa: PLC0415 -- the GitHub client loads only for a train
    try:
        api = sd_ship_remote.GitHub(root, sd_ship_remote.slug(lane_git(root, "config", "--get", "remote.origin.url")
                                                              or ""))
        found = api.api(f"{api.prefix}/pulls?head={api.repository.split('/')[0]}:{branch}&state=all")
    except Exception as error:  # noqa: BLE001 -- any failure is no answer
        raise LaneError(f"cannot read the train pull request from {branch}: {error}", code=PUBLISH_UNKNOWN) from None

    def shaped(pull: Any) -> bool:
        return isinstance(pull, dict) and isinstance(pull.get("head"), dict) \
            and isinstance(pull["head"].get("ref"), str) and pull.get("state") in ("open", "closed") \
            and "merged_at" in pull and (pull["merged_at"] is None or
                                         (isinstance(pull["merged_at"], str) and bool(pull["merged_at"])))
    pulls = [pull for pull in found if shaped(pull) and pull["head"]["ref"] == branch] \
        if isinstance(found, list) and all(shaped(pull) for pull in found) else []
    if not pulls:
        raise LaneError(f"the train pull request from {branch} read back absent or in an unknown shape",
                        code=PUBLISH_UNKNOWN)
    if any(pull["merged_at"] for pull in pulls):
        return "merged"
    return "open" if any(pull["state"] == "open" for pull in pulls) else "closed"


def join_member(row: dict[str, Any], tree: pathlib.Path, head: str, onto: str, ship: Ship,
                logs: pathlib.Path) -> tuple[str | None, str]:
    """The member's merge onto `onto` that `sd-ship merge --train-onto` wrote, or None with its refusal."""
    joined = ship(["-C", str(tree), "merge", "--item", str(row["item"]), "--expected-head", head, "--manual",
                   "--train-onto", onto, "--json"], logs.with_name(f"train-join-{row['item']}-{logs.name}.log"))
    commit = joined.get("train_commit")
    if joined.get("ok") and joined.get("phase") == "train_joined" and isinstance(commit, str) and \
            re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        return commit, ""
    return None, str(joined.get("error") or joined.get("code") or joined.get("phase") or "no join")[:REASON_CHARS]


def land_train(root: pathlib.Path, tip: str, base: str, items: list[int],
               ready: Callable[[], str | None] = lambda: None,
               checks: Callable[[], str | None] = lambda: None, *, database: pathlib.Path,
               gated: dict[str, Any] | None = None) -> dict[str, Any]:
    """One train pull request at `tip`: pushed, gated once, merged with a merge commit (sd:9923).

    A direct push of the base is refused under protection; a pull request
    whose head is the train tip merges inside it, and GitHub marks each
    member merged at its own merge. A refused or lost merge answer is read
    back once; any other failure lands nothing. The branch is deleted
    whatever happened, which also closes a train PR left open. After the
    gate, a fresh fetch of the base and the slow `checks` decide again,
    then the pull request opens or is found, only onto `base`, and the
    fast `ready` is the last read before the PUT: a member held, a claim
    lost, or a base that moved during the gate sends no merge, since
    GitHub would land a combination the gate never saw.

    `gated` is a passing gate of `tip` that `bisect_red` already ran and
    posted, so a green prefix is not gated twice (sd:13236). A gate that
    failed answers `red`, which `land_joined` bisects; any other gate
    answer, an error or a timeout, is no proof against a member.
    """
    import sd_ship_hold  # noqa: PLC0415
    import sd_ship_remote  # noqa: PLC0415
    require_sd_db()
    from sd_db import ship as store  # noqa: PLC0415
    branch, names = TRAIN_BRANCH.format(tip[:12]), ", ".join(f"sd:{item}" for item in items)
    if scratch_git(root, "push", "--quiet", "origin", f"{tip}:refs/heads/{branch}") is None:
        return {"status": "failed", "reason": f"the push of {branch} failed"}
    outcome: dict[str, Any] | None = None  # set once the PUT is sent: from there GitHub may have merged
    try:
        api = train_api(root, database)
        gate = gated if gated is not None and gated.get("status") == "success" else train_gate(api, root, tip, base)
        if gate.get("status") != "success":
            return {"status": "failed", "reason": f"the train gate at {tip} did not pass: {gate.get('summary')}"[:600],
                    **({"red": True} if gate_red(gate) else {})}
        why = base_moved(root, tip, base) or checks()
        if why is not None:
            return {"status": "failed", "reason": why[:600]}
        pull = train_pull(api, branch, base, f"chore(lane): land the train of {names}")
        if sd_ship_remote.unchecked(api.gate(base, tip)):  # no protection seen checks the tip, so every check must
            api.every_check(tip)
        message = train_message(root, tip, base, len(items))
        if message is None:
            return {"status": "failed", "pull": pull,
                    "reason": "the members' closing trailers could not be read from git; no merge was sent"}
        why = ready()  # it ends in the lane host's fence
        if why is not None:
            return {"status": "failed", "pull": pull, "reason": why[:600]}
        # As a lone merge does, the PUT goes out under the ship lock, after the hold it serializes with.
        with store.repository_lock(database, api.repository, holder={"command": f"sd lane train {names}",
                                                                     "item": items[0], "review": None}):
            # Again here, as a lone merge reads it right before its PUT; the queue is read again after
            # that fetch, so a cancel or freeze during it stops the merge (review of sd:9923). A second
            # fence writes the same step and lease again.
            why = base_moved(root, tip, base) or ready()
            if why is not None:
                return {"status": "failed", "pull": pull, "reason": why[:600]}
            hold = sd_ship_hold.standing(database, api.repository)
            if hold is not None and set(items) != {hold["item"]}:
                return {"status": "failed", "pull": pull,
                        "reason": f"the merge lane is held for {sd_ship_hold.held_text(hold)}; no merge was sent"}
            outcome = sent_train(api, pull, base, {
                "sha": tip, "merge_method": "merge",
                "commit_title": f"chore(lane): train of {names} (#{pull})", "commit_message": message})
    except Exception as error:  # the lock refuses before it sends; after the PUT its outcome stands
        if outcome is None and not isinstance(error, (sd_ship_remote.Refusal, store.WorkflowError)):
            raise
        outcome = outcome or {"status": "failed", "reason": str(error)[:600]}
    finally:
        scratch_git(root, "push", "--quiet", "origin", "--delete", branch)
    return outcome


def train_api(root: pathlib.Path, database: pathlib.Path) -> Any:
    """The GitHub client a train lands and gates through, its `ci` set as `sd-ship merge` sets it (sd:12267)."""
    import sd_ship_remote  # noqa: PLC0415 -- the GitHub client loads only for a train landing
    api = sd_ship_remote.GitHub(root, sd_ship_remote.slug(lane_git(root, "config", "--get", "remote.origin.url")
                                                          or ""))
    api.ci = train_ci(database, root)  # before `every_check` reads it
    return api


def train_gate(api: Any, root: pathlib.Path, tip: str, base: str) -> dict[str, Any]:
    """The merge gate at `tip`, posted as `sd/local-gate` there: a train's tip, or a prefix's in `bisect_red`."""
    import sd_local_gate  # noqa: PLC0415
    return sd_local_gate.local_gate(api, root, tip, base=base)


def gate_red(result: dict[str, Any]) -> bool:
    """Whether a gate's failure is the tree's own: `sd-check` ran, and what failed exited by itself.

    `check_reading` calls every non-pass `failure`: a timeout (a failed
    check with no exit code), a slot wait that ran out, a configuration
    fault (exit 2), a check a signal ended, a report that did not parse.
    None of those says the tree is red, so none blames a member or starts
    a bisection (review of sd:13236). A precheck that ran and failed is
    the tree's: `sd-check` then fails every planned check unrun, so the
    precheck's own exit decides and those rows are not read (round 4).
    """
    report = result.get("report")
    if not isinstance(report, dict) or result.get("status") != "failure" or result.get("exit_code") != 1 \
            or sd_lib.slot_ran_out(result):
        return False
    checks, precheck = report.get("checks"), report.get("precheck")
    failed = [row for row in checks if isinstance(row, dict) and row.get("status") == "fail"] \
        if isinstance(checks, list) else []
    if isinstance(precheck, dict) and precheck.get("status") == "fail":
        failed = [precheck]
    return bool(failed) and all(type(row.get("exit_code")) is int and row["exit_code"] > 0 for row in failed)


def bisect_red(joined: list[Joined], base: str, database: pathlib.Path,
               deadline: float = math.inf) -> tuple[int, dict[str, Any] | None, str]:
    """How many joined members land green below the first red one, the gate of that prefix, and why not (sd:13236).

    The whole train's tip failed its gate. The claimed entry alone passed
    its own prepare's gate, so a prefix of one is green, and the train of
    all is red: each step gates the middle prefix's landing, so a train of
    N costs about log2 N gates. Each prefix tip is an ancestor of the
    pushed train tip. A gate that neither passes nor fails (an error, a
    timeout, a slot it never got: `gate_red`), or the run's deadline, ends the search
    with why: no member is blamed on a gate that proved nothing. The
    answer is `(green, gated, "")`: `gated` is None when only the claimed
    entry is green.
    """
    green, red, gated = 1, len(joined), None
    api = None
    while red - green > 1:
        if clock() >= deadline:
            return 0, None, OUT_OF_BUDGET
        middle = (green + red) // 2
        root, tip = joined[0][1], joined[middle - 1][4]
        branch = TRAIN_BRANCH.format(tip[:12])  # GitHub takes a status only on a commit it holds
        try:
            if scratch_git(root, "push", "--quiet", "origin", f"{tip}:refs/heads/{branch}") is None:
                return 0, None, f"the push of {branch} failed"
            api = api or train_api(root, database)
            result = train_gate(api, root, tip, base)
        except Stop:
            raise
        except Exception as error:  # noqa: BLE001 -- a gate that cannot run proves nothing
            return 0, None, f"the gate of the train's first {middle} could not run: {type(error).__name__}: {error}"
        finally:
            scratch_git(root, "push", "--quiet", "origin", "--delete", branch)
        if result.get("status") == "success":
            green, gated = middle, {**result, "tip": tip}
        elif gate_red(result):
            red = middle
        else:
            return 0, None, (f"the gate of the train's first {middle} neither passed nor proved it red "
                             f"({result.get('status')}): {result.get('summary')}")
    return green, gated, ""


def train_ci(database: pathlib.Path, root: pathlib.Path) -> str:
    """`repo.ci` for `root` from `database`; a database that will not open answers `github`, fail-closed."""
    sd_lib.import_sd_db()
    from sd_db.database import connect  # noqa: PLC0415

    try:
        connection = connect(database, write=False, check_build=True)
    except Exception:  # noqa: BLE001 -- as `sd_lib.repo_ci`: `github` asks for more checks, never fewer
        return "github"
    try:
        return sd_lib.repo_ci(connection, root)
    finally:
        connection.close()


def sent_train(api: Any, pull: int, base: str, body: dict[str, Any]) -> dict[str, Any]:
    """The train's merge PUT, sent once, and what GitHub answered and showed after it (sd:9923).

    Nothing raises from here: GitHub may have merged, so a failure is an
    answer, never a way to a lone merge. The PUT's own `merged: true` is
    proof of the landing, whatever the read after it does; its 4xx is
    GitHub's word that it merged nothing; a 5xx or no answer is neither.
    """
    put, refused, seen = None, False, None
    with contextlib.suppress(Exception):  # no answer: the read below and `read_back` decide
        status, answer = api.api_status(f"{api.prefix}/pulls/{pull}/merge", method="PUT", body=body)
        put, refused = (put_merge(answer) if 200 <= status < 300 else None), 400 <= status < 500
    with contextlib.suppress(Exception):  # a read that fails is no answer, as one that is unreadable
        seen = api.pull(pull)
    return read_back(seen, pull, base, put, refused)


def put_merge(answer: Any) -> str | None:
    """The merge commit a merge PUT's answer names, or None when it confirms no merge (sd:9923)."""
    commit = answer.get("sha") if isinstance(answer, dict) and answer.get("merged") is True else None
    return commit if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit) else None


def read_back(merged: Any, pull: int, base: str, put: str | None = None, refused: bool = False) -> dict[str, Any]:
    """What a sent train merge left: merged onto `base`, proven not merged, or unknown (sd:9923).

    `merged` is the pull request read after the PUT, `put` the merge the
    PUT's own answer named, `refused` whether GitHub refused the PUT. Only
    proof decides. A read of `merged: true` at a commit, or `put`, is the
    landing; a lagging or failed read does not undo `put`. Only GitHub's
    refusal of the PUT, or a merge onto another base, fails the train. A
    lost PUT answer with any other read is unknown: the read may lag a
    merge, so the claimed entry reconciles on its next prepare and never
    merges alone.
    """
    shaped = isinstance(merged, dict) and isinstance(merged.get("base"), dict)
    commit = merged.get("merge_commit_sha") if shaped and merged.get("merged") is True else None
    if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        ref = merged["base"].get("ref")  # a ref left out of the answer is no other base: the train landed
        if isinstance(ref, str) and ref and ref != base:
            return {"status": "failed", "pull": pull, "reason": f"train pull request #{pull} merged onto "
                                                                f"{ref}, not {base}"}
        return {"status": "merged", "pull": pull, "merge_commit": commit}
    if put is not None:
        return {"status": "merged", "pull": pull, "merge_commit": put}
    if refused:
        return {"status": "failed", "pull": pull, "reason": f"GitHub refused to merge train pull request #{pull}"}
    return {"status": "unknown", "pull": pull,
            "reason": f"train pull request #{pull} was sent to merge and not read back merged"}


def train_message(root: pathlib.Path, tip: str, base: str, members: int) -> str | None:
    """The train merge's message: each member's `Delivers:` and `Closes:`, and the base the train was checked on.

    The delivery ledger reads first parents only, where a member's own merge
    is not; the outer merge repeats its closing trailers. `Reviewed-base:`
    names `origin/<base>` as fetched last, so a merge GitHub lands onto a
    newer base is held, as a lone squash is (sd:9923). None when a read
    fails or finds other than one merge per member: a train whose ledger
    would lose a member's trailers is not sent.
    """
    fetched = lane_git(root, "rev-parse", f"refs/remotes/origin/{base}")
    listed = lane_git(root, "rev-list", "--first-parent", "--merges", f"{fetched}..{tip}") if fetched else None
    commits = (listed or "").split()
    messages = [lane_git(root, "show", "-s", "--format=%B", commit) for commit in commits]
    if len(commits) != members or any(message is None for message in messages):
        return None
    lines: list[str] = []
    for message in messages:
        for line in sd_lib.trailer_block(message or "").splitlines():
            name = line.partition(" ")[0]
            if name in (sd_lib.DELIVERS_TRAILER, sd_lib.CLOSES_TRAILER) and line not in lines:
                lines.append(line)
    trailers = "\n".join([*lines, f"{sd_lib.REVIEWED_BASE_TRAILER} {fetched}"])
    return f"Each member's own merge holds its review.\n\n{trailers}"


def base_moved(root: pathlib.Path, tip: str, base: str) -> str | None:
    """Why `origin/<base>` fetched now is not inside `tip`, or None when the gate saw it."""
    if scratch_git(root, "fetch", "--quiet", "--no-tags", "origin", f"refs/heads/{base}:refs/remotes/origin/{base}") \
            is None:
        return f"origin/{base} could not be fetched after the train gate"
    if scratch_git(root, "merge-base", "--is-ancestor", f"refs/remotes/origin/{base}", tip) is None:
        return f"origin/{base} moved during the train gate; the train lands nothing"
    return None


def train_pull(api: Any, branch: str, base: str, title: str) -> int:
    """The number of the train pull request from `branch` onto `base`, opened now or found from an earlier try.

    One retargeted off `base` is refused: the gate ran against `base` alone (review of sd:9923)."""
    import sd_ship_remote  # noqa: PLC0415
    def side_ref(pull: Any, side: str) -> str | None:  # None for any shape GitHub does not send
        ref = pull[side].get("ref") if isinstance(pull, dict) and isinstance(pull.get(side), dict) else None
        return ref if isinstance(ref, str) else None
    def ours(pull: Any) -> bool:
        return side_ref(pull, "head") == branch and side_ref(pull, "base") == base and isinstance(pull.get("number"), int)
    def open_train_pull() -> dict[str, Any] | None:
        found = api.api(f"{api.prefix}/pulls?head={api.repository.split('/')[0]}:{branch}&state=open")
        maybe = [pull for pull in found if side_ref(pull, "head") in (None, branch)] if isinstance(found, list) else [None]
        return maybe[0] if len(maybe) == 1 and ours(maybe[0]) else {} if maybe else None  # None: proven absent, sent again
    try:
        made = api.api(f"{api.prefix}/pulls", method="POST", landed=open_train_pull, body={
            "title": title, "head": branch, "base": base,
            "body": "The lane lands these members together. Each member's own pull request holds its review."})
    except sd_ship_remote.Refusal:  # one exists, or the answer was lost: read it
        made = None
    pull = made if ours(made) else open_train_pull()
    if not pull:
        raise sd_ship_remote.Refusal(f"no single open train pull request from {branch} onto {base}")
    return pull["number"]


def hub_fault_of(error: BaseException | None) -> BaseException | None:
    """`error`, or the hub fault it wraps (`sd_db.ship.LaneUnknown` keeps it as its cause); None for any other."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        if sd_ship_workflow.is_hub_fault(error):
            return error
        seen.add(id(error))
        error = error.__cause__ or error.__context__
    return None


def held(entries: list[dict[str, Any]], entry: dict[str, Any], token: str) -> dict[str, Any]:
    """The running row `entry` names, while its holder is still `token`; else the claim is lost."""
    for row in entries:
        if row["id"] == entry["id"] and row.get("status") == "running" and (row.get("holder") or {}).get("token") == token:
            return row
    raise Stop(f"sd:{entry['item']}'s claim was reclaimed or released; this runner writes nothing more for it "
               "and stops", code=CLAIM_LOST)


def fetched_tip(main: pathlib.Path, branch: str) -> str:
    """`origin/<branch>`'s tip, fetched into `refs/remotes/origin/<branch>`, or '' when `origin` has no such branch.

    A failed read or fetch raises `PUBLISH_UNKNOWN`: the branch may be there.
    """
    ref = f"refs/heads/{branch}"
    read = publish_git(main, "ls-remote", "origin", ref) if branch else None
    if read is None or read.returncode != 0:
        raise LaneError(f"Cannot read origin/{branch}: git ls-remote failed; the entry is not skipped.",
                        code=PUBLISH_UNKNOWN)
    tip = (read.stdout.split() or [""])[0]
    fetched = publish_git(main, "fetch", "-q", "--no-tags", "origin", f"+{ref}:refs/remotes/origin/{branch}") if tip else None
    if tip and (fetched is None or fetched.returncode != 0):
        raise LaneError(f"Cannot fetch origin/{branch}; the entry is not skipped.", code=PUBLISH_UNKNOWN)
    return tip


def clock() -> float:
    """The run budget's clock; a suite replaces it."""
    return time.monotonic()


def freeze_of(queue: Queue) -> dict[str, Any] | None:
    """The repository's open freeze window, `{"until", "reason", "except"}`, or None (sd:6879, sd:13166)."""
    require_sd_db()
    from sd_db.writes import freeze_window  # noqa: PLC0415
    return on_hub(queue, lambda connection: freeze_window(connection, queue.repository), write=False)


def freeze_said(queue: Queue, window: dict[str, Any]) -> str:
    """The stop a freeze window gives, naming the one item it lets run when it has one."""
    excepted = f" except sd:{window['except']}" if window.get("except") else ""
    return (f"{queue.repository} is frozen until {window['until']}{excepted}: {window['reason']}; "
            "the first run after the window takes the pending entries")


def freeze_stop(queue: Queue, items: Collection[int] = ()) -> str | None:
    """Why the runner may not claim or land `items` inside the repository's freeze window, or None (sd:6879).

    The window is a `freeze` state row, set by `sd db repo freeze`. Every
    entry stays pending, in order, and the first run after the window takes
    them; a hub that does not answer raises, as a claim would. A window that
    excepts one item lets `items` through when that item is all they are
    (sd:13166); with no items named it stops, as before.
    """
    window = freeze_of(queue)
    if window is None or items and window.get("except") is not None and set(items) == {window["except"]}:
        return None
    return freeze_said(queue, window)


def slot_wait_seconds(deadline: float, now: float) -> int:
    """Prepare's `--slot-timeout`: the whole seconds from `now` to the run's `deadline`, 1 to `GATE_SLOT_SECONDS`.

    An entry claimed by `deadline` still has `entry_seconds()` to end before
    the job's TERM (`run_budget_seconds()`), so a slot wait inside the budget
    left keeps it there (pack sd:7412). `sd-check` takes no 0; an unknown or
    spent budget (NaN, past, infinite clock) waits 1 s.
    """
    left = deadline - now
    return int(min(float(sd_lib.GATE_SLOT_SECONDS), left)) if left >= 1 else 1
