"""Lane entry process: the ship child, the merge and prepare steps, the train landing and shots.

Part of `sd_lane`, split by verb (pack sd:11310); it imports lower lane siblings only.
"""

from __future__ import annotations

import json
import math
import os
import pathlib
import re
import subprocess
import sys
import time
from typing import Any, Callable

import sd_lib
import sd_ship_workflow
from sd_lane_base import (
    BIN,
    BUILDS_STOPPED,
    HEAD_MOVED,
    LANE_CHILD,
    LANE_ELSEWHERE,
    MERGE_RETRY_PAUSES,
    MERGE_SECONDS,
    MERGE_WAIT_SECONDS,
    PREPARE_SECONDS,
    REASON_CHARS,
    SHOTS_SECONDS,
    LaneError,
    Queue,
    Ship,
    Stop,
    lane_base,
    lane_git,
    probed_group,
    stop_of,
    stopped_now,
    this_host,
)
from sd_lane_checks import left_stop
from sd_lane_git import at_head
from sd_lane_train import (
    TRAIN_BRANCH,
    TRAIN_PREPARING,
    answered_hub_fault,
    blocker_code,
    clock,
    coded,
    delivery_held,
    land_as_train,
    merge_refusal,
    prepare_step,
    prepare_stop,
)


def build_refused() -> str | None:
    """The hub's refusal of this process's `sd_db` build (`sd_ship_workflow.BUILD_FAULTS`), or None.

    Any other answer, a hub that is down among them, is None: only a build
    fault is one no wait in this process can pass.
    """
    if sd_lib.import_sd_db().module is None:
        return None
    from sd_db.database import connect, default_path  # noqa: PLC0415
    try:
        # A read that asks for the build check: only that one meets the hub's refusal (sd:13608).
        connect(default_path(), write=False, check_build=True).close()
    except Exception as error:  # noqa: BLE001 -- only a build fault stops the child
        if sd_ship_workflow.is_hub_fault(error, sd_ship_workflow.BUILD_FAULTS):
            return f"{type(error).__name__}: {error}"[:400]
    return None


def ship_process(argv: list[str], log: pathlib.Path, timeout: int, *, stoppable: bool = False) -> dict[str, Any]:
    """Run `sd-ship` with `--json`; its whole output goes to `log`, its answer comes back.

    It leads a process group of its own (`sd_lib.run_group`), so the timeout
    ends its review, `sd-check` and test shards too, which held the gate slot
    when only `sd-ship` was killed (sd:3480).

    Every `HUB_PROBE_SECONDS` a thread asks whether the hub still takes this
    build (sd:12064). A hub migrated mid-gate lost a 43 min gate's result at
    its write, twice, while `follow` waited behind the lane. On a refusal the
    group ends at once and the answer is `hub_unavailable`: the entry goes
    back, the run stops, and follow runs. The gate's pass could not stand
    anyway: its receipt binds the pack files follow replaces.

    A `stoppable` child also ends when the operator stops everything now
    (sd:16550), with `BUILDS_STOPPED`; a merge is not, as half a merge is worse.
    """
    log.parent.mkdir(parents=True, exist_ok=True)

    def why_ended() -> tuple[str, str] | None:
        if why := build_refused():
            return sd_ship_workflow.HUB_UNAVAILABLE, f"the hub refuses this build mid-run; sd-ship stopped: {why}"
        why = stopped_now() if stoppable else None
        return (BUILDS_STOPPED, why) if why else None

    with probed_group(why_ended) as (started, stopped):
        try:
            done = sd_lib.run_group([sys.executable, str(BIN / "sd-ship"), *argv], cwd=pathlib.Path("."),
                                    env={**os.environ, LANE_CHILD: "1"}, timeout=timeout, started=started)
            out, err = done.stdout, done.stderr
        except sd_lib.GroupTimeout as error:
            out, err = error.stdout, f"timed out after {timeout} s\n{error.stderr}"
    if stopped:
        code, why = stopped[0]
        log.write_text(f"$ sd-ship {' '.join(argv)}\n{out}\n--- stderr ---\n{err}\n--- stopped ---\n{why}\n",
                       encoding="utf-8")
        return {"ok": False, "error": why, "workflow": sd_ship_workflow.blocked(
            code, "runtime", "Resume on the Queue page, then run the lane again." if code == BUILDS_STOPPED else
            "Run repo-sync follow, then the lane again.", state="retryable_failure")}
    log.write_text(f"$ sd-ship {' '.join(argv)}\n{out}\n--- stderr ---\n{err}", encoding="utf-8")
    try:
        answer = json.loads(out)
    except ValueError:
        return {"ok": False, "error": (err or out)[-1500:]}
    return answer if isinstance(answer, dict) else {"ok": False, "error": out[-1500:]}


