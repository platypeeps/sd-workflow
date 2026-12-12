"""The dispatcher's tick and the supervisor of one headless builder run (pack sd:6094).

Design: system `docs/work/2026-10-24-build-dispatcher/design.md`, step 2.

`dispatch` is one tick of the `build-dispatch` job: it writes the job's
heartbeat, reaps lost runs (`build.reap`), moves each `enqueued` run whose
lane entry merged to `cleaning` or ends it `lane_failed`, claims bundles
under the caps (`build.claim`), and spawns one supervisor for each open run
that has none. A spawn leaves the job's process group (`start_new_session`),
so neither the job's timeout nor launchd's exit cleanup reaches it.

`Supervisor` walks one run's steps from its `step` column, each written
before it starts: `worktree`, `building`, `reviewing` and `fixing`,
`enqueuing`, then `enqueued`, where it exits and the lane holds the run; a
fresh supervisor does `cleaning` after the merge. A hub fault (`HUB_FAULTS`)
is no loss: the child keeps running, the beat tries again, and a build the
hub refuses for life is replaced in place by the pack on disk, the pid and
the child kept (pack sd:8182). Every child runs in its own
process group, recorded in `builder_pgid` and `builder_start` before the
child runs: the child waits on a pipe and execs only once that write landed,
so a supervisor lost between the spawn and the write leaves nothing running.
A write that changes no row stops the supervisor before its next child.

The builder is judged by its last stream line, never its exit code (probe
#28947). Nothing before `enqueuing` pushes: `sd-ship lane enqueue` publishes
the head, behind the enqueuing compare-and-set that a requested cancel fails.
An unmanaged repository's run (pack sd:7868) runs the repository's own checks
after its review, then pushes and opens a draft pull request at that step
instead; the tick's watch reads that pull request's observed state, not the lane.

The same tick reaps and claims draft runs (`sd_db.draft`, pack sd:6361), one
at a time, and `DraftSupervisor` walks one: a read-only `claude -p` in the
repository's checkout, its reply parsed and written by `draft.write`.

The hub's tick and each satellite's act only on their own lanes' runs
(`build.lane_hosts`, pack sd:7933): design
`docs/work/archive/2026-11/2026-11-06-build-per-host/design.md`.

Split by verb into sibling `build_run_*` modules (pack sd:11310): `build_run_base` holds the
constants, prompts and helpers, `build_run_judge` the judging, `build_run_dispatch` the tick.
This module keeps the supervisors and imports, by name, only what they and callers outside
the family read; a sibling never imports it.
"""

from __future__ import annotations

import json
import os
import re
import shutil as shutil
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any, Callable

from . import build, contributions, draft, paths, remote, repos, workflow
from .build import Probe
from .build_run_base import (
    ALLOWED,
    BEAT_SECONDS,
    CHILD_MARKS,
    CLASS_PASS,
    CONFLICT_FIX,
    DESIGN,
    DRAFT,
    ENQUEUE_TRIES,
    ESCALATE_AFTER,
    ESCALATED,
    ESCALATED_EFFORT,
    FAILURE_TABLE_RULE,
    FIX,
    GATE,
    GRACE_SECONDS,
    HUB_FAULTS,
    HUB_UNAVAILABLE,
    MAX_TURNS,
    MERGE_CONFLICT,
    PRECEDES,
    PRECHECK_FIX,
    PROVIDER,
    REVIEW_ROUNDS,
    ROUND_HEAD,
    RULING,
    STRONGEST,
    TIMEOUT_SECONDS,
    TITLE_MAX,
    UNTABLED,
    Adopted,
    Cancelled,
    Lost,
    Survivor,
    TimedOut,
    Tools,
    _busy_refusal,
    exec_in_place,
    failure_table,
)
from .build_run_base import BRIEF as BRIEF
from .build_run_base import EVIDENCE_MAX as EVIDENCE_MAX
from .build_run_base import GATE_NOT_STARTED as GATE_NOT_STARTED
from .build_run_base import HELD_NOTES as HELD_NOTES
from .build_run_base import RATE_LIMIT_WAITS as RATE_LIMIT_WAITS
from .build_run_base import REASON_MAX as REASON_MAX
from .build_run_base import RULED as RULED
from .build_run_base import TABLE_ROUNDS as TABLE_ROUNDS
from .build_run_base import start_again as start_again
from .build_run_base import untabled_rounds as untabled_rounds
from .build_run_build import BuildSteps
from .build_run_dispatch import HEARTBEAT as HEARTBEAT
from .build_run_dispatch import (
    RESUME_ENV,
    _environ,
    _lead_item,
    _ship_body,
    lane_entry,
    log_dir,
    resume_state,
    target_kib,
    with_refs,
)
from .build_run_dispatch import THREAD_VARIABLES as THREAD_VARIABLES
from .build_run_dispatch import _checks_environ as _checks_environ
from .build_run_dispatch import _gate_slots as _gate_slots
from .build_run_dispatch import _released as _released
from .build_run_dispatch import archive as archive
from .build_run_dispatch import archive_wait as archive_wait
from .build_run_dispatch import dispatch as dispatch
from .build_run_dispatch import local_root as local_root
from .build_run_dispatch import pull_state as pull_state
from .build_run_dispatch import resume_root as resume_root
from .build_run_dispatch import spawn as spawn
from .build_run_dispatch import sweep as sweep
from .build_run_dispatch import thread_cap as thread_cap
from .build_run_dispatch import watch as watch
from .build_run_judge import ASIDE as ASIDE
from .build_run_judge import RATE_LIMIT_MARKERS as RATE_LIMIT_MARKERS
from .build_run_judge import (
    READ_SECONDS,
    Unread,
    _read,
    _read_bytes,
    holds_on,
    judge,
    kept_files,
    put_back,
    remove_unheld,
)
from .build_run_judge import changed_lines as changed_lines
from .build_run_judge import defined_names as defined_names
from .build_run_judge import function_words as function_words
from .build_run_judge import round_words as round_words
from .build_run_judge import standing_rulings as standing_rulings
from .build_run_judge import unwalked as unwalked
from .build_run_review import ReviewSteps
from .database import Patient
from .database import transaction as transaction
from .errors import SchemaTooNew as SchemaTooNew
from .registry import read as read_registry
from .workflow import WorkflowError
from .writes import add_note, now, policy_base, record_cost, record_state


