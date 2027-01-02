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

The builder is judged by its result line, never its exit code (probe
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
constants, prompts and helpers, `build_run_judge` the judging, `build_run_dispatch` the tick,
and `build_run_build`, `build_run_review`, `build_run_fix` and `build_run_lane` hold
`Supervisor`'s steps as the mixins it inherits. This module keeps the supervisors' walk and
imports, by name, only what they and callers outside the family read; a sibling never
imports it.
"""

from __future__ import annotations

import json
import math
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

from . import build, draft, paths, remote, repos
from .build import Probe
from .build_run_base import (
    ALLOWED,
    BEAT_SECONDS,
    CHILD_MARKS,
    DESIGN,
    DRAFT,
    EFFORT,
    GATE,
    GRACE_SECONDS,
    HUB_FAULTS,
    MAX_TURNS,
    MECHANICAL_EFFORT,
    PRECEDES,
    PROVIDER,
    TIDIED,
    TIDY,
    TIDY_CHECKED,
    TIDY_LINES,
    TIMEOUT_SECONDS,
    UNCHANGED,
    Adopted,
    Cancelled,
    Lost,
    Survivor,
    TimedOut,
    Tools,
    exec_in_place,
)
from .build_run_base import BRIEF as BRIEF
from .build_run_base import CONFLICT_FIX as CONFLICT_FIX
from .build_run_base import CONFLICT_FIXES as CONFLICT_FIXES
from .build_run_base import CUT as CUT
from .build_run_base import ENQUEUE_TRIES as ENQUEUE_TRIES
from .build_run_base import ESCALATE_AFTER as ESCALATE_AFTER
from .build_run_base import EVIDENCE_MAX as EVIDENCE_MAX
from .build_run_base import FIX as FIX
from .build_run_base import GATE_NOT_STARTED as GATE_NOT_STARTED
from .build_run_base import HELD_NOTES as HELD_NOTES
from .build_run_base import ITEM_ROUNDS as ITEM_ROUNDS
from .build_run_base import PRECHECK_FIX as PRECHECK_FIX
from .build_run_base import RATE_LIMIT_WAITS as RATE_LIMIT_WAITS
from .build_run_base import REASON_MAX as REASON_MAX
from .build_run_base import REVIEW_ROUNDS as REVIEW_ROUNDS
from .build_run_base import ROUND_HEAD as ROUND_HEAD
from .build_run_base import RULED as RULED
from .build_run_base import STRONGEST as STRONGEST
from .build_run_base import _busy_refusal as _busy_refusal
from .build_run_base import failure_table as failure_table
from .build_run_base import start_again as start_again
from .build_run_build import BuildSteps
from .build_run_dispatch import HEARTBEAT as HEARTBEAT
from .build_run_dispatch import (
    RESUME_ENV,
    SandboxUnread,
    _environ,
    _lead_item,
    _ship_body,
    builder_caches,
    builder_environment,
    log_dir,
    resume_state,
    sandbox_argv,
    sandbox_down,
    target_kib,
)
from .build_run_dispatch import THREAD_VARIABLES as THREAD_VARIABLES
from .build_run_dispatch import _checks_environ as _checks_environ
from .build_run_dispatch import _gate_slots as _gate_slots
from .build_run_dispatch import _released as _released
from .build_run_dispatch import archive as archive
from .build_run_dispatch import archive_wait as archive_wait
from .build_run_dispatch import dispatch as dispatch
from .build_run_dispatch import lane_entry as lane_entry
from .build_run_dispatch import local_root as local_root
from .build_run_dispatch import pull_state as pull_state
from .build_run_dispatch import resume_root as resume_root
from .build_run_dispatch import settle_pressed as settle_pressed
from .build_run_dispatch import spawn as spawn
from .build_run_dispatch import sweep as sweep
from .build_run_dispatch import thread_cap as thread_cap
from .build_run_dispatch import watch as watch
from .build_run_dispatch import with_refs as with_refs
from .build_run_fix import FixSteps
from .build_run_heart import Heart, diagnose_signals, last_tool_call, process_tree, say
from .build_run_judge import ASIDE as ASIDE
from .build_run_judge import RATE_LIMIT_MARKERS as RATE_LIMIT_MARKERS
from .build_run_judge import READ_SECONDS, Unlisted, Unread, _read, judge, judge_reader
from .build_run_judge import changed_lines as changed_lines
from .build_run_judge import defined_names as defined_names
from .build_run_judge import function_words as function_words
from .build_run_judge import kept_files as kept_files
from .build_run_judge import round_words as round_words
from .build_run_judge import standing_rulings as standing_rulings
from .build_run_judge import unwalked as unwalked
from .build_run_lane import LaneSteps
from .build_run_review import ReviewSteps
from .database import Patient
from .database import transaction as transaction
from .errors import SchemaTooNew as SchemaTooNew
from .registry import read as read_registry
from .writes import add_note, now, policy_base, record_cost

#: A model name a cost row keeps: the vendor's id, `[1m]` suffix included; anything else is not recorded (sd:12593).
MODEL_NAME = re.compile(r"[A-Za-z0-9._:/@\[\]-]{1,200}")
#: The most models one row names; a run that reports more records none.
MODELS_MAX = 8
#: A Claude session id a cost row keeps as its `call_id`.
SESSION_ID = re.compile(r"[A-Za-z0-9-]{1,200}")
#: Between the names of a run that used several: no model id holds it, so the row reads back unambiguously.
MIXED = " + "
#: How `unfinished` names a worktree the builder left dirty, its path and ` dirty` next.
DIRTY = "the builder left worktree "


def reported_model(final: dict) -> str | None:
    """The model a `claude -p` result reports in `modelUsage`; several, sorted and joined by `MIXED` (sd:12593).

    A row holds the run's one cost, so a run that used several models names them all and is never charged to one
    (review of sd:12593). None for a result with no `modelUsage`, an empty one, more than `MODELS_MAX` models, or
    any name that is not a model id: a row never guesses from the model the run was asked for, nor drops a name.
    """
    usage = final.get("modelUsage")
    if not isinstance(usage, dict) or not 1 <= len(usage) <= MODELS_MAX:
        return None
    names = list(usage)
    if not all(isinstance(name, str) and MODEL_NAME.fullmatch(name) for name in names):
        return None
    return MIXED.join(sorted(names))


def _amount(value, kind) -> float | int | None:
    """`value` when a result's number is one: finite, not negative and no `bool`; else None, unknown and never 0."""
    try:
        sound = isinstance(value, kind) and not isinstance(value, bool) and value >= 0 and math.isfinite(value)
    except OverflowError:
        sound = False
    return value if sound else None


def record_claude(connection, final: dict, **row) -> None:
    """One `run` cost row from a `claude -p` result: its tokens, model and dollars, on the claude entry's bill.

    `row` says whose run it is: a builder's build and pass, or a plugin (sd:15847). `total_cost_usd` is the running
    total of a resumed session, so the row holds what it grew by since the session's earlier rows (sd:16668)."""
    usage = final.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    usd = _amount(final.get("total_cost_usd"), (int, float))
    session = final.get("session_id")
    session = session if isinstance(session, str) and SESSION_ID.fullmatch(session) else None
    if usd is not None and session is not None:
        charged = connection.execute("SELECT COALESCE(SUM(usd), 0.0) FROM cost WHERE call_id = ?", (session,)).fetchone()[0]
        # A total under what is charged is no running total but the call's own; the margin is the sum's rounding.
        usd = max(usd - charged, 0.0) if usd > charged - 1e-6 else usd
    row = dict(source="run", call_id=session, tokens_in=_amount(usage.get("input_tokens"), int),
               tokens_out=_amount(usage.get("output_tokens"), int),
               usd=None if usd is None else float(usd), model=reported_model(final), **row)
    provider, bill = claude_entry(connection)
    try:
        record_cost(connection, provider=provider, bill=bill, **row)
    except sqlite3.IntegrityError:  # a row `claude_entry` read is gone: the cost outranks its attribution
        record_cost(connection, **row)


def claude_entry(connection) -> tuple[str | None, str | None]:
    """The provider and bill a `claude -p` row names: the registry's `claude` entry (sd:10400).

    No registry, one that does not read, no `claude` entry or no row to name stays unknown, (None, None): a
    missing bill is not guessed, and the cost row is still written.
    """
    try:
        entry = read_registry(connection=connection).providers.get(PROVIDER)
        if entry is None:
            return None, None
        named = {table: connection.execute(f"SELECT 1 FROM {table} WHERE name = ?", (name,)).fetchone() is not None
                 for table, name in (("provider", PROVIDER), ("bill", entry.bill))}
    except Exception:  # noqa: BLE001 - the lookup is optional: a file `registry.parse` meets with a
        return None, None  # `UnicodeDecodeError` or a `TypeError` must not end a run before its result
    return (PROVIDER if named["provider"] else None), (entry.bill if named["bill"] else None)


class Supervisor(BuildSteps, ReviewSteps, FixSteps, LaneSteps):
    """One run's supervisor: `run()` walks its steps and returns how it ended."""

    #: While a child that asked for it runs, the groups its descendants started, apart from its own (`sd gate
    #: run` starts its command in a new group), each with its leader's start: `end_group` ends one that
    #: outlived its parent only while it is still that group. None for every other child.
    groups: dict[int, str] | None = None
    #: The heartbeat thread while `run()` walks, when the supervisor was given a `connect` (pack sd:13599).
    heart: Heart | None = None
    connect: Callable[[], Any] | None = None

    def __init__(self, connection, ident: str, *, tools: Tools, log_root: Path,
                 cited: Callable[..., Collection[int] | None], environ: dict | None = None,
                 beat_seconds: float = BEAT_SECONDS, timeout: float | None = None, grace: float = GRACE_SECONDS,
                 probe=Probe, checked: Callable[[Path, str, str, str, str], list[str]] | None = None,
                 checks: Callable[[Path], list[list[str]]] | None = None,
                 settle_seconds: float = build.STALE_SECONDS, connect: Callable[[], Any] | None = None):
        """`cited(worktree, base, head, body)` is the items the lane reads the branch as delivering, None when unread:
        the lane's own reader, which lives beside it in `bin/`; with `refs=True`, those it only refers to. `checked(worktree, base, head, title, body)` is
        what enqueue and its push would refuse, the line check and the leak guard (pack sd:6926); None checks
        nothing. `checks(worktree)` is the argv of each check an unmanaged repository's run runs after a clean
        review, as `sd-check` detects them, or ValueError when they do not read (pack sd:7868); None runs none.
        `connect()` opens the heartbeat thread's own connection (`Heart`, pack sd:13599); None starts no thread."""
        self.db: Any = Patient(connection)  # duck-types the connection the writes are annotated with
        self.ident, self.tools, self.probe, self.cited, self.checked = ident, tools, probe, cited, checked
        self.connect = connect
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
        # `stacked`'s read of the open pull requests and the bases it fetched, once a run (sd:14233).
        self.open_pulls: list[dict] | None = None
        self.stack_fetched: set[str] = set()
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
        self.was_clean = False  # whether the worktree held no change before the last builder child (`left_over`)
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
        """Walk the run, with its signals named and its heartbeat thread beating (pack sd:13599); how it ended.

        Each exit says why on stderr, the run's `<run>.supervisor.log`: a return, an exception, or (in
        `diagnose_signals`) a signal, so a run the reap finds lost names what stopped its supervisor.
        """
        undo = diagnose_signals(self.describe)
        result: dict | None = None
        try:
            result = self.registered()
            return result
        except BaseException as error:
            say(f"{self.describe()} exits on {type(error).__name__}: {error}")
            raise
        finally:
            if self.heart is not None:
                self.heart.stop()
                self.heart = None
            undo()
            if result is not None:
                say(f"{self.describe()} exits: {json.dumps(result, ensure_ascii=False, default=repr)[:500]}")

    def describe(self) -> str:
        """The supervisor and the child it holds, from memory only: a signal handler may not read the hub."""
        try:
            last = self.last
            child = (f", child {last['name']} group {last['pid']}" + (" running" if last.get("exit") is None else
                                                                      f" exited {last['exit']}")) if last else ""
        except Exception:  # noqa: BLE001 - an odd resumed child names no child, and the exit line still comes
            child = ""
        return f"build run {self.ident} supervisor pid {os.getpid()}{child}"

    def registered(self) -> dict:
        pid = os.getpid()
        if not self.resumed:
            if not build.register(self.db, self.ident, pid=pid, pgid=os.getpgrp(), start=self.probe.started(pid)):
                return {"run": self.ident, "outcome": None, "why": "another supervisor holds the run, or it ended"}
            self.last_beat = time.monotonic()
        self.logs.mkdir(parents=True, exist_ok=True)
        if self.connect is not None:
            self.heart = Heart(self.connect, self.ident, beat_seconds=self.beat_seconds, probe=self.probe)
            self.heart.start()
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
        except TimedOut as timed:
            return self.finish("timed_out", f"a child ran past {self.timeout:g} s; its group was ended{timed}")
        except Survivor as survivor:
            return self.finish("blocked", str(survivor))
        except Unread as unread:
            # An unknown result: no write, so the reap finds the run lost and retries it once.
            return {"run": self.ident, "outcome": None, "why": str(unread)}

    def walked(self) -> dict:
        """The child an earlier image kept, an end waiting to be written, then the walk."""
        self.adopt()
        if self.ending is not None:
            outcome, detail, question, *empty = self.ending
            return self.finish(outcome, detail, question=question, empty=empty[0] if empty else None)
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
        elif step == "fixing" and (self.fresh()["start_step"] == "fixing" or
                                   f"round:{(self.last or {}).get('pid')}" in {*self.marks, *self.unknown}):
            # A claim after a usage limit in a fix (`build.claim`): the fix runs again on the round's blockers,
            # its round already counted (review of build/sd-1557). A walk again after a hub fault keeps the ones
            # it read: blockers already held are no sign the fix ran (review of build/sd-1557). Nor does it go back to
            # the review whose round it counted, its answer lost or not: a stop at `reviewing` would charge the round
            # again at Resume (sd:16563).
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

    def finish(self, outcome: str, detail: str, *, question: str | None = None,
               empty: list[tuple[int, str]] | None = None) -> dict:
        self.ending = (outcome, detail, question, empty)  # kept: a hub fault here must not lose how the run ended
        if outcome in ("blocked", "done"):
            self.note_target()
        if tip := repos.branch_tip(self.row["repo"], self.row["branch"]):  # what it built, once its branch is gone (sd:16624)
            build.write(self.db, self.ident, authored_head=tip)
        skipped = self.skipped() if outcome == "blocked" else []
        ended = build.end(self.db, self.ident, outcome, detail, question=question, skipped=skipped,
                          empty=empty)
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
            referred = self.referred(head)
        except (Unread, OSError, ValueError):  # an unread body is unknown, not empty
            return []
        if not cited or not any(item in cited for item in members) or self.uncited(head, members):
            return []
        return [item for item in members if item not in cited and item not in referred]

    def referred(self, head: str) -> set[int]:
        """The items the commits `head` adds only refer to, read as the lane reads them (`cited`): each member no
        `Closes:` cites has a slice on the branch (sd:16349). A reverted commit names none; `Unread` when unread."""
        named = self.cited(self.work, self.base(), head, "", refs=True)
        if named is None:
            raise Unread(f"the commits {head[:12]} adds were not read")
        return self.sliceable(named)

    def sliceable(self, named: Collection[int]) -> set[int]:
        """Of `named`, the items a `Refs:` trailer lands a slice of: no design, which ships whole, and none in an
        unmanaged repository, whose owners merge the pull request (sd:16349)."""
        return set() if build.unmanaged(self.db, self.row["repo"]) else set(named) - build.aboard(self.db, named)

    def uncited(self, head: str, members: list[int]) -> bool:
        """Whether a commit `head` adds, merges aside, cites no member and names no slice of one (`sliceable`): it
        may hold a skipped member's unfinished work, and Retry rebuilds only the members still blocked, so none is
        skipped (review of sd:11248). True when the commits do not read: the block then holds every member."""
        try:
            commits = self.commits(f"{self.base()}..{head}")
        except Unread:
            return True
        ship = _ship_body()
        return any(not (set(ship.cited_ids("", [commit])) | self.sliceable(ship.trailer_refs([commit]))) & set(members)
                   for commit in commits)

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

    def claude(self, prompt: str, *, session: str | None, then: str, role: str,
               model: str | None = None, fallback: str | None = None) -> str | dict:
        """One builder call and where the walk goes next. A usage limit on a call that ran on another model than
        `fallback` runs that call once more on `fallback` (operator 2026-12-17, sd:14590): Fable's allowance
        can run out on every account while Opus still answers."""
        # Only an escalated fix names a `model`.
        small = model is None and build.mechanical(self.db, [self.lead, *self.others])
        argv = [*self.tools.claude, "-p", prompt, "--output-format", "stream-json", "--verbose",
                "--allowedTools", *ALLOWED, "--permission-mode", "auto", "--max-turns", str(MAX_TURNS),
                # No connected service: the shell sandbox does not cover a Slack, mail or Jira tool (sd:16871).
                "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
                "--model", model or self.row["model"] or build.OPUS,
                "--effort", MECHANICAL_EFFORT if small else EFFORT]
        if session:
            argv += ["--resume", session]
        try:
            argv += [] if self.will_replay("claude", role) else sandbox_argv(self.env, self.row["repo"])
        except SandboxUnread as unread:
            return self.finish("blocked", str(unread))
        # Read again at each spawn: the load moves over a run. Only the builder's child gets the cap: in
        # `self.env` it reached the gate this supervisor runs, which split no module under load (sd:11403).
        # Only that child gets the short list too: the gate, the review and the lane need the keys (sd:15148).
        env = {**builder_environment(self.env), **self.threads()}
        offset = self.start_offset(role)
        before = self.read_head()
        # The tidy round names only what this child left (review of sd:15443), so it needs a clean start. A
        # replayed child already ran, so its start is unknown, and no tidy round runs.
        self.was_clean = not self.will_replay("claude", role) and self.clean()
        try:
            self.child(argv, cwd=self.work, name="claude", out=self.log, session=session is None, offset=offset,
                       role=role, env=env)
        finally:
            # What stays, here or after a killed supervisor, the system's own cleaning of the temp folder removes.
            shutil.rmtree(builder_caches(self.env), ignore_errors=True)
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
                denied = f"\nDenied on the way: {verdict['calls']}"[:2000] if verdict.get("calls") else ""
                self.once("report", lambda: add_note(self.db, self.lead, "comment",
                                                     f"Build run {self.ident} report:\n{final['result'][:8000]}"
                                                     f"{denied}"))
            problem = self.unfinished()
            left = self.left_over()
            head = self.read_head()
            if (problem.startswith(DIRTY) and left and head and self.all_cited()
                    and not any(mark.startswith(TIDIED) for mark in self.marks)):
                # sd:15443: one round on the builder's own session commits or cleans what it left, rather
                # than blocking the bundle; marked first, so a replay of that round runs no third.
                self.marks.add(f"{TIDIED}{head}")
                more = [f"... and {len(left) - TIDY_LINES} more"] if len(left) > TIDY_LINES else []
                brief = TIDY.format(worktree=self.work, status="\n".join(left[:TIDY_LINES] + more))
                return self.claude(brief, session=session or self.fresh()["session_id"], then=then,
                                   role=role, model=model, fallback=fallback)
            problem = problem or self.tidy_closed()
            if problem.startswith("the builder left no commit") and (ending := self.no_commit(final)):
                return self.finish("done", ending[0], empty=ending[1])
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
            # The call the answering child got, not this one's arguments: a replay answers from the held
            # record, and `walk` reaches it through a `fix` that rebuilds a plain brief (a replayed child reads
            # none). So the record names the model, which may be the fallback's own, not run a third time,
            # and the brief the fallback is given: the refused call's.
            ran = (self.last or {}).get("argv") or argv
            ran_on, asked = ran[ran.index("--model") + 1], ran[ran.index("-p") + 1]
            if fallback is not None and ran_on != fallback:
                self.note(self.lead, f"Build run {self.ident}: fix round ran on {fallback}: {ran_on}'s allowance "
                                     f"is used up ({role})")
                # A brief that names the rulings file asked for it, and what the refused call wrote there is
                # not the fallback's: `fix` deletes an earlier child's before a ruling round's child, as here.
                if f"`{self.rulings}`" in asked:
                    self.rulings.unlink(missing_ok=True)
                return self.claude(asked, session=session, then=then, role=role, model=fallback)
            return self.finish(build.RATE_LIMITED, f"{verdict['why']}; log {self.log}")
        return self.finish("blocked", f"{verdict['why']}{sandbox_down(self.out('claude.err'))}; log {self.log}")

    def no_commit(self, final: object) -> tuple[str, list[tuple[int, str]]] | None:
        """How a run that left no commit on purpose ends (sd:16345): its detail, and each item the report says
        needs no change with the reason. An item whose question waits on the operator needs an answer, whatever
        the report says of it (sd:9219). None when an item has neither: the builder just left no commit."""
        report = final.get("result") if isinstance(final, dict) else None
        said = {int(item): reason.strip()[:REASON_MAX]
                for item, reason in UNCHANGED.findall(report if isinstance(report, str) else "")}
        items = sorted([self.lead, *self.others])
        asked = [item for item in items
                 if build.open_question(self.db, [item], self.row["asked_since"], pending=True)]
        # Only a task ends by itself: a report item's end is the operator's, and a design is read first.
        tasks = {row["id"] for row in self.db.execute(
            f"SELECT id FROM item WHERE kind = 'task' AND id IN ({', '.join('?' for _ in items)})", items)}
        tasks -= build.aboard(self.db, items)
        unchanged = [(item, said[item]) for item in items if item not in asked and item in said and item in tasks]
        if len(asked) + len(unchanged) < len(items):
            return None
        parts = [f"{build.NO_CHANGE}sd:{item} - {reason}" for item, reason in unchanged]
        if asked:
            parts.append(f"{build.NEEDS_ANSWER}{', '.join(f'sd:{item}' for item in asked)}")
        return "; ".join(parts), unchanged

    def losses(self) -> int:
        """The losses earlier runs of this bundle had at this run's step: `_settle` retries while under `RETRIES`."""
        marks = ", ".join("?" for _ in build.LOSSES)
        return self.db.execute(f"SELECT COUNT(*) FROM runner_run WHERE build = ? AND step IS ? AND id != ? "
                               f"AND outcome IN ({marks})",
                               (self.row["build"], self.fresh()["step"], self.ident, *build.LOSSES)).fetchone()[0]

    def cost(self, final: dict) -> None:
        record_claude(self.db, final, role="author", repo=self.row["repo"], build=self.row["build"],
                      pass_=self.ident, owner_pid=os.getpid())

    def unfinished(self) -> str:
        """Why a passing builder's worktree is not done: dirty, or no commit ahead of the base; empty when done."""
        try:
            if _read([*self.tools.git, "-C", str(self.work), "status", "--porcelain"], env=self.env).strip():
                return f"{DIRTY}{self.work} dirty"
            try:
                base = self.base()
            except Unlisted:  # a wrong yes on a stacked branch ends at the review, which reads the base again
                base = self.default_base()
            ahead = _read([*self.tools.git, "-C", str(self.work), "rev-list", "--count", f"{base}..HEAD"], env=self.env)
        except Unread as unread:
            return f"the worktree was not read: {unread}"
        return "" if ahead.strip().isdigit() and int(ahead) > 0 else f"the builder left no commit on {self.row['branch']}"

    def clean(self) -> bool:
        """Whether the worktree holds no change, untracked or ignored file (`kept_files`); False when unread."""
        try:
            return not kept_files(self.tools.git, str(self.work), env=self.env)
        except Unread:
            return False

    def left_over(self) -> list[str]:
        """The status lines the last builder child left; none when the worktree was not clean before it, or
        either read failed. No line tells an older edit from the builder's: staging, a rename or a forced add
        gives an old file a new one, and the tidy round may delete what it names (sd:15464)."""
        try:
            return _read([*self.tools.git, "-C", str(self.work), "status", "--porcelain"],
                         env=self.env).splitlines() if self.was_clean else []
        except Unread:
            return []

    def all_cited(self) -> bool:
        """Whether a commit cites each member of the bundle: else what is left may be a skipped member's unfinished
        edits, which a tidy commit would ship under another's trailer (sd:15465). False when the commits do not read."""
        try:
            cited = _ship_body().cited_ids("", self.commits(f"{self.base()}..HEAD"))
        except Unread:
            return False
        return {self.lead, *self.others} <= set(cited)

    def tidy_closed(self) -> str:
        """Why the tidy round's commits may not ship: they close an item no commit before them closed (review of
        sd:15443), so one outside the bundle (`all_cited`); "" otherwise or with no tidy round.
        Asked once, at the tidy round's own pass: a later round's commits, a fix's or a merge of main's, are not
        the tidy round's (round 2 review)."""
        start = next((mark[len(TIDIED):] for mark in self.marks if mark.startswith(TIDIED)), "")
        if not start or TIDY_CHECKED in self.marks:
            return ""
        self.marks.add(TIDY_CHECKED)
        ship = _ship_body()
        try:
            before, after = self.commits(f"{self.base()}..{start}"), self.commits(f"{start}..HEAD")
        except Unread as unread:
            return f"the tidy round's commits were not read: {unread}"
        new = sorted(set(ship.cited_ids("", after)) - set(ship.cited_ids("", before)))
        return (f"the tidy round closed {', '.join(f'sd:{item}' for item in new)}, which no commit before it "
                f"closed" if new else "")

    def commits(self, span: str, path: str = "") -> list[tuple[str, ...]]:
        """`(sha, message)` of each commit in `span`, merges aside, as the lane reads citations; those on `path`
        alone when given; raises `Unread`."""
        raw = _read([*self.tools.git, "-C", str(self.work), "log", "--no-merges", "--format=%H%x1f%B%x1e", span,
                     *(["--", f":(top,literal){path}"] if path else [])],
                    env=self.env)
        return [tuple(entry.strip("\n").split("\x1f", 1)) for entry in raw.split("\x1e") if "\x1f" in entry]

    def base(self) -> str:
        """`origin/<branch>` the review, checks and brief measure the branch from: a stacked pull request's base
        (`stacked`, sd:14233), else `default_base`."""
        stacked = self.stacked()
        return f"origin/{stacked[0]}" if stacked else self.default_base()

    def stacked(self) -> tuple[str, str] | None:
        """sd:14233: `(base, url)` of the nearest open pull request whose head this branch holds, when it
        targets a branch other than `default_base`: a builder reset the branch onto a stacked pull request.
        A nearer one into the default base outranks an older stacked one; a tie stays stacked (sd:15109). None
        before the worktree exists, off GitHub, when no origin branch but the default base is under the head
        (no gh call then), or when no such pull request is open. A head the default base holds too is no
        stack. A failed read raises `Unread` (`Unlisted` for the pull requests), never a guessed base; the base is
        fetched once found.
        """
        if not (self.work / ".git").exists():  # a folder git has not made a worktree yet holds no refs to read
            return None
        default = self.default_base()
        # Local refs first: with no origin branch under the head that the default base lacks (the run's own
        # branch aside) nothing stacks, and a GitHub outage must not stop the build.
        under = _read([*self.tools.git, "-C", str(self.work), "for-each-ref", "--format=%(refname)", "--merged",
                       "HEAD", "--no-merged", default, "refs/remotes/origin/"], env=self.env).split()
        if not [ref for ref in under if ref != f"refs/remotes/origin/{self.row['branch']}"]:
            return None
        if self.open_pulls is None:
            repository = self.github()
            # shortcut: the first 100 open pull requests only; page when a repository keeps more open.
            try:
                rows = json.loads(_read([*self.tools.gh, "pr", "list", "--repo", repository, "--state", "open", "--json",
                                         "url,baseRefName,headRefOid", "--limit", "100"], env=self.env)
                                  if repository else "[]")
            except (Unread, ValueError) as error:  # no answer, or one that is no JSON
                raise Unlisted(f"gh pr list was not read: {error}") from None
            if not isinstance(rows, list) or not all(
                    isinstance(row, dict) and all(isinstance(row.get(key), str) and row[key]
                                                  for key in ("url", "baseRefName", "headRefOid")) for row in rows):
                raise Unlisted("gh pr list gave no pull requests with a url, base and head")
            self.open_pulls = rows
        def holds(row: dict) -> bool:
            return self.ancestor(row["headRefOid"], "HEAD") and not self.ancestor(row["headRefOid"], default)
        held = [row for row in self.open_pulls if f"origin/{row['baseRefName']}" != default and holds(row)]
        if not held:  # the pull requests into the default base are read only to outrank a stack (sd:15109)
            return None
        held += [row for row in self.open_pulls if f"origin/{row['baseRefName']}" == default and holds(row)]
        nearest = min(held, key=lambda row: int(_read([*self.tools.git, "-C", str(self.work), "rev-list", "--count",
                                                       f"{row['headRefOid']}..HEAD"], env=self.env)))
        base = nearest["baseRefName"]
        if f"origin/{base}" == default:
            return None
        if base not in self.stack_fetched:
            _read([*self.tools.git, "-C", str(self.work), "check-ref-format", "--branch", base], env=self.env)
            _read([*self.tools.git, "-C", str(self.work), "fetch", "-q", "--no-tags", "origin",
                   f"+refs/heads/{base}:refs/remotes/origin/{base}"], env=self.env)
            self.stack_fetched.add(base)
        return base, nearest["url"]

    def ancestor(self, commit: str, of: str) -> bool:
        """Whether `commit` is in `of`'s history; a commit the worktree does not hold is not."""
        try:
            done = subprocess.run([*self.tools.git, "-C", str(self.work), "merge-base", "--is-ancestor", commit, of],
                                  capture_output=True, text=True, timeout=READ_SECONDS, check=False,
                                  stdin=subprocess.DEVNULL, env=self.env)
        except (OSError, subprocess.SubprocessError) as error:
            raise Unread(f"git merge-base gave no answer: {error}") from None
        return done.returncode == 0

    def default_base(self) -> str:
        """`origin/<branch>` the build starts from and the lane merges into: the row's `policy.base`,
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
              descendants: bool = False, offset: int = 0, role: str | None = None, env: dict | None = None,
              timeout: float | None = None) -> int:
        """Run one child in its own process group, recorded before it runs; its exit code. `timeout` replaces the run's.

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
        return self.waited(process, name, session=session,
                           deadline=time.monotonic() + (self.timeout if timeout is None else timeout))

    def waited(self, process, name: str, *, session: bool, deadline: float) -> int:
        """Wait out one recorded child, beating; its exit code once its group is gone.

        A hub fault leaves the child running: the beat is skipped, as at a held lock, and the next one tries
        again (pack sd:8182). One beat landing clears the outage and reads the run again.
        """
        self.deadline = deadline
        if self.heart is not None:
            self.heart.watch(process.pid, deadline)
        try:
            return self.waited_out(process, name, session=session, deadline=deadline)
        finally:
            if self.heart is not None:
                self.heart.unwatch()

    def waited_out(self, process, name: str, *, session: bool, deadline: float) -> int:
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
                seen = self.seen_at_timeout(process.pid, name)  # before the kill: after it nothing is left to read
                if not self.end_group(process.pid, process):
                    raise Survivor(f"process group {process.pid} ({name}) still had a process after SIGKILL")
                raise TimedOut(seen)
        if self.last is not None:
            self.last["exit"] = code
        if not self.end_group(process.pid, process):
            raise Survivor(f"process group {process.pid} ({name}) still had a process after SIGKILL")
        return code

    def seen_at_timeout(self, pgid: int, name: str) -> str:
        """What a timed-out child left running, and a claude child's last tool call (ruling #125401 on pack
        sd:13599): the run's detail keeps it, as the group is ended next. Nothing read is no failure of the run."""
        try:
            groups = {pgid, *(build.descendant_groups(pgid) or ()), *(self.groups or {})}
            call = None
            if name == "claude":
                offset = (self.last or {}).get("offset") or 0
                call = last_tool_call(self.log, offset if isinstance(offset, int) else 0)
            said = f". Last tool call: {call}" if call else (". No tool call in its stream" if name == "claude" else "")
            return f"{said}. Its processes then (pid, parent, group, elapsed, program):\n{process_tree(groups)}"
        except Exception as fault:  # noqa: BLE001 - the kill comes next and must not wait on a diagnostic
            return f". Its diagnostics unread: {type(fault).__name__}"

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
        if row["cancel_requested"] and row["step"] in build.STOPPABLE:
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
                 grace: float = GRACE_SECONDS, probe=Probe, settle_seconds: float = build.STALE_SECONDS,
                 connect: Callable[[], Any] | None = None):
        self.db, self.ident, self.tools, self.probe = Patient(connection), ident, tools, probe
        self.connect = connect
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
        except Lost:
            return {"run": self.ident, "outcome": None, "why": "the run ended or moved under this supervisor"}
        except Cancelled:  # the emergency stop's alone: no draft run takes an operator's cancel (sd:16550)
            return self.finish("cancelled", self.fresh()["cancel_requested"] or "cancelled")
        except TimedOut as timed:
            return self.finish("timed_out", f"the draft ran past {self.timeout:g} s; its group was ended{timed}")
        except Survivor as survivor:
            return self.finish("blocked", str(survivor))

    def finish(self, outcome: str, detail: str, *, question: str | None = None, empty: object = None) -> dict:
        self.ending = (outcome, detail, question)
        ended = draft.end(self.db, self.ident, outcome, detail)
        return ended or {"run": self.ident, "outcome": None, "why": "the run ended or moved before its last write"}

    def argv(self) -> list[str]:
        title, body = draft.item_text(self.db, self.item)
        prompt = (DESIGN if draft.is_design(self.db, self.item) else DRAFT).format(item=self.item, repo=self.row["repo"], title=title, body=body.strip() or "(no body)",
                              questions=draft.QUESTIONS_MAX)
        return self.reader_argv(prompt)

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
        verdict = judge_reader(lines, session=self.fresh()["session_id"])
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