def default_ship(argv: list[str], log: pathlib.Path) -> dict[str, Any]:
    return ship_process(argv, log, MERGE_SECONDS if "merge" in argv[2:4] else PREPARE_SECONDS,
                        stoppable="prepare" in argv[2:4])


def reviewers_named(answer: dict[str, Any]) -> dict[str, list[str]]:
    """`{"reviewers": [...]}` when `sd-ship` held a merge for approval: the names it asked, which Queue shows
    (sd:12463); the text entries only, each cut, at most `REVIEWERS_KEPT`. `{}` for any other answer."""
    named = answer.get("reviewers")
    if blocker_code(answer) != "approval_required" or not isinstance(named, list):
        return {}
    return {"reviewers": [" ".join(name.split())[:100] for name in named
                          if isinstance(name, str) and name.strip()][:REVIEWERS_KEPT]}


#: The most reviewer names a held merge's entry keeps (`reviewers_named`).
REVIEWERS_KEPT = 20


def process(entry: dict[str, Any], queue: Queue, ship: Ship, advance: Callable[..., None],
            renewed: Callable[[], None] = lambda: None, deadline: float = math.inf) -> dict[str, Any]:
    """One entry, start to end; the fields to record on it.

    `prepare_step` prepares, its gate's slot wait bounded by the run's
    `deadline` (pack sd:7412), and `prepare_stop` reads its answer.
    `advance` is the before-merge write (`step: merge`); it raises `Stop`
    when the claim is lost or the hub stays down, and no merge starts. A
    train runs at `step: prepare` and writes `step: train` just before its
    merge, so a kill in it puts the entry back for its next prepare, which
    reconciles a landed train (sd:9923); only a lone merge takes `merge`.
    An entry a retry resumes at the merge starts there (`resumed_merge`).
    """
    worktree, item, logs = pathlib.Path(entry["worktree"]), entry["item"], queue.lane / "logs"
    if not at_head(worktree, entry["expected_head"]):
        return {"status": "skipped", "code": HEAD_MOVED, "reason": "the worktree's HEAD moved from the queued head"}
    left = left_stop(entry, queue, "prepare")
    if left is not None:
        return left
    began = time.time()
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(began))
    if entry.get("resume") == "merge":
        resumed = resumed_merge(entry, worktree, ship, advance, logs / f"merge-{item}-{stamp}.log", renewed, deadline)
        if resumed is not None:
            return resumed
        # A later second, or the merge below writes over the refusal's log (sd:15392).
        stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime(max(time.time(), began + 1)))
    shot = draw_shots(worktree, logs / f"shots-{item}-{stamp}")
    if shot.get("shots"):
        entry = {**entry, "body": with_shots(str(entry.get("body") or ""), shot["shots"])}
    prepared, prepare_log = prepare_step(entry, worktree, logs / f"prepare-{item}-{stamp}", ship, renewed, deadline)
    fields: dict[str, Any] = {"prepare_log": str(prepare_log), "log_host": this_host(), "head": prepared.get("head"),
                              **shot}
    stopped = prepare_stop(entry, worktree, prepared)
    if stopped is not None and stopped.get("reconciled"):
        advance()  # the claim still holds, and the lane is still here, before the landing (sd:3482)
    if stopped is not None:
        return {**fields, **stopped}
    left = left_stop(entry, queue, "merge")  # prepare runs for minutes; a cancel may land in them
    if left is not None:
        return {**fields, **left}
    refused = merge_refusal(entry)
    if refused is not None:
        return {**fields, "status": "prepared", **refused}
    landing, refused = train_landing(entry, queue, ship, str(prepared.get("head")), logs / stamp, renewed, deadline,
                                     advance)
    if landing is not None:  # landed, its merge below reconciles; else it merges alone (sd:9923)
        fields["train_landing"] = landing
    if refused is not None:
        return {**fields, **refused}
    return {**fields, **merge_step(entry, worktree, ship, str(prepared.get("head")), landing,
                                   logs / f"merge-{item}-{stamp}.log", renewed, deadline)}