class Supervisor(BuildSteps, ReviewSteps):
    """One run's supervisor: `run()` walks its steps and returns how it ended."""

    #: While a child that asked for it runs, the groups its descendants started, apart from its own (`sd gate
    #: run` starts its command in a new group), each with its leader's start: `end_group` ends one that
    #: outlived its parent only while it is still that group. None for every other child.
    groups: dict[int, str] | None = None

    def __init__(self, connection, ident: str, *, tools: Tools, log_root: Path,
                 cited: Callable[[Path, str, str, str], Collection[int] | None], environ: dict | None = None,
                 beat_seconds: float = BEAT_SECONDS, timeout: float | None = None, grace: float = GRACE_SECONDS,
                 probe=Probe, checked: Callable[[Path, str, str, str, str], list[str]] | None = None,
                 checks: Callable[[Path], list[list[str]]] | None = None,
                 settle_seconds: float = build.STALE_SECONDS):
        """`cited(worktree, base, head, body)` is the items the lane reads the branch as delivering, None when unread:
        the lane's own reader, which lives beside it in `bin/`. `checked(worktree, base, head, title, body)` is
        what enqueue and its push would refuse, the line check and the leak guard (pack sd:6926); None checks
        nothing. `checks(worktree)` is the argv of each check an unmanaged repository's run runs after a clean
        review, as `sd-check` detects them, or ValueError when they do not read (pack sd:7868); None runs none."""
        self.db: Any = Patient(connection)  # duck-types the connection the writes are annotated with
        self.ident, self.tools, self.probe, self.cited, self.checked = ident, tools, probe, cited, checked
        self.checks = checks
        self.beat_seconds, self.grace = beat_seconds, grace
        self.row = build.run(self.db, ident)
        claimed = self.row.get("budget_minutes") or build.BUDGET_MINUTES
        self.timeout = max(claimed * 60, TIMEOUT_SECONDS) if timeout is None else timeout
        self.log_root, self.logs = log_root, log_dir(log_root, self.row["repo"])
        self.work = Path(self.row["work_path"])
        self.repo = paths.expand(self.row["repo"])
        self.lead, self.others = _lead_item(self.db, ident)
        lead_id = self.row["build"]
        self.title = self.logs / f"sd-{lead_id}.title"
        self.body = self.logs / f"sd-{lead_id}.body.md"
        # The last blocking round's findings whole, for a fix a usage limit interrupted (`walk`).
        self.round_file = self.logs / f"sd-{lead_id}.blockers.json"
        # The enqueue conflict a fix is working on, kept apart from `round_file` (sd:12837): a fix a usage limit
        # interrupted resumes on it, and the ruling round's record stays as it was.
        self.conflict_file = self.logs / f"sd-{lead_id}.conflict.json"
        # The ruling round's rulings, one per blocker of `round_file` (sd:10286).
        self.rulings = self.logs / f"sd-{lead_id}.rulings.json"
        self.log = self.logs / f"{ident}.jsonl"
        self.reviewed: str | None = None
        self.blockers: list[dict] = []
        self.last_beat = 0.0
        self.env = _environ(environ, ident)
        self.own_env = dict(self.env)  # what each spawn's `threads` caps from
        # Claude Code's own OTel, where the machine turns it on, names the run
        # by these (pack sd:6943); the switch and endpoint are system sd:6944's.
        self.env["OTEL_RESOURCE_ATTRIBUTES"] = ",".join(filter(None, (
            self.env.get("OTEL_RESOURCE_ATTRIBUTES"), f"sd.build_run={ident}",
            "sd.items=" + ";".join(str(item) for item in (self.lead, *self.others)))))
        self.take_resume(settle_seconds)

    # ----------------------------------------------------------- recovery (pack sd:8182)

    def take_resume(self, settle_seconds: float) -> None:
        """What an earlier image of this process handed over, off the environment so no child inherits it.

        Only this run's state, in this process, counts: anything else is ignored, so the run registers as it
        would. `last` is the last child and what it left; `held` is that record while a replay reaches it;
        `ending` is an end not yet written; `marks` are the once-only writes done since `last` started.
        """
        self.settle_seconds = settle_seconds
        self.last: dict | None = None
        self.held: dict | None = None
        self.ending: tuple | None = None
        self.marks: set[str] = set()
        self.unknown: dict[str, str] = {}
        self.hub_down = False
        self.down_since: float | None = None
        self.deadline = 0.0
        self.resumed = False
        state = resume_state(self.ident)
        os.environ.pop(RESUME_ENV, None)
        self.env.pop(RESUME_ENV, None)
        if state is None:
            return
        self.resumed = True
        self.last = self.held = state.get("child")
        self.reviewed = state.get("reviewed")
        self.ending = tuple(state["ending"]) if state.get("ending") else None
        self.marks = set(state.get("marks") or ())
        self.unknown = dict(state.get("unknown") or {})
        groups = state.get("groups")
        self.groups = None if groups is None else {int(group): start for group, start in groups.items()}

    def state(self) -> dict:
        """What the next image needs, in JSON: the child kept, and what this image holds only in memory."""
        last = self.last
        if last is not None and last["exit"] is None:
            last["left"] = max(self.deadline - time.monotonic(), 0.0)
        return {"run": self.ident, "pid": os.getpid(), "child": last, "groups": self.groups, "reviewed": self.reviewed,
                "ending": self.ending, "marks": sorted(self.marks), "unknown": self.unknown, "root": str(self.log_root)}

    def fault_seen(self, fault: Exception) -> None:
        if not self.hub_down:
            self.hub_down = True
            print(f"sd: build run {self.ident}: {fault}; keeping its child and asking again", file=sys.stderr, flush=True)

    def follow_build(self, fault: Exception) -> None:
        """Exec in place once the disk holds the build the hub refused this process for; else ask again later."""
        if isinstance(fault, remote.BuildMismatch) and remote.disk_holds(fault):
            exec_in_place(self.state())

    def outage(self, fault: Exception) -> dict | None:
        """A hub fault with no child left to keep: wait for the hub, then walk again; the run's end when it stays gone.

        The walk restarts from the step on the row, each child that already ran answering from its record, so a
        result in the window is judged once. `settle_seconds` counts from the first fault since the walk last got
        anywhere (a child started, a beat landed), so a statement that fails every time still ends: the
        supervisor exits, the row stays open for the reap, and no process waits on a hub that never comes back.
        """
        self.fault_seen(fault)
        last = self.last
        self.held = last if last is not None and last["exit"] is not None else None
        if self.down_since is None:
            self.down_since = time.monotonic()
        stop = self.down_since + self.settle_seconds
        while True:
            self.follow_build(fault)
            if time.monotonic() >= stop:
                return {"run": self.ident, "outcome": None,
                        "why": f"no answer from the hub for {self.settle_seconds:g} s: {fault}"}
            time.sleep(min(self.beat_seconds, 5.0))
            try:
                self.db.execute("SELECT 1").fetchone()
            except HUB_FAULTS as again:
                fault = again
            else:
                self.hub_down = False
                return None

    def adopt(self) -> None:
        """Wait out the child an earlier image kept; it still runs as this process's child."""
        held = self.held
        if held is None or held["exit"] is not None:
            return
        self.last = held
        held["exit"] = self.waited(Adopted(held["pid"]), held["name"], session=held["session"],
                                   deadline=time.monotonic() + held["left"])

    def replayed(self, argv: list[str], name: str, role: str | None) -> int | None:
        """A held child's exit code when the walk reaches it, 0 for one before it; None to start the child.

        The walk re-runs each step from its top, so a child that already ran must not run again. A claude child
        matches by the `role` it started as, not its prompt, which reads the session the first image wrote: a
        fault starting a fix leaves the builder held, and it must not answer for the fix. A child outside the
        held one's path means the walk took another way, so nothing is skipped from there on.
        """
        held = self.held
        if held is None:
            return None
        if held["name"] == name and (held.get("as") == role if name == "claude" else held["argv"] == argv):
            self.held, self.last = None, held
            return held["exit"]
        if name in PRECEDES.get(held["name"], ()):
            return 0
        self.held = None
        return None

    def will_replay(self, name: str, role: str | None = None) -> bool:
        """Whether the walk's next `name` child answers from the held record (`replayed`), not by running.

        Asked before a child's output is emptied or its offset taken (pack sd:8194): a held child of another name
        or role is not the one starting, so its output and lines are not this child's.
        """
        held = self.held
        if held is None:
            return False
        if held["name"] == name:
            return name != "claude" or held.get("as") == role
        return name in PRECEDES.get(held["name"], ())

    def empty(self, path: Path, name: str) -> None:
        """Empty a `name` child's output before it runs; a replay keeps what the child it replays already wrote."""
        if not self.will_replay(name):
            path.write_bytes(b"")

    def start_offset(self, role: str | None) -> int:
        """Where this claude child's stream lines start: a replayed child's own offset, else the log's end now."""
        held = self.held
        if self.will_replay("claude", role) and held is not None and held.get("offset") is not None:
            return held["offset"]
        return self.log.stat().st_size if self.log.exists() else 0

    def once(self, mark: str, write: Callable[[], Any]) -> None:
        """Run `write` unless a replay already did: a cost, a note and a round's count are not idempotent.

        A write whose answer was lost (`UnknownOutcome`) may have committed, so its request id waits here: the
        hub's answer decides on the replay. A hub that cannot say yet is one more fault, under `outage`'s bound.
        """
        if mark in self.marks:
            return
        rid = self.unknown.get(mark)
        if rid is not None:
            answer = self.db.outcome(rid)
            if answer == remote.RECORDED:
                self.marks.add(mark)
                del self.unknown[mark]
                return
            if answer != remote.ABSENT:
                raise remote.UnknownOutcome(rid, f"the hub answers {answer} for it")
            del self.unknown[mark]
        try:
            write()
        except remote.UnknownOutcome as fault:
            self.unknown[mark] = fault.rid
            raise
        self.marks.add(mark)

    def note(self, item: int, body: str) -> None:
        """A comment the walk can reach again on a replay; a comment after the walk's last step needs no guard."""
        self.once(f"note:{body}", lambda: add_note(self.db, item, "comment", body))

    # ----------------------------------------------------------- the walk

    def run(self) -> dict:
        pid = os.getpid()
        if not self.resumed:
            if not build.register(self.db, self.ident, pid=pid, pgid=os.getpgrp(), start=self.probe.started(pid)):
                return {"run": self.ident, "outcome": None, "why": "another supervisor holds the run, or it ended"}
            self.last_beat = time.monotonic()
        self.logs.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                return self.ended()
            except HUB_FAULTS as fault:
                gone = self.outage(fault)
                if gone is not None:
                    return gone

    def ended(self) -> dict:
        try:
            return self.walked()
        except Lost:
            return {"run": self.ident, "outcome": None, "why": "the run ended or moved under this supervisor"}
        except Cancelled:
            return self.finish("cancelled", self.fresh()["cancel_requested"] or "cancelled")
        except TimedOut:
            return self.finish("timed_out", f"a child ran past {self.timeout:g} s; its group was ended")
        except Survivor as survivor:
            return self.finish("blocked", str(survivor))
        except Unread as unread:
            # An unknown result: no write, so the reap finds the run lost and retries it once.
            return {"run": self.ident, "outcome": None, "why": str(unread)}

    def walked(self) -> dict:
        """The child an earlier image kept, an end waiting to be written, then the walk."""
        self.adopt()
        if self.ending is not None:
            outcome, detail, question = self.ending
            return self.finish(outcome, detail, question=question)
        return self.walk()

    def walk(self) -> dict:
        step = self.fresh()["step"]  # read now: a walk after a hub fault starts where the row is
        steps = {"claimed": self.worktree, "worktree": self.worktree, "building": self.building,
                 "reviewing": self.reviewing, "fixing": self.reviewing, "enqueuing": self.enqueuing,
                 "checking": self.checking, "cleaning": self.cleaning}
        conflict = self.conflict_blockers() if step == "fixing" else []
        if self.held is not None and self.held["name"] == "claude" and self.held.get("as") == self.fix_role():
            self.blockers = self.blockers or conflict
            steps["fixing"] = self.fix  # a kept builder is the fix itself, not the review after it
        elif step == "fixing" and self.fresh()["start_step"] == "fixing" and conflict:
            # A claim after a usage limit in a conflict fix: the conflict again, with the plain fix brief,
            # its conflict round already counted (sd:12837).
            self.blockers = self.blockers or conflict
            steps["fixing"] = self.fix
        elif step == "fixing" and self.fresh()["start_step"] == "fixing":
            # A claim after a usage limit in a fix (`build.claim`): the fix runs again on the round's blockers,
            # its round already counted (review of build/sd-1557). A walk again after a hub fault keeps the ones
            # it read: blockers already held are no sign the fix ran (review of build/sd-1557).
            self.blockers = self.blockers or self.round_blockers()
            if self.blockers:
                steps["fixing"] = self.resume_fix
        # A run that starts past the worktree step (a usage-limit reclaim, a loss retry) is guarded as that step
        # guards a kept worktree first: the checkout may have moved while no run held it (review of build/sd-1557).
        if step in ("building", "fixing", "reviewing") and self.fresh()["start_step"] == step:
            refused = self.guarded()
            if refused is not None:
                return refused
        while step in steps:
            ended = steps[step]()
            if isinstance(ended, dict):
                return ended
            step = ended
        if step == "enqueued":
            return {"run": self.ident, "outcome": None, "step": "enqueued"}
        return self.finish("blocked", f"no supervisor step for {step}")

    def finish(self, outcome: str, detail: str, *, question: str | None = None) -> dict:
        self.ending = (outcome, detail, question)  # kept: a hub fault here must not lose how the run ended
        if outcome in ("blocked", "done"):
            self.note_target()
        skipped = self.skipped() if outcome == "blocked" else []
        ended = build.end(self.db, self.ident, outcome, detail, question=question, skipped=skipped)
        return ended or {"run": self.ident, "outcome": None, "why": "the run ended or moved before its last write"}

    def skipped(self) -> list[int]:
        """The members no citation enqueue reads names (a commit's `Closes:` trailer, a `Lane review fix` line in
        a commit or the body) while another member is cited (sd:11248): a block leaves them out. None when the branch does not read, when it delivers no member at all, or when
        the bundle carries a design: a design and its code ship together or wait together (class pass of sd:10096).
        None too when the worktree holds uncommitted changes, or its status does not read: they may be a member's
        unfinished edits, and a member back at ready leaves Retry and strands them there (lead review of sd:11248)."""
        members = [self.lead, *self.others]
        head = self.read_head()
        if head is None or build.aboard(self.db, members):
            return []
        try:
            # A worktree on another branch is not the run's checkout: its commits say nothing of the build branch
            # (lead review of sd:11244).
            current = _read([*self.tools.git, "-C", str(self.work), "branch", "--show-current"], env=self.env)
            if current.strip() != self.row["branch"]:
                return []
            if _read([*self.tools.git, "-C", str(self.work), "status", "--porcelain"], env=self.env).strip():
                return []
            # The citations enqueue reads, the body's `Lane review fix` lines too (lead review round 2 of sd:11248).
            cited = self.cited(self.work, self.base(), head, self.body.read_text(encoding="utf-8")
                               if self.body.is_file() else "")
        except (Unread, OSError, ValueError):  # an unread body is unknown, not empty
            return []
        if not cited or not any(item in cited for item in members) or self.uncited(head, members):
            return []
        return [item for item in members if item not in cited]

    def uncited(self, head: str, members: list[int]) -> bool:
        """Whether a commit `head` adds, merges aside, cites no member: it may hold a skipped member's unfinished
        work, and Retry rebuilds only the members still blocked, so none is skipped (review of sd:11248). True
        when the commits do not read: the block then holds every member."""
        try:
            raw = _read([*self.tools.git, "-C", str(self.work), "log", "--no-merges", "--format=%H%x1f%B%x1e",
                         f"{self.base()}..{head}"], env=self.env)
        except Unread:
            return True
        ship = _ship_body()
        commits = [tuple(entry.strip("\n").split("\x1f", 1)) for entry in raw.split("\x1e") if "\x1f" in entry]
        return any(not set(ship.cited_ids("", [commit])) & set(members) for commit in commits)

    def fresh(self) -> dict:
        return build.run(self.db, self.ident)

    def note_target(self) -> None:
        """A note on the lead naming the size of the kept worktree's Rust `target/` (sd:10384: one held 106 GiB).

        It deletes nothing (ruling #91707 on #89515): no file test tells a capture under `target/debug/` from
        cargo's output, and the lane may still hold the worktree. One note per run: a replayed end adds none.
        """
        manifest, target = self.work / "Cargo.toml", self.work / "target"
        if not manifest.is_file() or target.is_symlink() or not target.is_dir():
            return
        try:
            size = f"{target_kib(target) / 2**20:.1f} GiB"
        except (OSError, ValueError, IndexError, subprocess.SubprocessError) as fault:
            size = f"size unread ({type(fault).__name__})"
        body = (f"Build run {self.ident}: its kept worktree {self.work} holds a Rust target/ of {size}, "
                f"not cleaned: cargo clean deletes every file in it, a capture saved there too, "
                f"so move out any file you keep first")
        self.once("target-size", lambda: add_note(self.db, self.lead, "comment", body))

    def delivering(self, head: str, body: str) -> list[int]:
        """The items the lane's failure-table rule will read at enqueue (class pass of sd:12832): the members
        the run delivers (`build.delivery_hold`), so not one the builder skipped or asked about, and each open
        item outside the bundle a trailer cites, which the lane's merge closes, less those a `Refs:` line will
        keep open (`outside`). Unread citations read as every member; `enqueuing` refuses those itself. A
        citation only the lane reads (a review-fix line) comes back from its refusal (`enqueuing`)."""
        members = [self.lead, *self.others]
        cited = self.cited(self.work, self.base(), head, body)
        if cited is None:
            return members
        delivered, asked, outside, _ = build.delivery_hold(self.db, self.row["build"], members, cited,
                                                           self.row["asked_since"])
        kept = {*members, *asked, *outside}
        # The lane's own reader of what the merge closes (`sd_lane.cited_closes`): this repository's open,
        # closable items, less a `Refs:` line's and a member left out on its own (sd:12987).
        first = delivered[0] if delivered else self.lead
        row = self.db.execute("SELECT repo FROM item WHERE id = ?", (first,)).fetchone()
        others = _ship_body().open_cited(self.db, first, row["repo"], tuple(sorted(set(cited) - kept)),
                                         tuple(delivered[1:]), body, self.row["branch"]) if row else ()
        return [*delivered, *others]

    def unplanned(self, head: str, body: str) -> list[str]:
        """The refusal for a member that adds a new mechanism (`build.mechanism`) when neither the body nor a
        docs/work design.md at `head` holds its failure table, or none (sd:11508): its table comes before round 1,
        whether or not the change adds a design.md. A design.md covers the marked item it names, or one naming a
        member the marked item waits on (`fields.blocked_by`): a mechanism lead takes the design it waits on into
        its claim, and that design.md names the design item (lead review of sd:11216). One naming any other
        member covers that member alone (sd:12986)."""
        members = [self.lead, *self.others]
        marked = [item for item in members if build.mechanism(self.db, item)]
        if not marked or failure_table(body):
            return []
        git = [*self.tools.git, "-C", str(self.work)]
        tabled: set[int] = set()
        for path in _read([*git, "ls-tree", "-r", "-z", "--name-only", head, "--", "docs/work"],
                          env=self.env).split("\0"):
            if re.fullmatch(r"docs/work/[^/]+/design\.md", path):
                text = _read_bytes([*git, "cat-file", "blob", f"{head}:{path}"], env=self.env).decode("utf-8", "replace")
                if failure_table(text):
                    tabled |= {int(found) for found in re.findall(r"^item:\s*sd:([0-9]+)\b", text, re.M)}
        bare = [item for item in marked if not ({item} | (set(self.waits_on(item)) & set(members))) & tabled]
        if not bare:
            return []
        return [f"{', '.join(f'sd:{item}' for item in bare)} adds a new mechanism, and neither the body nor its "
                f"design.md holds a failure table: {FAILURE_TABLE_RULE}. Add the table, one row per step"]

    def waits_on(self, item: int) -> list[int]:
        """The items `item` waits on (`fields.blocked_by`); none when its fields do not read, so no other
        member's design.md covers it."""
        row = self.db.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()
        try:
            return workflow.item_blocked_by(row) if row else []
        except ValueError:
            return []

    def undesigned(self, head: str, body: str) -> list[str]:
        """The refusal for a design item the branch closes with no design.md of its own, or none (review of
        sd:10096): two designs with one title closed from one file that kept only one. A design.md the branch
        adds or changes under `docs/work` is the file of the item its front matter's `item: sd:N` line names."""
        designs = [item for item in [self.lead, *self.others] if draft.is_design(self.db, item)]
        cited = self.cited(self.work, self.base(), head, body) if designs else None
        designs = [item for item in designs if item in (cited or ())]
        if not designs:
            return []
        git = [*self.tools.git, "-C", str(self.work)]
        owned = set()
        for path in _read([*git, "diff", "--name-only", "-z", "--diff-filter=d", f"{self.base()}...{head}", "--",
                           "docs/work"], env=self.env).split("\0"):
            if re.fullmatch(r"docs/work/[^/]+/design\.md", path):
                text = _read_bytes([*git, "cat-file", "blob", f"{head}:{path}"], env=self.env).decode("utf-8", "replace")
                # The front matter's `item:` line alone: one in a Markdown example names no owner (review).
                # It ends at the first closing `---` line, an empty one too (class pass).
                lines = text.split("\n")
                front = lines[1:lines.index("---", 1)] if lines[0] == "---" and "---" in lines[1:] else []
                named = next((found for line in front if (found := re.fullmatch(r"item:\s*sd:([0-9]+)\s*", line))),
                             None)
                owned |= {int(named.group(1))} if named else set()
        missing = [item for item in designs if item not in owned]
        if not missing:
            return []
        return [f"each design item the branch closes needs a docs/work/<date>-<slug>/design.md of its own: "
                f"{', '.join(f'sd:{item}' for item in missing)} has none whose first `item:` line names it"]

    def untabled(self, head: str, body: str) -> list[str]:
        """The failure-table refusal for a change that moves state in steps, or none (sd:9770).

        `docs/work/*/design.md` exists only for such a change (docs/work/README.md): the change is one when the
        branch adds or changes a design.md there, or one there names a member (`item: sd:N`); deleting a finished
        one moves no state (review of sd:9770). It passes when each such
        design.md, or the body, holds a failure table (`failure_table`): a header and a data row.
        """
        git = [*self.tools.git, "-C", str(self.work)]
        # NUL-split, so git quotes no path (a non-ASCII one under core.quotePath; lane review of 0e395efb).
        changed = _read([*git, "diff", "--name-only", "-z", "--diff-filter=d", f"{self.base()}...{head}", "--",
                         "docs/work"], env=self.env).split("\0")
        named = re.compile(r"^item:\s*sd:(" + "|".join(str(item) for item in [self.lead, *self.others]) + r")\b", re.M)
        # The committed head, as the clean review worktree holds it: no uncommitted or ignored file counts.
        texts = {}
        for path in _read([*git, "ls-tree", "-r", "-z", "--name-only", head, "--", "docs/work"],
                          env=self.env).split("\0"):
            if re.fullmatch(r"docs/work/[^/]+/design\.md", path):
                text = _read_bytes([*git, "cat-file", "blob", f"{head}:{path}"], env=self.env).decode("utf-8", "replace")
                if path in changed or named.search(text):
                    texts[path] = text
        # Each design needs its own table; the body's covers one it names, or the only one (review of sd:9770).
        bare = [path for path, text in sorted(texts.items()) if not failure_table(text)
                and not (failure_table(body) and (len(texts) == 1 or str(Path(path).parent) in body))]
        if not bare:
            return []
        return [f"this change moves state in steps ({', '.join(bare)}), and neither that design.md nor "
                f"the body holds its failure table: {FAILURE_TABLE_RULE}. Add the table, one row per step"]

    def blocked_round(self, blockers: list[dict], head: str) -> str | dict:
        self.blockers = blockers
        self.conflict_file.unlink(missing_ok=True)  # this round's blockers are the fix's now, not a conflict
        # The head these blockers were found at, for the ruling round's rulings: a run a usage limit
        # resumes has another id, so its own review file is no record of it (sd:10286).
        record_state(self.db, "checkpoint", key=f"{ROUND_HEAD}{self.row['build']}", body=head)
        # Whole, as the fix reads them: the lead's note is cut at FINDING_MAX (review of build/sd-1557).
        part = self.round_file.with_name(f".{self.round_file.name}.{os.getpid()}.part")
        part.write_text(json.dumps(blockers))
        os.replace(part, self.round_file)
        # Once per child that blocked: a fault after this write re-walks the held review, which is the same review.
        child = (self.last or {}).get("pid")
        self.once(f"round:{child}", self.count_round)
        # The record the brief's checklist counts (sd:9770).
        self.once(f"blockers:{child}", lambda: add_note(
            self.db, self.lead, "comment",
            (build.ROUND_BLOCKERS + self.summary(blockers, limit=None))[:build.FINDING_MAX]))
        rounds = self.fresh()["review_round"] or 0
        if rounds < REVIEW_ROUNDS:
            return self.fix()
        # One class-pass round past the bound (sd:9263), then one ruling round (sd:10286). None when every member
        # waits on a question no fix answers; a question on one member leaves the others to fix, as enqueue
        # delivers them without it.
        unasked = [item for item in [self.lead, *self.others]
                   if not build.waits_on_operator(self.db, item, self.row["asked_since"])]
        if rounds <= REVIEW_ROUNDS + 1 and unasked:
            return self.fix(self.late_brief(rounds), rounds=rounds)
        return self.finish("blocked", f"{rounds} review rounds left blockers: {self.summary(self.blockers)}")

    def conflict_fix(self, reason: str, head: str) -> str | dict:
        """One fix round for a head enqueue refused `MERGE_CONFLICT` (sd:12837), or the blocked end past its bound.

        No review round: it is counted by its own notes on the lead, up to `build.CONFLICT_REBUILDS`, as the
        lane's conflict rebuild was, so a run at its review bound still recovers. It keeps the last blocking
        round's record (`round_file`, its head) as it was: the ruling round's rulings stay applied to it.
        """
        done = self.db.execute("SELECT COUNT(*) FROM note WHERE item = ? AND body LIKE ?",
                               (self.lead, CONFLICT_FIX + "%")).fetchone()[0]
        # Marked by the refusing enqueue child, not the head: a fix that leaves the head as it was is one more
        # attempt, and a head-keyed mark let it pass the bound forever (sd:12837). A replay of this enqueue holds
        # the same child, so its note, already counted, does not count twice. A note whose answer was lost
        # (`unknown`) passed the bound before it was sent: `once` asks the hub, as `precheck_fix` does (sd:13128).
        mark = f"conflict:{(self.last or {}).get('pid')}"
        if mark not in self.marks and mark not in self.unknown and done >= build.CONFLICT_REBUILDS:
            return self.finish("blocked", f"sd-ship lane enqueue refused after {done} conflict fix rounds: {reason}")
        self.once(mark, lambda: add_note(
            self.db, self.lead, "comment",
            f"{CONFLICT_FIX}{min(done + 1, build.CONFLICT_REBUILDS)} of {build.CONFLICT_REBUILDS} at {head[:12]}: "
            f"{reason}"[:build.FINDING_MAX]))
        self.blockers = [{"path": "enqueue check", "line": "-", "summary": reason}]
        part = self.conflict_file.with_name(f".{self.conflict_file.name}.{os.getpid()}.part")
        part.write_text(json.dumps(self.blockers))
        os.replace(part, self.conflict_file)
        return self.fix()

    def precheck_fix(self, refused: list[str], head: str) -> str | dict:
        """One fix round for what an enqueue check refused at `head`, or the blocked end past its bound.

        No review ran, so no review round counts (sd:12987): two of them asked a failure table before any review.
        Its own notes on the lead bound it, `REVIEW_ROUNDS` + 1 per run, as many fixes as review rounds allow.
        It keeps its blockers where a conflict fix keeps its own (`conflict_file`), so a resumed fix reads them.
        """
        prefix = f"{PRECHECK_FIX}{self.ident} "
        done = self.precheck_fixes()
        bound = REVIEW_ROUNDS + 1
        reason = "; ".join(refused)
        # Marked by the builder child whose head was refused: a replay of this check holds the same child. A
        # note whose answer was lost (`unknown`) passed the bound before it was sent, and the count may hold it
        # now: `once` asks the hub about it, the bound does not count it against its own fix (review of sd:12987).
        mark = f"precheck:{(self.last or {}).get('pid')}"
        if mark not in self.marks and mark not in self.unknown and done >= bound:
            return self.finish("blocked", f"the enqueue checks still refused after {done} fix rounds: {reason}")
        self.once(mark, lambda: add_note(self.db, self.lead, "comment",
                                         f"{prefix}{min(done + 1, bound)} of {bound} at {head[:12]}: "
                                         f"{reason}"[:build.FINDING_MAX]))
        self.blockers = [{"path": "enqueue check", "line": "-", "summary": text} for text in refused]
        part = self.conflict_file.with_name(f".{self.conflict_file.name}.{os.getpid()}.part")
        part.write_text(json.dumps(self.blockers))
        os.replace(part, self.conflict_file)
        return self.fix()

    def precheck_fixes(self) -> int:
        """How many fix rounds an enqueue check gave this run (`precheck_fix`), from its notes on the lead."""
        prefix = f"{PRECHECK_FIX}{self.ident} "
        return self.db.execute("SELECT COUNT(*) FROM note WHERE item = ? AND substr(body, 1, ?) = ?",
                               (self.lead, len(prefix), prefix)).fetchone()[0]

    def conflict_blockers(self) -> list[dict]:
        """The enqueue conflict a fix is working on, as `conflict_fix` kept it; [] for none or an unreadable file."""
        try:
            rows = json.loads(self.conflict_file.read_text())
        except (OSError, ValueError):
            return []
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    @staticmethod
    def late_brief(rounds: int) -> str:
        """The fix brief for a round at or past the bound: the class pass, then the ruling round (sd:10286)."""
        return CLASS_PASS if rounds == REVIEW_ROUNDS else RULING

    def known_failure(self) -> bool:
        """Whether the last blocking round, after which a fix ran, failed a check: a blocker with no line
        that is no enqueue check, from this run's checks or the review's gate (sd:10914)."""
        return bool(self.fresh()["review_round"]) and any(
            row.get("line") == "-" and row.get("path") != "enqueue check" for row in self.round_blockers())

    def round_blockers(self) -> list[dict]:
        """The last blocking round's findings as `blocked_round` kept them; [] for none or an unreadable file."""
        try:
            rows = json.loads(self.round_file.read_text())
        except (OSError, ValueError):
            return []
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def resume_fix(self) -> str | dict:
        """The interrupted fix again, with its own brief: the class pass or the ruling round (`blocked_round`)."""
        rounds = self.fresh()["review_round"] or 0
        return self.fix(self.late_brief(rounds), rounds=rounds) if rounds >= REVIEW_ROUNDS else self.fix()

    def count_round(self) -> None:
        if not build.write(self.db, self.ident, review_round=(self.fresh()["review_round"] or 0) + 1):
            raise Lost

    def fix_role(self) -> str:
        """What this round's fix child starts as: a round's count moves only between two fixes."""
        return f"fix:{self.fresh()['review_round'] or 0}"

    def fix(self, brief: str = FIX, **extra: object) -> str | dict:
        self.enter("fixing")
        session = self.fresh()["session_id"]
        if not session:
            return self.finish("blocked", "no builder session recorded to resume for the fix")
        blockers = self.summary(self.blockers, limit=None)
        if brief is RULING:
            # Numbered, as the rulings name them. A rulings file from an earlier child is not this round's
            # (a usage-limit resume, a retry that kept the count); a replayed child keeps what it wrote.
            blockers = self.numbered(self.blockers)
            if not self.will_replay("claude", self.fix_role()):
                self.rulings.unlink(missing_ok=True)
        prompt = brief.format(blockers=blockers, **self.brief(), **extra, rulings=self.rulings)
        rounds = self.fresh()["review_round"] or 0
        if rounds <= ESCALATE_AFTER:
            return self.claude(prompt, session=session, then="reviewing", role=self.fix_role())
        self.once("escalated", lambda: self.escalate(rounds))
        # The ruling round rules, then fixes only its FIX rulings: no class enumeration (sd:10286).
        suffix = "" if brief is RULING else ESCALATED.format(rounds=rounds)
        return self.claude(prompt + suffix, session=session, then="reviewing",
                           role=self.fix_role(), model=STRONGEST, effort=ESCALATED_EFFORT)

    def escalate(self, rounds: int) -> None:
        """Record on the lead item that this run's fix rounds now escalate (pack sd:9264).

        A note, not the run's `model`: a retry copies that column, and its first build should not escalate.
        """
        add_note(self.db, self.lead, "comment", f"Build run {self.ident}: fix rounds escalated to {STRONGEST} at "
                                                f"{ESCALATED_EFFORT} effort after {rounds} review rounds with blockers")

    def enqueuing(self) -> str | dict:
        if not build.enqueuing(self.db, self.ident):
            if self.fresh()["cancel_requested"]:
                raise Cancelled
            raise Lost
        self.last_beat = time.monotonic()
        head = self.head()
        unmanaged = build.unmanaged(self.db, self.row["repo"])
        # No lane gate re-checks an unmanaged head: it publishes only the head this supervisor's review and
        # checks passed, so a resumed or retried run reviews and tests again first (review of pack sd:7868).
        if head != self.reviewed and (unmanaged or self.reviewed is not None):
            if not build.write(self.db, self.ident, step="reviewing"):
                raise Lost
            return "reviewing"
        try:
            body = self.body.read_text(encoding="utf-8")
        except OSError:
            body = ""
        except ValueError:
            return self.finish("blocked", f"the body at {self.body} is not UTF-8 text")
        cited = self.cited(self.work, self.base(), head, body)
        if cited is None:
            raise Unread(f"the commits {head[:12]} adds were not read")
        # Delivery as the lane reads it: a member no `Closes:` trailer cites was skipped, and stays open. A
        # member skipped with a question, or a design whose ruling was taken back, does not deliver (pack
        # sd:6571, class pass of sd:10096); a design that holds the delivery, or one alone, blocks. One rule,
        # `build.delivery_hold`, which `sd-ship lane enqueue --build` asks too (sd:11280).
        # A member the operator cancelled on its own needs no line: the lane reads it from data (`build.left`).
        # A rebuild of a lane-failed bundle can hold that bundle's trailers (`start_point`), and the start read
        # them once: one a revert hid there, revived since, would close an item no one selected. Read again
        # here, each outside the bundle stays open (class pass of build/sd-1808).
        delivered, asked, outside, held = build.delivery_hold(self.db, self.row["build"], [self.lead, *self.others],
                                                               cited, self.row["asked_since"])
        if held:  # all asked delivers nothing to retry; any other hold names what to settle first
            return self.finish("blocked", f"{held}, then Retry" if delivered else held)
        if outside:
            self.once("outside", lambda: add_note(
                self.db, self.lead, "comment", f"Build run {self.ident}: {self.row['branch']} has commits that "
                f"close {', '.join(f'sd:{item}' for item in outside)}, outside this bundle; a `Refs:` line in the "
                f"body keeps each open"))
        if asked or outside:
            # The lane closes every open item a branch trailer cites; a `Refs:` line keeps these open.
            kept = with_refs(body, [*asked, *outside])
            if kept is None:
                return self.finish("blocked", f"the body at {self.body} ends inside a code fence or a comment, "
                                              f"so no `Refs:` line added after it keeps an item open; close it, "
                                              f"then Retry")
            if kept != body:
                body = kept
                self.body.write_text(body, encoding="utf-8")
        if not delivered:
            return self.finish("blocked", "the branch delivers no item: no commit has a `Closes: sd:N` trailer "
                                          "for one of the run's items")
        if not unmanaged:
            entry = lane_entry(self.tools.ship, self.work, delivered, branch=self.row["branch"], env=self.env,
                               branchless=build.lane_failed_start(self.db, self.row["build"]) is None)
            # Only this run's branch's entry is its own (`lane_entry`): a rebuild that starts at a failed
            # bundle's head (`start_point`) shares that head with the old failed entry (review of build/sd-1808).
            if entry and entry.get("status") != "cancelled" and entry.get("expected_head") == head:
                return self.lane_done(entry, delivered, head)
        try:
            title = self.title.read_text(encoding="utf-8").strip()
        except (OSError, ValueError):  # missing or not UTF-8: refused just below
            title = ""
        if not title or len(title) > TITLE_MAX or "\n" in title:
            return self.finish("blocked", f"the title at {self.title} is missing, not UTF-8 text, or over "
                                          f"{TITLE_MAX} characters")
        errors = self.out("lint.err")
        self.empty(errors, "lint")
        # A foreign repository's docs tree follows none of this pack's rules: only the body is linted there.
        if self.child(self.lint(), cwd=self.work, name="lint") != 0:
            # The lint prints its failures on stderr; its stdout holds only notes (pack sd:6402).
            try:
                failures = [line[5:] for line in errors.read_text(encoding="utf-8").splitlines()
                            if line.startswith("FAIL ")]
            except OSError:
                failures = []
            return self.finish("blocked", f"sd-docs-lint refused the body at {self.body}: "
                                          f"{'; '.join(failures[:3]) or 'no FAIL line'}; see {errors}")
        if unmanaged:
            return self.publish(head, title, delivered)
        out = self.out("enqueue")
        items = [arg for item in delivered for arg in ("--item", str(item))]
        for attempt in range(1, ENQUEUE_TRIES + 1):
            self.empty(out, "enqueue")
            # The run is each delivered item's whole delivery, so it is the last pull request: `--deliver`.
            self.child([*self.tools.ship, "-C", str(self.work), "lane", "enqueue", *items, "--deliver", "--title",
                        title, "--body-file", str(self.body), "--expected-head", head], cwd=self.work, name="enqueue")
            try:
                answer = json.loads(out.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                answer = None
            if isinstance(answer, dict) and answer.get("ok") is True:
                return self.lane_done(answer, delivered, head)
            # pack sd:10420: the enqueue imports an earlier version's queue file first, and then refuses an item
            # that file queued or ended at this head; the shared queue says whether that entry is this head, read
            # as before the enqueue: an entry the lane failed is the run's, for the watch to end, not to requeue.
            # A dropped hub may also have lost the answer of an enqueue that landed: the same read finds it, and
            # an unread one leaves it to the next enqueue, which refuses an item already queued at this head.
            again = isinstance(answer, dict) and answer.get("code") == HUB_UNAVAILABLE and attempt < ENQUEUE_TRIES
            try:
                entry = lane_entry(self.tools.ship, self.work, delivered, branch=self.row["branch"], env=self.env,
                                   branchless=build.lane_failed_start(self.db, self.row["build"]) is None)
            except Unread:
                if not again:
                    raise
                entry = None
            if entry and entry.get("status") != "cancelled" and entry.get("expected_head") == head:
                return self.lane_done(entry, delivered, head)
            if not again:  # sd:11504: only a hub that did not answer is asked again, once it answers
                break
            if not self.hub_back():
                return {"run": self.ident, "outcome": None,
                        "why": f"no answer from the hub for {self.settle_seconds:g} s after an enqueue refused: "
                               f"{answer.get('error')}"}
            if not build.enqueuing(self.db, self.ident):  # a cancel asked while the hub was away wins
                if self.fresh()["cancel_requested"]:
                    raise Cancelled
                raise Lost
        reason = answer.get("error") if isinstance(answer, dict) else "no JSON answer"
        if isinstance(answer, dict) and answer.get("code") == UNTABLED:
            # The lane read an item the precheck did not (`delivering`): the builder adds the table, as for a
            # precheck refusal, and the head is reviewed again; nothing was queued (class pass of sd:12832).
            return self.precheck_fix([str(reason)], head)

        if isinstance(answer, dict) and answer.get("code") == MERGE_CONFLICT:
            # Before the probe the lane met this conflict and `build.lane_failed` queued a rebuild; the builder
            # still holds the branch here, so it merges main now, bounded by the run's review rounds.
            return self.conflict_fix(str(reason), head)
        return self.finish("blocked", f"sd-ship lane enqueue refused: {reason}; see {out}")

    def hub_back(self) -> bool:
        """Whether the hub answers this supervisor again within `settle_seconds`, asked every few seconds."""
        stop = time.monotonic() + self.settle_seconds
        while True:
            time.sleep(min(self.beat_seconds, 5.0))
            try:
                self.db.execute("SELECT 1").fetchone()
                return True
            except HUB_FAULTS:
                if time.monotonic() >= stop:
                    return False

    def unfinished_aside(self, head: str, delivered: list[int]) -> bool:
        """Whether a member the run skipped may have unfinished work on the branch (`uncited`, review of
        sd:11248); False when it skipped none."""
        members = [self.lead, *self.others]
        return any(item not in delivered for item in members) and self.uncited(head, members)

    def lane_done(self, entry: dict, delivered: list[int], head: str) -> str | dict:
        if build.enqueued(self.db, self.ident, delivered, uncited=self.unfinished_aside(head, delivered)):
            add_note(self.db, delivered[0], "comment",
                     f"Build run {self.ident} enqueued {self.row['branch']} in the lane"
                     f"{' as entry ' + str(entry.get('id')) if entry.get('id') else ''}")
            return "enqueued"
        if self.fresh()["cancel_requested"]:
            return self.finish("blocked", f"a cancel was asked after the lane entry was written; cancel it with "
                                          f"`sd-ship lane cancel {delivered[0]}`")
        raise Lost

    def publish(self, head: str, title: str, delivered: list[int]) -> str | dict:
        """An unmanaged repository's end (pack sd:7868): push the branch, open or find its draft pull request,
        link it on the first delivered task, then `enqueued` with the run's `detail` naming it. No lane, no merge.

        Each step finds its own state on a retry: the push of the same head is a no-op, an open pull request
        for the branch is reused, and the link of the same url changes nothing.
        """
        remote = self.db.execute(f"SELECT remote FROM repo WHERE path IN ({paths.placeholders(paths.keys(self.row['repo']))})",
                                 paths.keys(self.row["repo"])).fetchone()
        repository = build.github_repository(remote["remote"] if remote else None)
        if not repository:
            return self.finish("blocked", "the repository's remote is not on GitHub, so no draft pull request opens")
        branch = self.row["branch"]
        # The owners of a private repository already see work names; a public one, or one whose visibility did
        # not read, is scanned first, as machine-setup guards only public clones (operator ruling, pack sd:7868).
        if self.private(repository):
            self.note(self.lead, f"Build run {self.ident}: {repository} is private, so the "
                                 f"privacy-pattern scan before the push was skipped")
        else:
            leaked = self.leaks(head, title)
            if leaked:
                return self.finish("blocked", f"nothing was pushed: {leaked}")
        if self.child([*self.tools.git, "-C", str(self.work), "push", "-q", "origin", f"{head}:refs/heads/{branch}"],
                      cwd=self.work, name="push") != 0:
            return self.finish("blocked", f"git push of {branch} to origin failed; see {self.out('push.err')}")
        url = self.open_pull(repository, branch, title, head)
        if isinstance(url, dict):
            return url
        try:
            contributions.configure(self.db, delivered[0], {"pull_url": url}, who="build")
        except WorkflowError as error:
            return self.finish("blocked", f"{url} is open, but linking it on sd:{delivered[0]} failed: {error}")
        if not build.write(self.db, self.ident, detail=build.DRAFT_PULL + url):
            raise Lost
        if build.enqueued(self.db, self.ident, delivered, held_by=build.DRAFT_PULL + url,
                          uncited=self.unfinished_aside(head, delivered)):
            add_note(self.db, delivered[0], "comment",
                     f"Build run {self.ident} pushed {branch} and opened {build.DRAFT_PULL}{url}; "
                     f"its owners merge it, and the merge closes the delivered items")
            return "enqueued"
        if self.fresh()["cancel_requested"]:
            return self.finish("blocked", f"a cancel was asked after {url} opened; close it on GitHub")
        raise Lost

    def private(self, repository: str) -> bool:
        """True only when `gh repo view` reads `repository` as private; a failed or odd read is False (public)."""
        try:
            done = subprocess.run([*self.tools.gh, "repo", "view", repository, "--json", "isPrivate"],
                                  capture_output=True, text=True, timeout=READ_SECONDS, check=False,
                                  stdin=subprocess.DEVNULL, env=self.env)
            answer = json.loads(done.stdout) if done.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, ValueError):
            return False
        return isinstance(answer, dict) and answer.get("isPrivate") is True

    def leaks(self, head: str, title: str) -> str:
        """What the privacy-pattern scan refuses in the text a publish sends; "" when it passed.

        It reads the title, the body, and each commit in base..head as `leak-guard.sh check` does: its message,
        the paths it touches and its added lines. A scan that matches, fails or has no pattern is a refusal:
        unknown is not clean before a push to someone else's repository.
        """
        # Bytes throughout, split on LF alone: a file or body that is not UTF-8 is scanned, not a crash, and a CR
        # or form feed inside a line does not cut it in two (review of ac8175265). Patterns match ASCII values.
        try:
            body = self.body.read_bytes()
        except OSError:
            body = b""
        span = f"{self.base()}..{head}"
        # A merge commit's diff is against its first parent, the branch: every byte the merge adds to the
        # branch, a conflict resolution's too, which plain `git log` leaves out (review of 5a5adca64). Beside it
        # come main's bytes, already in the target repository: a match there blocks, it never leaks. `--cc`
        # would show only the resolution, in a combined format this parse does not read. A root commit's diff
        # is forced on, whatever `log.showRoot` says.
        git = [*self.tools.git, "-C", str(self.work), "-c", "core.quotePath=false", "-c", "log.showRoot=true",
               "log", "--no-color", "--no-ext-diff", "--no-renames", "--diff-merges=first-parent"]
        messages = _read_bytes([*git, "--format=%B", span], env=self.env)
        touched = _read_bytes([*git, "--format=", "--name-only", "-z", span], env=self.env)
        diff = _read_bytes([*git, "--format=", "-p", "--unified=0", span], env=self.env)
        # A file's header runs from `diff --git` to its first `@@`: mode, index, rename, `Binary files` and the
        # `---`/`+++` lines are skipped there, and a hunk line is `+`, `-` or `\`, so `+++x` in a hunk is the
        # added line `++x`. Messages and paths come from their own reads, never from this parse.
        added, header = [], False
        for line in diff.split(b"\n"):
            if line.startswith(b"diff --git "):
                header = True
            elif line.startswith(b"@@"):
                header = False
            elif not header and line.startswith(b"+"):
                added.append(line[1:])
        parts = [("the title", [title.encode("utf-8", "surrogateescape")]), ("the body", body.split(b"\n")),
                 ("the commits", [*messages.split(b"\n"), *(name for name in touched.split(b"\0") if name), *added])]
        text = b"".join(line.replace(b"\n", b" ") + b"\n" for _part, lines in parts for line in lines)
        try:
            done = subprocess.run(self.tools.guard, input=text, capture_output=True, timeout=READ_SECONDS,
                                  check=False, env=self.env)
        except (OSError, subprocess.SubprocessError) as error:
            return f"the privacy-pattern scan did not run: {type(error).__name__}"
        if done.returncode == 0:
            return ""
        if done.returncode != 1:
            return (f"the privacy-pattern scan could not check the text (exit {done.returncode}; 3 is no pattern "
                    f"file): {done.stderr.decode('utf-8', 'replace').strip()[-300:]}")
        hits, first = set(), 1
        numbers = {int(word) for word in done.stdout.split() if word.isdigit()}
        for part, lines in parts:
            if any(first <= number < first + len(lines) for number in numbers):
                hits.add(part)
            first += len(lines)
        return f"a privacy pattern matches {', '.join(sorted(hits)) or 'the text'}; replace the value with a synthetic one"

    def open_pull(self, repository: str, branch: str, title: str, head: str) -> str | dict:
        """The open pull request for `branch`, or a new draft one; its url, or the run's blocked end.

        `gh pr list --head` matches the branch name alone, so a fork's pull request with the same name is
        listed too, and is never this run's: only one from `repository` itself counts. That one must target
        the run's base and hold the pushed `head`, or it is not linked (review of b34af431e). GitHub moves
        `headRefOid` a moment after a push, so another head is unread, for the reap's retry to read again.
        """
        listed = _read([*self.tools.gh, "pr", "list", "--repo", repository, "--head", branch, "--state", "open",
                        "--json", "url,isCrossRepository,baseRefName,headRefOid", "--limit", "5"], env=self.env)
        try:
            rows = json.loads(listed)
        except ValueError:
            raise Unread("gh pr list answered no JSON") from None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise Unread("gh pr list gave no list of pull requests")
        if not all(isinstance(row.get("url"), str) and contributions.PULL.fullmatch(row["url"])
                   and isinstance(row.get("isCrossRepository"), bool) for row in rows):
            raise Unread("gh pr list gave no pull-request urls with their head repository")
        own = [row for row in rows if row["isCrossRepository"] is False]
        if len(own) > 1:
            return self.finish("blocked", f"{len(own)} open pull requests use {branch}: "
                                          f"{', '.join(row['url'] for row in own)}")
        if own:
            url, base = own[0]["url"], self.base().removeprefix("origin/")
            if own[0].get("baseRefName") != base:
                return self.finish("blocked", f"{url} uses {branch} but targets {own[0].get('baseRefName')!r}, "
                                              f"not {base!r}; it was not linked: close it or retarget it")
            if own[0].get("headRefOid") != head:
                raise Unread(f"{url} reads head {own[0].get('headRefOid')!r}, not the pushed {head[:12]}")
            return url
        out = self.out("pull")
        self.empty(out, "pull")
        if self.child([*self.tools.gh, "pr", "create", "--repo", repository, "--draft", "--head", branch,
                       "--base", self.base().removeprefix("origin/"), "--title", title, "--body-file", str(self.body)],
                      cwd=self.work, name="pull") != 0:
            return self.finish("blocked", f"gh pr create refused the draft pull request; see {self.out('pull.err')}")
        found = [line.strip() for line in out.read_text(encoding="utf-8").splitlines()
                 if contributions.PULL.fullmatch(line.strip())]
        if not found:
            # Opened, perhaps, with its url unread: the retry's list finds it, so none opens twice.
            raise Unread(f"gh pr create printed no pull-request url; see {out}")
        return found[-1]

    def checking(self) -> str:
        """After an auto-pickup merge: refresh the repository, then the dashboard's health (design, "Auto-pickup").

        A non-zero exit turns auto-pickup off and files an item (`build.health_failed`), then the run cleans up.
        A check that gives no answer raises, so the reap retries it once; a second loss is `_health_unknown`.
        A refresh refused busy, nothing moved (`REFRESH_BUSY`), is no answer too (sd:11068).
        """
        self.enter("checking")
        for argv, name, said in (([*self.tools.sync, "refresh", str(self.repo)], "checking-sync", "repo-sync.sh refresh"),
                                 ([*self.tools.health, "health"], "checking-health", "dashboard.sh health")):
            errors = self.out(name + ".err")
            # The log appends across attempts: only this attempt's lines count, so an earlier busy line excuses nothing.
            offset = errors.stat().st_size if errors.is_file() else 0
            code = self.child(argv, cwd=self.repo, name=name)
            if code == 1 and name == "checking-sync":
                busy = _busy_refusal(errors, offset)
                if busy is not None:
                    raise Unread(f"`{said}` refused, nothing moved: still waiting for {busy}; no answer yet")
            if code != 0:
                build.health_failed(self.db, self.ident, f"`{said}` exit {code}; output in {self.out(name)}")
                break
        return "cleaning"

    def cleaning(self) -> dict:
        self.enter("cleaning")
        try:  # a run that died mid-removal left the tree aside
            put_back(self.tools.git, str(self.repo), str(self.work), env=self.env)
        except Unread as unread:
            self.note(self.lead, f"Build run {self.ident} kept worktree {self.work}: it is aside ({unread})")
            return self.finish("done", f"worktree {self.work} kept: aside")
        if not self.work.is_dir():
            return self.finish("done", f"worktree {self.work} was already removed")
        # A session other than this run's builder works in it (pack sd:6024): it stays, and keeps every file.
        own = self.fresh()["session_id"]
        holds = holds_on(self.db, str(self.work), exclude=(own,) if own else ())
        if holds:
            self.note(self.lead, f"Build run {self.ident} kept worktree {self.work}: {holds}")
            return self.finish("done", f"worktree {self.work} kept: {holds}")
        generated = repos.generated_paths(self.db, self.repo)
        try:
            # sd:10752: a file the repository declares its tools write keeps no tree; any other file does.
            dirty = kept_files(self.tools.git, str(self.work), env=self.env, generated=generated)
        except Unread as unread:
            dirty = f"unread: {unread}"
        if dirty:
            first = dirty.split("\n")[0]
            self.note(self.lead, f"Build run {self.ident} kept worktree {self.work}: it is not clean ({first})")
            return self.finish("done", f"worktree {self.work} kept: not clean")
        try:
            # The hold and the clean check read above went stale meanwhile: both are read again with the remove.
            held = remove_unheld(self.db, self.tools.git, str(self.repo), str(self.work),
                                 exclude=(own,) if own else (), generated=generated, env=self.env)
        except Unread as unread:
            self.note(self.lead, f"Build run {self.ident} kept worktree {self.work}: git worktree remove failed "
                                 f"({unread})")
            return self.finish("done", f"worktree {self.work} kept: removal failed")
        if held:
            self.note(self.lead, f"Build run {self.ident} kept worktree {self.work}: {held}")
            return self.finish("done", f"worktree {self.work} kept: {held}")
        return self.finish("done", f"worktree {self.work} removed")

    # ------------------------------------------------------------ helpers

    def lint(self) -> list[str]:
        """The body lint's argv, as the run checks the body and as the brief has the builder run it (sd:11664).
        A foreign repository's docs tree follows none of this pack's rules: only the body is linted there."""
        only = ["--body-only"] if build.unmanaged(self.db, self.row["repo"]) else []
        return [*self.tools.lint, "--pr-body", str(self.body), *only]

    def builder_report_lint(self) -> list[str]:
        """The lint the brief has the builder run before its report: the body lint, and with the title enqueue's
        own check of the title, body and commits (sd:12839); a foreign repository reaches no lane, so no title."""
        lint = self.lint()
        return lint if "--body-only" in lint else [*lint, "--pr-title", str(self.title)]

    def claude(self, prompt: str, *, session: str | None, then: str, role: str, model: str | None = None,
               effort: str | None = None) -> str | dict:
        argv = [*self.tools.claude, "-p", prompt, "--output-format", "stream-json", "--verbose",
                "--allowedTools", *ALLOWED, "--permission-mode", "auto", "--max-turns", str(MAX_TURNS),
                "--model", model or self.row["model"] or build.OPUS, *(["--effort", effort] if effort else [])]
        if session:
            argv += ["--resume", session]
        # Read again at each spawn: the load moves over a run. Only the builder's child gets the cap: in
        # `self.env` it reached the gate this supervisor runs, which split no module under load (sd:11403).
        env = {**self.env, **self.threads()}
        offset = self.start_offset(role)
        before = self.read_head()
        self.child(argv, cwd=self.work, name="claude", out=self.log, session=session is None, offset=offset, role=role,
                   env=env)
        with open(self.log, "rb") as handle:
            handle.seek(offset)
            lines = handle.read().decode("utf-8", "replace").splitlines()
        verdict = judge(lines, session=session or self.fresh()["session_id"])
        final = verdict.get("final")
        if final is not None:
            fields: dict[str, Any] = {"final": json.dumps(final, sort_keys=True)[:65536]}
            if verdict.get("session_id") and not session:
                fields["session_id"] = verdict["session_id"]
            if not build.write(self.db, self.ident, **fields):
                raise Lost
            self.once("cost", lambda: self.cost(final))
        # A denial the builder got past, its result a success, a new commit of its own and its worktree finished,
        # is no loss: the review and the gate judge the work, and the report names the call (sd:9054). A fix
        # round or a resumed run starts ahead, so only a moved head shows this child committed.
        got_past = (verdict["state"] == "denied" and final.get("subtype") == "success"
                    and final.get("is_error") is False and before is not None
                    and self.read_head() not in (None, before) and not self.unfinished())
        if verdict["state"] == "pass" or got_past:
            if isinstance(final, dict) and isinstance(final.get("result"), str) and final["result"].strip():
                denied = f"\nDenied on the way: {verdict['calls']}"[:2000] if got_past else ""
                self.once("report", lambda: add_note(self.db, self.lead, "comment",
                                                     f"Build run {self.ident} report:\n{final['result'][:8000]}"
                                                     f"{denied}"))
            problem = self.unfinished()
            # A builder that skipped every item with a question left no
            # commit on purpose: the run waits on the answers (sd:9219).
            items = [self.lead, *self.others]
            if problem.startswith("the builder left no commit") and all(
                    build.open_question(self.db, [item], self.row["asked_since"], pending=True) for item in items):
                problem = f"{build.ASKED}{', '.join(f'sd:{item}' for item in sorted(items))}"
            return self.finish("blocked", problem) if problem else then
        if verdict["state"] == "denied":
            # The first denial at a step is a loss: `_settle` requeues it once, the call in its brief (pack
            # sd:6723). One with no retry left asks the operator.
            if self.losses() < build.RETRIES:
                return self.finish("denied", f"permission denied: {verdict['calls']}"[:2000])
            return self.finish("blocked", verdict["why"], question=self.denial_question(verdict))
        if verdict["state"] == "max_turns":
            return self.finish("error_max_turns", verdict["why"])
        if verdict["state"] == "rate_limited":
            return self.finish(build.RATE_LIMITED, f"{verdict['why']}; log {self.log}")
        return self.finish("blocked", f"{verdict['why']}; log {self.log}")

    def losses(self) -> int:
        """The losses earlier runs of this bundle had at this run's step: `_settle` retries while under `RETRIES`."""
        marks = ", ".join("?" for _ in build.LOSSES)
        return self.db.execute(f"SELECT COUNT(*) FROM runner_run WHERE build = ? AND step IS ? AND id != ? "
                               f"AND outcome IN ({marks})",
                               (self.row["build"], self.fresh()["step"], self.ident, *build.LOSSES)).fetchone()[0]

    def cost(self, final: dict) -> None:
        usage = final.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        usd = final.get("total_cost_usd")
        row = dict(source="run", role="author", repo=self.row["repo"], build=self.row["build"],
                   pass_=self.ident, owner_pid=os.getpid(),
                   tokens_in=usage.get("input_tokens") if isinstance(usage.get("input_tokens"), int) else None,
                   tokens_out=usage.get("output_tokens") if isinstance(usage.get("output_tokens"), int) else None,
                   usd=float(usd) if isinstance(usd, (int, float)) else None)
        provider, bill = self.attribution()
        if provider is None and bill is None:
            record_cost(self.db, **row)
            return
        try:
            record_cost(self.db, provider=provider, bill=bill, **row)
        except sqlite3.IntegrityError:  # a row `attribution` read is gone: the cost outranks its attribution
            record_cost(self.db, **row)

    def attribution(self) -> tuple[str | None, str | None]:
        """The provider and bill a builder row names: `claude -p` is the registry's `claude` entry (sd:10400).

        No registry, one that does not read, no `claude` entry or no row to name stays unknown, (None, None): a
        missing bill is not guessed, and the cost row is still written.
        """
        try:
            entry = read_registry(connection=self.db).providers.get(PROVIDER)
            if entry is None:
                return None, None
            named = {table: self.db.execute(f"SELECT 1 FROM {table} WHERE name = ?", (name,)).fetchone() is not None
                     for table, name in (("provider", PROVIDER), ("bill", entry.bill))}
        except Exception:  # noqa: BLE001 - the lookup is optional: a file `registry.parse` meets with a
            return None, None  # `UnicodeDecodeError` or a `TypeError` must not end a run before its result
        return (PROVIDER if named["provider"] else None), (entry.bill if named["bill"] else None)

    def unfinished(self) -> str:
        """Why a passing builder's worktree is not done: dirty, or no commit ahead of the base; empty when done."""
        try:
            if _read([*self.tools.git, "-C", str(self.work), "status", "--porcelain"], env=self.env).strip():
                return f"the builder left worktree {self.work} dirty"
            ahead = _read([*self.tools.git, "-C", str(self.work), "rev-list", "--count", f"{self.base()}..HEAD"], env=self.env)
        except Unread as unread:
            return f"the worktree was not read: {unread}"
        return "" if ahead.strip().isdigit() and int(ahead) > 0 else f"the builder left no commit on {self.row['branch']}"

    def base(self) -> str:
        """`origin/<branch>` the build starts from and opens its pull request onto: the row's `policy.base`,
        else `origin/HEAD` (sd:12894). A hub fault reading the row raises, never a guessed base."""
        declared = policy_base(repos.declarations(self.db, self.row["repo"]))
        if declared:
            return f"origin/{declared}"
        try:
            ref = _read([*self.tools.git, "-C", str(self.repo), "symbolic-ref", "--short", "refs/remotes/origin/HEAD"], env=self.env)
        except Unread:
            return "origin/main"
        return ref.strip() or "origin/main"

    def read_head(self) -> str | None:
        """The worktree's head, or None when it does not read."""
        try:
            return self.head()
        except Unread:
            return None

    def head(self) -> str:
        return _read([*self.tools.git, "-C", str(self.work), "rev-parse", "HEAD"], env=self.env).strip()

    def pause(self, seconds: float) -> None:
        """Wait `seconds`, beating, so the reap keeps the run and a cancel still ends it.
        ponytail: the run holds its slot while it waits; a not-before column on the queue frees it if that matters."""
        stop = time.monotonic() + seconds
        while (left := stop - time.monotonic()) > 0:
            time.sleep(min(self.beat_seconds, left))
            self.enter("reviewing")

    def out(self, name: str) -> Path:
        return self.logs / f"{self.ident}.{name}.out"

    # -------------------------------------------------------------- children

    def child(self, argv: list[str], *, cwd: Path, name: str, out: Path | None = None, session: bool = False,
              descendants: bool = False, offset: int = 0, role: str | None = None, env: dict | None = None) -> int:
        """Run one child in its own process group, recorded before it runs; its exit code.

        The child waits on a pipe until `builder_pgid` and `builder_start`
        are written, then execs `argv`; a failed write closes the pipe and
        the child exits unrun. While it runs, the supervisor beats, stops at
        a requested cancel or a lost run, and ends it past `timeout`. Its
        group must read gone after it exits, or the run is a `Survivor`.
        The groups its descendants run in (`sd gate run` puts its command in
        one) are ended with it and must read gone too. With `descendants`,
        each is also recorded while it runs, so one that outlives its parent
        is still ended (`ours`). On a replay a child that already ran answers from its record (`replayed`).
        """
        replayed = self.replayed(argv, name, role)
        if replayed is not None:
            return replayed
        target = out or self.out(name)
        read, gate = os.pipe()
        try:
            with open(target, "ab") as sink, open(self.out(name + ".err"), "ab") as errors:
                process = subprocess.Popen([sys.executable, "-c", GATE, str(read), *argv], cwd=cwd,
                                           stdin=subprocess.DEVNULL, stdout=sink, stderr=errors,
                                           env=self.env if env is None else env, pass_fds=(read,), start_new_session=True)
        except OSError:
            os.close(gate)
            raise
        finally:
            os.close(read)
        try:
            try:
                recorded = build.write(self.db, self.ident, builder_pgid=process.pid,
                                       builder_start=self.probe.started(process.pid))
                if recorded:
                    os.write(gate, b"1")
            finally:
                os.close(gate)
        except HUB_FAULTS:
            process.wait()  # its gate closed unwritten: it exits unrun, and the walk starts it again
            raise
        if not recorded:
            process.wait()
            raise Lost
        self.last = {"name": name, "argv": argv, "pid": process.pid, "exit": None, "session": session, "offset": offset,
                     "as": role}
        for mark in CHILD_MARKS:
            self.marks.discard(mark)
            self.unknown.pop(mark, None)
        self.down_since = None
        self.groups = {} if descendants else None
        return self.waited(process, name, session=session, deadline=time.monotonic() + self.timeout)

    def waited(self, process, name: str, *, session: bool, deadline: float) -> int:
        """Wait out one recorded child, beating; its exit code once its group is gone.

        A hub fault leaves the child running: the beat is skipped, as at a held lock, and the next one tries
        again (pack sd:8182). One beat landing clears the outage and reads the run again.
        """
        self.deadline = deadline
        while True:
            try:
                code = process.wait(timeout=min(1.0, self.beat_seconds))
                break
            except subprocess.TimeoutExpired:
                pass
            if self.groups is not None:
                for group, start in (build.descendant_groups(process.pid) or {}).items():
                    self.groups.setdefault(group, start)
                # Only groups still the run's stay: one that ended leaves at this poll, before a pid wrap can
                # give its number to an unrelated group whose EPERM read as a Survivor (sd:7909).
                self.groups = {group: start for group, start in self.groups.items() if self.ours(group, start)}
            try:
                if session and not self.hub_down:
                    self.watch_session()
                self.beat(process)
            except Lost:
                # No write lands any more: the group goes before the supervisor does.
                self.end_group(process.pid, process)
                raise
            except HUB_FAULTS as fault:
                self.fault_seen(fault)
                self.follow_build(fault)  # a build the hub refuses: this image cannot beat, so replace it
            if time.monotonic() >= deadline:
                if not self.end_group(process.pid, process):
                    raise Survivor(f"process group {process.pid} ({name}) still had a process after SIGKILL")
                raise TimedOut
        if self.last is not None:
            self.last["exit"] = code
        if not self.end_group(process.pid, process):
            raise Survivor(f"process group {process.pid} ({name}) still had a process after SIGKILL")
        return code

    def beat(self, process: Any) -> None:
        """Beat when one is due; stop the child's group at a lost run or a requested cancel."""
        if time.monotonic() - self.last_beat < self.beat_seconds:
            return
        self.last_beat = time.monotonic()
        try:
            beaten = build.beat(self.db, self.ident)
        except sqlite3.OperationalError as error:
            if "locked" not in str(error) and "busy" not in str(error):
                raise
            # A lock past every retry skips this beat: the next comes in `beat_seconds`, the reap waits
            # `build.STALE_SECONDS`. Raised, it killed the supervisor beside a live child (pack sd:6741).
            return
        if not beaten:
            raise Lost
        self.hub_down, self.down_since = False, None
        row = self.fresh()
        if row["cancel_requested"] and row["step"] in build.CANCELLABLE:
            if not self.end_group(process.pid, process):
                raise Survivor(f"process group {process.pid} still had a process after SIGKILL at a cancel")
            raise Cancelled

    def watch_session(self) -> None:
        """Write the builder's session id as soon as its `init` line names it, so the room counts it once."""
        if self.fresh()["session_id"] or not self.log.exists():
            return
        with open(self.log, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and record.get("type") == "system" and record.get("subtype") == "init":
                    if record.get("session_id") and not build.write(self.db, self.ident,
                                                                    session_id=record["session_id"]):
                        raise Lost
                    return

    def end_group(self, pgid: int, process: Any = None) -> bool:
        """TERM the group and the groups below it, `grace` seconds, then SIGKILL; True once ESRCH answers on each.

        The groups below are read live before each signal (`build.descendant_groups`), so each is one this
        run's processes started; `ours` adds a group the child started that outlived its parent. A `ps` that
        did not answer adds none: the groups known are signalled, and their ESRCH is True, as
        `build.kill_group` reads it. An unread `ps` once set a flag no later read cleared, so a clean
        managed run ended as a survivor (review of b34af431e).
        The leader is reaped as it dies (`process.poll`): a zombie leader is
        still a member of its group, and would read as a survivor.
        """
        groups = {pgid}

        def widen() -> None:
            groups.update(build.descendant_groups(pgid) or ())
            groups.update(group for group, start in (self.groups or {}).items() if self.ours(group, start))

        def gone() -> bool:
            ended = all(self.probe.group(group) is False for group in groups)
            if process is not None:
                process.poll()  # after the read: a leader that died before it reads gone, and is ours to reap
            return ended

        for sent, wait in ((signal.SIGTERM, self.grace), (signal.SIGKILL, 5.0)):
            widen()
            if gone():
                return True
            for group in sorted(groups):
                try:
                    os.killpg(group, sent)
                except OSError:
                    pass  # ESRCH: gone; EPERM may be a group of zombies only (sd:6406): `gone` decides
            stop = time.monotonic() + wait
            while time.monotonic() < stop:
                if gone():
                    return True
                time.sleep(0.05)
        return gone()

    def ours(self, group: int, start: str) -> bool:
        """Whether a group the child started, read with its leader's `start`, is still that group.

        It must have a live member (EPERM is another user's group: never one this run started), and a leader
        that started at `start`, or none: a pid is not reused while a group of that number has a member. So a
        number a reused pid holds now is never signalled (review of pack sd:7868).
        """
        if self.probe.group(group) is not True:
            return False
        leader = self.probe.alive(group)
        if leader is False:
            return True
        if leader is not True or not start:
            return False
        began = self.probe.started(group)
        # A leader reaped between the two reads answers no start and reads gone at a second look: the group still
        # has a member, so it is the one recorded (a gate flake left a check's `sleep` beside the retry).
        return began == start or (began is None and self.probe.alive(group) is False)


class DraftSupervisor(Supervisor):
    """One draft run's supervisor (pack sd:6361): `drafting`, then `draft.write` or `draft.end`.

    It shares the build supervisor's child, beat and group handling: the
    child's group is recorded before it runs, a lost run ends it, and the
    `timeout` (`draft.BUDGET_MINUTES`) ends a hung one, which the reap
    retries once. The child holds `draft.TOOLS` only, in `dontAsk` mode and
    with no MCP server, so its one way to the database is its reply.
    """

    def __init__(self, connection, ident: str, *, tools: Tools, log_root: Path, environ: dict | None = None,
                 beat_seconds: float = BEAT_SECONDS, timeout: float = draft.BUDGET_MINUTES * 60,
                 grace: float = GRACE_SECONDS, probe=Probe, settle_seconds: float = build.STALE_SECONDS):
        self.db, self.ident, self.tools, self.probe = Patient(connection), ident, tools, probe
        self.beat_seconds, self.timeout, self.grace = beat_seconds, timeout, grace
        self.row = build.run(self.db, ident)
        self.log_root, self.logs = log_root, log_dir(log_root, self.row["repo"])
        self.repo = self.work = paths.expand(self.row["repo"])
        self.log = self.logs / f"{ident}.jsonl"
        self.item = self.db.execute("SELECT item FROM build WHERE id = ?",
                                       (self.row["build"],)).fetchone()["item"]
        self.last_beat = 0.0
        self.env = _environ(environ, ident)
        self.own_env = dict(self.env)  # what each spawn's `threads` caps from
        self.reviewed: str | None = None
        self.take_resume(settle_seconds)

    def walk(self) -> dict:
        return self.drafting()

    def ended(self) -> dict:
        try:
            return self.walked()
        except (Lost, Cancelled):
            return {"run": self.ident, "outcome": None, "why": "the run ended or moved under this supervisor"}
        except TimedOut:
            return self.finish("timed_out", f"the draft ran past {self.timeout:g} s; its group was ended")
        except Survivor as survivor:
            return self.finish("blocked", str(survivor))

    def finish(self, outcome: str, detail: str, *, question: str | None = None) -> dict:
        self.ending = (outcome, detail, question)
        ended = draft.end(self.db, self.ident, outcome, detail)
        return ended or {"run": self.ident, "outcome": None, "why": "the run ended or moved before its last write"}

    def argv(self) -> list[str]:
        title, body = draft.item_text(self.db, self.item)
        prompt = (DESIGN if draft.is_design(self.db, self.item) else DRAFT).format(item=self.item, repo=self.row["repo"], title=title, body=body.strip() or "(no body)",
                              questions=draft.QUESTIONS_MAX)
        return [*self.tools.claude, "-p", prompt, "--output-format", "stream-json", "--verbose",
                "--tools", *draft.TOOLS, "--permission-mode", "dontAsk", "--strict-mcp-config",
                "--max-turns", str(draft.MAX_TURNS), "--model", self.row["model"] or build.OPUS]

    def drafting(self) -> dict:
        if not build.write(self.db, self.ident, step="drafting", heartbeat_at=now(),
                           log_path=str(self.log)):
            raise Lost
        self.last_beat = time.monotonic()
        offset = self.start_offset(None)
        self.child(self.argv(), cwd=self.repo, name="claude", out=self.log, session=True, offset=offset)
        with open(self.log, "rb") as handle:
            handle.seek(offset)
            lines = handle.read().decode("utf-8", "replace").splitlines()
        verdict = judge(lines, session=self.fresh()["session_id"])
        final = verdict.get("final")
        if final is not None:
            fields: dict[str, Any] = {"final": json.dumps(final, sort_keys=True)[:65536]}
            if verdict.get("session_id"):
                fields["session_id"] = verdict["session_id"]
            if not build.write(self.db, self.ident, **fields):
                raise Lost
            self.once("cost", lambda: self.cost(final))
        if verdict["state"] == "rate_limited":  # queued again, and this host held (sd:9938)
            return self.finish(build.RATE_LIMITED, f"{verdict['why']}; nothing was written; log {self.log}")
        if (verdict["state"] == "denied" and set(verdict["tools"]) <= set(draft.TOOLS) and isinstance(final, dict)
                and final.get("subtype") == "success" and final.get("is_error") is False):
            verdict["state"] = "pass"  # the child holds read tools only: a refused read voids no reply (sd:12173)
        if verdict["state"] != "pass":
            # A turn limit is no loss here: a fresh run has no session to resume, so it blocks as any other end.
            return self.finish("blocked", f"{verdict['why']}; nothing was written; log {self.log}")
        parsed = draft.parse(final.get("result") if isinstance(final, dict) else None)
        if parsed is None:
            return self.finish("blocked", f"the reply has no `## Spec`, or a question short of two Option: "
                                          f"lines or of a recommended one; nothing was written; log {self.log}")
        try:
            if not draft.write(self.db, self.ident, *parsed):
                raise Lost
        except draft.Moved as moved:
            return self.finish("blocked", f"{moved}; log {self.log}")
        return {"run": self.ident, "outcome": "done", "questions": len(parsed[1])}