#: The merge refusals that no retry of the same head passes: only a prepare catches it up or reviews it again.
#: `prerequisite_failed` is a refusal with no code of its own, a review receipt that no longer stands among them, so
#: it prepares as every retry did before sd:15119; an approval, a check and a GitHub fault each have a code.
NEEDS_PREPARE = ("base_moved", "merge_conflict", "prepare_required", "gate_not_run", "review_binding_moved",
                 "closing_set_stale", "rebase_tip_stale", "prerequisite_failed")


def resumed_merge(entry: dict[str, Any], worktree: pathlib.Path, ship: Ship, advance: Callable[..., None],
                  merge_log: pathlib.Path, renewed: Callable[[], None], deadline: float) -> dict[str, Any] | None:
    """The merge alone, at the head the pull request holds, for a retry of an entry that stopped there (sd:15119).

    No prepare runs, so no amend or catch-up moves the head an approval is
    for, and no train takes it. None when the merge answers that this head
    cannot land without a prepare (`NEEDS_PREPARE`): the entry goes back to
    `step: prepare`, and the ordinary run follows.
    """
    refused = merge_refusal(entry)
    if refused is not None:
        return {"status": "prepared", "head": entry["expected_head"], **refused}
    advance()
    merged = merge_step(entry, worktree, ship, entry["expected_head"], None, merge_log, renewed, deadline)
    if merged.get("code") in NEEDS_PREPARE:
        advance("prepare")
        renewed()
        return None
    return {"log_host": this_host(), "head": entry["expected_head"], **merged}


#: Whether `sd-ship merge` failed on a GitHub fault a retry in place may pass; `sd-ship` owns the test (sd:12215).
transient_github = sd_ship_workflow.transient_github


def merge_step(entry: dict[str, Any], worktree: pathlib.Path, ship: Ship, head: str,
               landing: dict[str, Any] | None, merge_log: pathlib.Path,
               renewed: Callable[[], None] = lambda: None, deadline: float = math.inf) -> dict[str, Any]:
    """The entry's merge fields: a landed train only reconciles, else it merges alone (sd:9923).

    A merge GitHub failed transiently runs again in place after each of
    `MERGE_RETRY_PAUSES`, keeping the entry's slot (sd:12215). A rerun at the
    same `--expected-head` adopts a pull request the failed try landed, and
    refuses as before when main moved. A pause that would end past `deadline` is not taken.
    """
    if (landing or {}).get("status") == "merged":
        return reconciled_train(entry, worktree, ship, merge_log)
    argv = ["-C", str(worktree), "merge", "--item", str(entry["item"]), "--expected-head", head,
            "--manual", "--watch", "--wait-seconds", str(MERGE_WAIT_SECONDS), "--json"]
    merged, first = ship(argv, merge_log), merge_log
    for number, pause in enumerate(MERGE_RETRY_PAUSES, start=1):
        if not transient_github(merged) or clock() + pause >= deadline:
            break
        time.sleep(pause)
        renewed()
        merge_log = first.with_name(f"{first.stem}-retry{number}{first.suffix}")
        merged = ship(argv, merge_log)
    fields: dict[str, Any] = {"merge_log": str(merge_log)}
    if blocker_code(merged) == LANE_ELSEWHERE:
        return {**fields, "moved": str(merged.get("error") or "the lane moved")[:600]}  # a move, not a failure
    if not (merged.get("ok") and merged.get("phase") == "merged"):
        # The blocker code stays, as `left_stop`'s does: Queue and Metrics read it (pack sd:9303).
        return {**fields, "status": "failed", "step": "merge", "phase": merged.get("phase"),
                "reason": str(merged.get("error") or merged.get("code") or "merge did not confirm")[:REASON_CHARS],
                **({"hub_fault": True} if answered_hub_fault(merged) else {}), **coded(merged),
                **reviewers_named(merged)}
    return {**fields, "status": "merged", "merge_commit": merged.get("merge_commit"), **delivery_held(merged)}


def reconciled_train(entry: dict[str, Any], worktree: pathlib.Path, ship: Ship,
                     log: pathlib.Path) -> dict[str, Any]:
    """The claimed entry's fields after its train landed: `sd-ship reconcile`, which sends no merge (sd:9923).

    GitHub may still read the pull request open; a refused reconcile, or
    one that raised (a log it could not write), puts the entry back for its
    next prepare, which reconciles, never merges alone.
    """
    try:
        merged = ship(["-C", str(worktree), "reconcile", "--item", str(entry["item"]), "--json"], log)
    except Stop:
        raise
    except Exception as error:  # noqa: BLE001 -- the train landed; nothing here may fail the entry
        merged = {"error": f"{type(error).__name__}: {error}"}
    if merged.get("ok") and merged.get("phase") == "merged":
        return {"merge_log": str(log), "status": "merged", "merge_commit": merged.get("merge_commit"),
                **delivery_held(merged)}
    why = f"the train landed; reconcile: {merged.get('error') or merged.get('code') or merged.get('phase')}"
    return {"merge_log": str(log), "status": "failed", "step": "train", "retryable": True,
            "reason": f"{why}; the next prepare reconciles it"[:REASON_CHARS], **coded(merged)}


def train_landing(entry: dict[str, Any], queue: Queue, ship: Ship, head: str, logs: pathlib.Path,
                  renewed: Callable[[], None], deadline: float,
                  advance: Callable[..., None]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """`land_as_train`'s answer, then `step: merge` unless the train landed and the merge after it only reconciles.

    A train takes minutes, so the entry's merge authority is read again
    before it merges alone. A train merge sent and not read back may have
    landed: the entry stays at `step: train` and goes back to pending, and
    its next prepare reconciles what landed. The second value is the
    fields that end the entry here, or None (sd:9923).
    """
    try:
        landing = land_as_train(entry, queue, ship, head, logs, renewed, deadline,
                                lambda members, tip: advance("train", members,
                                                             {"head": head, "branch": TRAIN_BRANCH.format(tip[:12])}))
    except Stop:
        raise
    except Exception as error:  # a train that breaks lands nothing it did not record; the merge after decides
        landing = {"status": "error", "reason": f"{type(error).__name__}: {error}"[:REASON_CHARS]}
    status = (landing or {}).get("status")
    if status == "unknown":
        why = f"the train merge may have landed: {(landing or {}).get('reason')}; the next prepare reconciles it"
        return landing, {"status": "failed", "step": "train", "retryable": True, "reason": why[:REASON_CHARS]}
    if status != "merged":
        refused = merge_refusal(entry)
        if refused is not None:
            return landing, {"status": "prepared", **refused}
        try:
            stop = stop_of(queue, now=True)
        except LaneError as error:
            if error.code != sd_ship_workflow.HUB_UNAVAILABLE:
                raise
            return landing, {"status": "failed", "step": "prepare", "hub_fault": True, "code": error.code,
                             "reason": f"whether every build is stopped cannot be read: {error}"[:REASON_CHARS]}
        if stop:  # no merge has begun, so none begins (sd:16550)
            return landing, {"status": "failed", "step": "prepare", "code": BUILDS_STOPPED, "reason": stop}
        advance()
    return landing, None


def draw_shots(worktree: pathlib.Path, out: pathlib.Path) -> dict[str, Any]:
    """`dashboard.sh shots` of each dashboard page the branch changed, as a warning, never a stop (sd:6728).

    `{}` in a repository without `dashboard/dashboard.sh` or when no page
    changed; `shots` names the PNGs, for the body and the Queue row; and
    `shots_warning` says why none were drawn.
    """
    script = worktree / "dashboard" / "dashboard.sh"
    if not script.is_file():
        return {}
    base = origin_tip(worktree)
    if base is None:
        return {"shots_warning": "no origin/HEAD, origin/main or origin/master to diff against"}
    try:
        child = subprocess.Popen([str(script), "shots", "--out", str(out), "--changed", base], cwd=worktree,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 start_new_session=True)
    except OSError as error:
        return {"shots_warning": f"dashboard.sh shots did not start: {error}"}
    try:
        stdout, stderr = child.communicate(timeout=SHOTS_SECONDS)
    except subprocess.TimeoutExpired:
        sd_lib.end_group(child)  # its Chrome too: the session it leads; bounded, whatever holds a pipe (sd:8820)
        return {"shots_warning": f"dashboard.sh shots took over {SHOTS_SECONDS} s"}
    if child.returncode:
        said = stderr.strip().splitlines() or [f"exit {child.returncode}"]
        return {"shots_warning": said[-1][:REASON_CHARS]}
    files = [line for line in stdout.splitlines() if line.endswith(".png")]
    return {"shots": files} if files else {}


#: The head of the Screenshots section `with_shots` writes and `only_shots` reads.
SHOTS_HEAD = "## Screenshots\n\nThe lane drew each changed dashboard page.\nThe Queue row links the PNGs.\n\n"


def with_shots(body: str, files: list[str]) -> str:
    """`body` and a Screenshots section naming each page and its variants; the PNGs stay local (sd:6728)."""
    pages: dict[str, list[str]] = {}
    for file in files:
        page, theme, width = pathlib.Path(file).stem.rsplit("-", 2)
        pages.setdefault(page, []).append(f"{theme} {width}")
    lines = [f"- {page}: {', '.join(variants)}" for page, variants in pages.items()]
    return f"{body.rstrip()}\n\n{SHOTS_HEAD}" + "\n".join(lines) + "\n"


def only_shots(text: str) -> bool:
    """Whether `text` is nothing, or the one Screenshots section `with_shots` adds and nothing else.

    `sd-ship` asks it of what follows an entry's own body in the body the
    entry's runner gave it, never of a body whose author is unknown: text
    alone cannot tell the lane's section from an entry's copy of one, or
    from one edited since (sd:9335).
    """
    return not text or re.fullmatch(r"\s*" + re.escape(SHOTS_HEAD) + r"(?:- [^\n]*\n)*- [^\n]*\n?", text) is not None


def origin_tip(tree: pathlib.Path) -> str | None:
    """The commit of origin's default branch as `tree` last fetched it: origin/HEAD, main or master; None if none."""
    try:
        names = [lane_base(tree), "main", "master"]
    except LaneError:
        return None
    return next((ref for ref in (lane_git(tree, "rev-parse", "--verify", "-q", f"refs/remotes/origin/{name}")
                                 for name in names if name) if ref), None)


def prepared_by(rows: list[dict[str, Any]], host: str, pid: int, item: int) -> list[dict[str, Any]]:
    """`item`'s entries among the queue's `rows` that the runner `pid` on `host` prepares now (sd:15334).

    The entry it holds, or a pending train member it marked: no claim holds
    a member (`prepared_member`), so the runner's own lead stands for one.
    """
    leads = [row for row in rows if row.get("status") == "running"
             and ((row.get("holder") or {}).get("host"), (row.get("holder") or {}).get("pid")) == (host, pid)]
    members = [row for row in rows if leads and row.get("status") == "pending" and TRAIN_PREPARING in row]
    return [row for row in (*leads, *members) if row.get("item") == item]
