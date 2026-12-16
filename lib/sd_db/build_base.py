"""The Build core: constants, `BuildRefused`, the host, repository, item and run reads and writes.

Part of `build`, split by verb (pack sd:11310). It also holds each helper more than one verb
reads, such as `riders`, `held_work`, `park` and `unpark`. The sibling modules import from
here; this module imports none of them.
"""

from __future__ import annotations

import json
import re
import time
import uuid
from collections.abc import Collection
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import hub, paths, reads, remote, writes
from .database import served_by, transaction
from .errors import SdDbError
from .needs_sweep import cap_waits, standing_ruling
from .runner import ALONE, IN_SESSION, OWNING
from .schema import renames
from .ship import this_host
from .workflow import item_area, item_blocked_by, item_urgent
from .writes import add_note, cancel_unwanted_blocked, transition
from .writes import now as clock

#: The build scope a Build writes.
SCOPE = "build"
#: The scope of a draft run (`sd_db.draft`): it counts against the machine cap only, as it holds no branch.
DRAFT = "draft"
#: Default caps: code-writing builders per machine, and bundles building per repository at once.
#: One bundle: later items wait and the next bundle takes them; a bundle in the lane frees it.
#: `REPO_CAP` is the default of the machine setting `sd.repo_cap`, and `MACHINE_CAP` of `sd.machine_cap`.
MACHINE_CAP = 6
REPO_CAP = 1
#: Items per bundle, so a bundle fits one 120-minute run: the default of the machine
#: setting `sd.bundle_max`. A run's budget is `BUDGET_MINUTES` per `BUNDLE_MAX` slots
#: of the bundle it claimed, never less (`budget_minutes`).
BUNDLE_MAX = 3
#: Items per bundle while every member reads low risk (`risk`), the default of `sd.bundle_max_low` (sd:11326).
BUNDLE_MAX_LOW = 8
#: The window and the blocking rounds per item above which an area's items read normal risk (sd:11326).
RISK_DAYS = 30
RISK_ROUNDS = 0.5
BUDGET_MINUTES = 120
#: An urgent item (`fields.urgent`, `workflow.item_urgent`) builds beside its repository's bundle, alone or with
#: the queued items of its own area, under the machine cap only; every other item keeps one bundle per repository.
#: Priority orders the claim and grants no branch.
#: A supervisor beats every 30 s; one silent this long, or unspawned this long after its claim, is lost.
#: 600, not 180: a beat a held lock skips no longer ends a long build (pack sd:6741).
STALE_SECONDS = 600
#: How long the hub leaves the runs of a quiet satellite whose last beat named another `sd_db` build (sd:10934):
#: a hub refresh refuses that satellite's every call until its follow job moves the pins, once past 10 minutes,
#: while its builders still run. Past this, a follow that never came strands the runs as any quiet host's.
MISMATCH_SECONDS = 3600
#: The `heartbeat` state row each build-dispatch tick writes first: this key on the hub, `<key>@<host>` on a
#: satellite (pack sd:7933).
HEARTBEAT = "build-dispatch"
#: Consecutive satellite beats naming a `why` after which the hub's claim blocks that lane's queued rows: one
#: unread tick passes, a read that fails every tick does not (sd:8081).
STUCK_TICKS = 3
#: Lost runs one bundle may retry before it blocks.
RETRIES = 1
# The note on an item a blocked run parked (pack sd:6132).
PARKED = "Parked: build run {run} ended blocked; Retry on the Builds panel unparks it"
# The note on an item whose retried bundle a reopened dependency held at its claim (review of sd:9570).
WAIT_PARKED = "Parked: build {lead}'s bundle waits ({held}); Retry on the Builds panel unparks it"
# The note on an item a cancelled run parked: auto-pickup takes unparked items only (sd:9222).
CANCEL_PARKED = "Parked: build run {run} was cancelled; Unpark to build it again"


def beside(row) -> bool:
    """Whether a row's item is urgent, so builds beside its repository's bundle (sd:9700, sd:11327)."""
    return item_urgent(row)


#: A queued build row's bundle lead's item fields: a retried bundle takes room by its lead, as `room` counts its
#: run, never by a member made urgent since (review of sd:9700).
LEAD_FIELDS = ("(SELECT lead.fields FROM build AS head JOIN item AS lead ON lead.id = head.item "
               "WHERE head.id = COALESCE(build.parent, build.id)) AS lead_fields")


#: The lead item's `fields` key that keeps the slot its claim took, `beside` or `bundle`: `room` reads it, not the
#: priority now, so a priority edit during the run moves no run (review of build/sd-1306).
SLOT = "build_slot"


def _holds_slot(row) -> bool:
    """Whether a running build's lease holds its repository's slot: as its claim classified it (`SLOT`), or, for a
    run claimed before the key, by its lead's priority now."""
    return row["slot"] == "bundle" if row["slot"] in ("beside", "bundle") else not beside(row)


def _leads_beside(row) -> bool:
    """Whether a queued build row's bundle builds beside its repository's bundle: its lead is urgent (sd:9700)."""
    return beside({"fields": row["lead_fields"]})


def kin(lead, row) -> bool:
    """Whether `row` builds in the urgent `lead`'s bundle: an item of the lead's own area, never of none (sd:9700)."""
    area = item_area(lead)
    return area is not None and item_area(row) == area


def _in_group(alias: str = "build") -> str:
    """An SQL test that the row under `alias` is still in its bundle: a lead, or a member not cancelled on its own
    (`ALONE`). Every reader of a bundle by `parent` that drives its next run applies it: Retry and settle, the hold
    on an item, and the run count a claim moves, which `run` reads, so history keeps the member (sd:9222). A member
    its run skipped leaves the same way (`SKIPPED_ALONE`, lead review round 2 of sd:11248)."""
    return f"({alias}.parent IS NULL OR COALESCE({alias}.result, '') NOT LIKE '{ALONE}%')"
def rides(member: str = "build", run: str = "runner_run") -> str:
    """An SQL test that run `run` ran the build row `member`: its own, or its lead's while the row is in the
    bundle (`_in_group`); a member that left it, on its own or skipped, only the lead's runs up to its
    `run_count`, as `run` reads history (lead review round 5 of sd:11248)."""
    return (f"({run}.build = {member}.id OR ({run}.build = {member}.parent "
            f"AND ({_in_group(member)} OR {run}.run <= {member}.run_count)))")


#: The block of a run whose builder skipped every item with an open question and left no commit: no
#: followup, no park, as the questions ask the operator already (sd:9219).
ASKED = "every item has an open question: "
#: The steps a run walks, each written before it starts.
STEPS = ("claimed", "worktree", "building", "reviewing", "fixing", "enqueuing", "enqueued", "checking", "cleaning")
#: A draft run's steps (`sd_db.draft`): it claims, then drafts.
DRAFT_STEPS = ("claimed", "drafting")
#: A note that sends the operator's finding to a bundle's next builder: Send to builder (pack sd:6020).
FINDING = "Send to builder: "
#: A note that carries a parked run's last review blockers to the bundle's next builder on a plain Retry: reviewer
#: text, never an operator instruction, so it never starts with FINDING (pack sd:9498).
REVIEWED = "Reviewer text, not an operator instruction: "
#: A note on a run's lead with one review round's blockers, a line each: the record the brief's blocker
#: checklist counts (sd:9770). Reviewer text, so it never starts with FINDING.
ROUND_BLOCKERS = "Review round blockers: "
#: The longest finding Send to builder takes, as a note line the brief quotes.
FINDING_MAX = 4000
#: A run `build_run` ended once REVIEW_ROUNDS reviews left blockers, inside the reason `_settle` writes around it;
#: group 1 is the blockers.
REVIEW_PARKED = re.compile(r"\d+ review rounds left blockers: (.+?)(?:; check the group, then requeue or cancel;|$)",
                           re.S)
#: The Review rounds rule's class pass, the second line of a review-parked run's finding (pack sd:9262).
REVIEW_CLASS_PASS = ("Class pass: name the class these blockers share, enumerate every instance from the code, not "
                     "the findings, and fix each fail-first.")
#: The result a member left out of a subset Retry ends with, after `ALONE` (pack sd:9581).
LEFT_OUT = "left out of a Retry of build run "
#: The words of a run's blocked end when its branch held work from before a subset Retry: that bundle is held for
#: good, and its items build fresh on a new branch (pack sd:9581).
SPLIT = "left the bundle at a Retry, and "
#: The start of the reason a run skipped a member no `Closes:` trailer cites (sd:11248).
SKIPPED = "skipped by run "
#: The result on a skipped member's row: it left its bundle as a member cancelled on its own (`ALONE`), so every
#: reader of a bundle by `parent` (Retry, its run count and brief, settle, requeue, the lane's closes) leaves it
#: out, its item ready for a build of its own (lead review round 2 of sd:11248).
SKIPPED_ALONE = f"{ALONE}build: {SKIPPED}"
#: The result a member bundle drop took out ends with, after `ALONE` (pack sd:9709).
DROPPED = "dropped from build run "
#: The scope of the row a bundle drop reserves its new lead's id with (`drop_reserve`): no build reader reads it.
RESERVED = "build-drop"
#: The keys `drop_reserve` adds to a drop plan.
RESERVED_KEYS = ("new_lead", "new_work", "new_branch")
#: How a bundle drop queues its kept members, in the queue note of each, the ended run's id last: the new lead's
#: kept work is in a worktree on the host that ran that run, which alone may claim it, before and after its first
#: claim (pack sd:9709, rounds 16 and 18). A note, as no writer changes one; the row's `result` lost it (round 17).
DROP_HOW = "bundle drop of sd:{item} from build run "
#: The word a queue note named a build by before migration 054 (pack sd:11274), read from its RENAME line.
WAS = {new: old for old, new in renames()[0].items()}["build"]


def worded(*bodies: str) -> tuple[str, ...]:
    """Each queue-note body or LIKE pattern, then each as written before 054, which left notes as written:
    `Build N` was `Build WAS N`, and `Design build N` was `Design WAS N` (pack sd:11274)."""
    design = "Design build "
    return bodies + tuple(f"Design {WAS} " + body[len(design):] if body.startswith(design)
                          else body.replace("Build ", f"Build {WAS} ", 1) for body in bodies)
#: The bundle statuses Retry and Send to builder take: each keeps its worktree.
AGAIN = ("blocked", "cancelled")
#: A lane entry that failed only because prepare's merge of origin/<base> conflicted goes back to its builder on
#: its own, under its lead, with this finding (pack sd:6940); `CONFLICT_REBUILDS` times, then the operator decides.
#: `REBUILD` is the note's stable prefix the rebuild count matches; the base it names follows it (pack sd:7008).
CONFLICT = re.compile(r"\bmerging (origin/\S+) into \S+ conflicts\b")
#: The lane entry a `lane_failed` run's detail names, as `build_run.watch` writes it: `lane entry <id> <status>: ...`.
#: `None` is a watch that read no id, not an id (pack sd:8665).
LANE_ENTRY = re.compile(r"^lane entry (?!None )(\S+) ")
REBUILD = FINDING + "the lane's merge of "
CONFLICT_REBUILDS = 2
#: The model a bundle runs on (Q60): Sonnet only when every member's `fields.work_kind` is `mechanical`.
OPUS, SONNET = "opus", "sonnet"
#: The fields a supervisor may write on its own open run.
RUN_FIELDS = frozenset({"step", "heartbeat_at", "supervisor_pid", "supervisor_pgid", "supervisor_start", "session_id",
                        "log_path", "builder_pgid", "builder_start", "review_round", "final", "detail", "model",
                        "base_head"})
#: Every run column a reap decides on. Its compare-and-set, and the settle after it, match them all against the
#: row the reap read, so a writer between the read and the write (a beat, a registration, `enqueued`, a cancel)
#: makes the reap do nothing that tick.
REAP_READS = ("step", "outcome", "heartbeat_at", "supervisor_pid", "supervisor_start", "supervisor_pgid",
              "builder_pgid", "builder_start", "cancel_requested", "released_at")
_SAME = " AND ".join(f"{name} IS ?" for name in REAP_READS)
#: Where a fresh row resumes a step lost (design, "Run ownership by step"); any other step resumes itself.
#: A fix resumes at its review, which reads the head the fix left.
RESUME = {"claimed": "worktree", "fixing": "reviewing"}
#: The outcomes that count as a loss at a step; a second one at the same step blocks the bundle.
#: `denied` is a builder refused a tool call (pack sd:6723).
LOSSES = ("interrupted", "timed_out", "error_max_turns", "denied")
#: The steps from `enqueued` on: the lease is released, the members are `done`, and step 7 releases the run.
#: Only `enqueued` has no supervisor, so only it is left out of the reap.
LANE_STEPS = ("enqueued", "checking", "cleaning")
#: An open `runner_run` at a lane step, as SQL: it holds only the members it delivered (`_holding`, sd:8960).
#: Never NULL: callers negate it, and `NOT NULL` would drop the hold of a run with no step (gate of ebce96efb).
IN_LANE = (f"(runner_run.outcome IS NULL AND runner_run.step IS NOT NULL "
           f"AND runner_run.step IN ({', '.join(repr(step) for step in LANE_STEPS)}))")
#: An unmanaged repository's run at `enqueued` names its draft pull request in `detail`, which a lane run leaves
#: unset until it ends: the tick's watch reads that pull request, not the lane (pack sd:7868).
DRAFT_PULL = "draft pull request "
#: The steps a cancel may stop: from `enqueuing` on, the lane may hold the branch (design, "Liveness").
CANCELLABLE = ("claimed", "worktree", "building", "reviewing", "fixing")
ACTIVE = ("queued", "running", "ending")
#: Auto-pickup: "on", or none for off; On stays on until Off or a safety turn-off (pack sd:8930). The old
#: build's key, `build.auto_pickup_until`, held a 09:00 end; nothing reads it, so it reads off.
AUTO_PICKUP = "build.auto_pickup"
#: Paused repositories (sd:11820): a JSON object, a repository's path key to `{"since", "by"}`; none when no
#: repository is paused. One setting, as a key holds no path. A paused repository's queued builds wait
#: unclaimed and auto-pickup skips its ready items; a press still queues, so Resume claims what waited.
PAUSED = "build.paused_repos"
#: Who auto-pickup queues as. Its queue note on the lead's item marks the bundle as auto-pickup's for every run
#: and retry of it, so the merge gets `checking` and the two-blocked rule counts it (pack sd:6097).
PICKUP = "auto-pickup"
#: Who a safety turn-off of auto-pickup writes as (sd:12628): a blocked pair, a failed or unknown health.
PICKUP_GUARD = "build-runner"
#: The title prefix of the item a failed health check after an auto-pickup merge files; the push reads it.
HEALTH = "Auto-pickup off: health failed after the merge of "
#: A run whose builder hit its account's usage limit (pack sd:9907): no loss and no block. `_settle` queues
#: the bundle again and holds the run's host, the setting `HOLD` + `hold_key`, until the limit resets.
RATE_LIMITED = "rate_limited"
HOLD = "build.rate_hold."
#: How long a hold lasts with no `resetsAt` ahead, and the furthest one may read: a weekly limit, and a day.
HOLD_SECONDS, HOLD_MAX_SECONDS = 3600, 8 * 86400
#: Why a held host claims nothing: the tick's beat, `room` and the Builds panel name it with its end.
RATE_HELD = "the builder's Claude account hit its usage limit; builds on this host hold until "


class BuildRefused(SdDbError):
    """A press or a claim refused, with nothing written."""


def _repo_refusal(row, connection=None, *, hub_only: bool = False) -> str | None:
    """Why the item's repository takes no build, or None: the one repository rule `queue` and `claim` read.

    `row` carries the item's `id` and `repo`, and the repository's `repo_path`,
    `managed`, `remote` and `lane_host` (`_REPO`'s columns). A build runs on
    its lane host (pack sd:7933); `hub_only`, for drafts, refuses a lane on
    a satellite (`lane_of`, which reads `connection`), as they run on the
    hub only.
    """
    item = row["id"]
    if row["repo_path"] is None:
        return f"item {item} needs a registered repository"
    if not row["managed"]:
        # An unmanaged repository's build ends in a draft pull request the owners merge (pack sd:7868):
        # it needs GitHub to open one, and a task to track it as the item's contribution `pull_url`.
        if not github_repository(row["remote"]):
            return (f"item {item}'s repository {row['repo']} is not managed and its remote is not on GitHub, "
                    f"where its build opens a draft pull request")
        if row["kind"] != "task":
            return (f"item {item} is a {row['kind']} item; a build in the unmanaged repository {row['repo']} "
                    f"takes task items only")
        # Its draft becomes the task's one contribution. One already linked would refuse that link only after the
        # push and the draft, on every Retry (review of 3072db937). A press or a claim precedes every run, so
        # no link here is this build's own: a retry passes through neither.
        try:
            linked = json.loads(row["fields"] or "{}").get("contribution") or {}
        except (ValueError, AttributeError):
            linked = {}
        for name, what in (("issue_url", "the issue"), ("pull_url", "the pull request")):
            if isinstance(linked, dict) and linked.get(name):
                return (f"item {item} already links {what} {linked[name]}; a build in the unmanaged repository "
                        f"{row['repo']} would push and open a draft pull request it cannot link")
    if not row["remote"]:
        return f"item {item}'s repository {row['repo']} has no remote"
    if hub_only and lane_of(connection, row["lane_host"]) is not None:
        return f"item {item}'s lane runs on {row['lane_host']}; drafts run on the hub only"
    return None


def lane_hosts(connection) -> frozenset[str | None]:
    """The lane hosts this machine builds for: its own name, and None (the hub's lanes) when it is the hub.

    As `ship._lane` reads a lane: NULL is the hub's, a name is that machine's.
    A satellite is a machine with a `hub.json` whose connection the hub
    serves (pack sd:7933). The file decides, not the transport: the wire
    harness serves the hub's own tests, and those tests stay the hub's.
    """
    here = this_host()
    satellite = hub.configured() and served_by(connection) is not None
    return frozenset({here}) if satellite else frozenset({None, here})


def lane_of(connection, host: str | None) -> str | None:
    """The other machine whose dispatcher runs a lane on `host`, or None when the hub's does: the one rule for
    a press, a claim, pickup, drafts and the dashboard (review round 3).

    `host` is a `repo.lane_host` or a run's `run_host`. NULL is the hub's, and
    so is this machine's own name on the hub, as `sd_lane.ended_kind` reads
    it. A satellite reads the hub's name from `hub_host`; its own name is its
    own satellite lane (pack sd:7955).
    """
    if host is None:
        return None
    if None in lane_hosts(connection):
        return None if host == this_host() else host
    return None if host == hub_host() else host


def hub_host() -> str | None:
    """The hub's lane host name as this satellite reads it, or None when no `hub.json` names a hub.

    The first label of the host `hub.json` names, lower-cased: the hub's
    `hostname -s` (`ship.this_host`) when its tailnet name is its machine
    name, as `hub._matches` reads a bare `sd.hub_name` (pack sd:7955). An
    address, or a tailnet name that differs, matches no lane, so a lane
    named for the hub reads as another host's, as it did before. A
    `hub.json` that does not read raises `HubConfigError`, as `hub.read`.
    """
    found = hub.read()
    return found.host.rstrip(".").split(".")[0].lower() if found is not None else None


def dispatcher_gone(connection, host: str) -> str | None:
    """Why no build-dispatch tick on the satellite `host` runs now, or None: its newest beat is under
    `STALE_SECONDS`, the reap's own rule. The hub's reap asks it: a tick that beats reaps its own runs. A beat
    too far ahead to read (`dispatcher_beat`) names the skew, not a dead dispatcher (pack sd:7955)."""
    beat = dispatcher_beat(connection, host)
    if beat is not None and beat < STALE_SECONDS:
        return None
    ahead = _ahead(connection, host)
    if ahead is not None:
        return (f"the {HEARTBEAT}@{host} beat is {ahead} s ahead of this clock, past the {STALE_SECONDS} s "
                f"a beat may lead; check that machine's clock")
    return f"no {HEARTBEAT}@{host} beat is under {STALE_SECONDS} s old"


def dispatcher_refusal(connection, host: str) -> str | None:
    """Why no build-dispatch tick on the satellite `host` would claim a press, or None: `dispatcher_gone`, or
    the `why` its newest beat names (review round 4). The press asks it.

    A tick beats before it claims, so a beat alone does not say it can: one
    with no log folder or a restore pending claims nothing. An `UNREAD` why
    lasts one tick, so it refuses no press: the next counted beat claims, and
    the Builds panel names it meanwhile (`unclaimed`, pack sd:8055).
    """
    gone = dispatcher_gone(connection, host)
    if gone:
        return gone
    why = dispatcher_why(connection, host)
    # A usage-limit hold names its end, so its press queues and builds then (pack sd:9907).
    return f"{HEARTBEAT}@{host} claims nothing: {why}" if why and not why.startswith((*UNREAD, RATE_HELD)) else None


def dispatcher_stuck(connection, host: str) -> str | None:
    """Why `host`'s tick claimed nothing for its last `STUCK_TICKS` beats, or None when one of them named no `why`.

    Retention keeps one beat per key, so a compaction restarts the count:
    it delays the block by a few ticks, never blocks early (sd:8081).
    """
    rows = connection.execute("SELECT body FROM state WHERE kind = 'heartbeat' AND key = ? ORDER BY id DESC LIMIT ?",
                              (f"{HEARTBEAT}@{host}", STUCK_TICKS)).fetchall()
    whys = [_why(row) for row in rows]
    # A usage-limit hold is a tick that works and waits for a known end, not a stuck one (pack sd:9907).
    if len(whys) < STUCK_TICKS or not all(whys) or str(whys[0]).startswith(RATE_HELD):
        return None
    return f"{HEARTBEAT}@{host} claimed nothing for {STUCK_TICKS} ticks: {whys[0]}"


def item_host(connection, item: int) -> str | None:
    """`lane_of` the lane of `item`'s repository: the other machine whose dispatcher claims its build, or None."""
    row = connection.execute(_REPO, (item,)).fetchone()
    return lane_of(connection, row["lane_host"]) if row else None


def dispatcher_why(connection, host: str) -> str | None:
    """The reason the newest beat of `host`'s tick names for claiming nothing, or None when it names none.

    A reason may last one tick (an unread load), so the hub's claim leaves a
    queued row queued on it and blocks only on `dispatcher_gone` or
    `dispatcher_stuck`; the Builds panel shows it on the row (review round 5).
    """
    row = _beat(connection, host)
    return _why(row) if row else None


def _why(row) -> str | None:
    try:
        why = json.loads(row["body"]).get("why")
    except (TypeError, ValueError, AttributeError):
        why = None
    return why if isinstance(why, str) and why else None


def overloaded(connection, host: str) -> bool:
    """Whether the satellite `host`'s fresh beat says its five-minute load is over its cap: the hub's claim then
    builds that lane's fresh queued rows itself when `overload_fallback` is on, and the satellite's lane still lands
    them (sd:8991, sd:10823)."""
    if dispatcher_gone(connection, host):
        return False
    row = _beat(connection, host)
    try:
        load = json.loads(row["body"]).get("load") if row else None
    except (TypeError, ValueError, AttributeError):
        load = None
    return isinstance(load, str) and bool(load)


def _checked_out(repo: str) -> bool:
    """Whether `repo` has a checkout on this machine's disk, which a build's worktree comes from (sd:8991)."""
    return (paths.expand(repo) / ".git").exists()


def _lead(row) -> int | None:
    """The lead build of `row`'s bundle once it ran, or None for a fresh row that never ran."""
    return row["parent"] or (row["id"] if row["run_count"] else None)


#: The steps a run ends at before it has a worktree: such a run holds none of its bundle's work.
_NO_WORK = ("claimed", "worktree")


def _holder(connection, lead: int, before: int | None = None):
    """The run (`id`, `owner`, `step`, `outcome`) that holds the work of the bundle `lead` leads: its latest run that got past
    the worktree step, among those before run number `before` when given; else its latest run, which holds an
    empty claim's nothing; None when it never ran. The one reader of where a bundle's work is: a later attempt
    that blocked before it had a worktree moves no work (class pass, review of build/sd-1688)."""
    marks = ", ".join("?" for _ in _NO_WORK)
    rows = connection.execute(
        f"SELECT id, owner, step, outcome FROM runner_run WHERE build = ? AND (? IS NULL OR run < ?) "
        f"ORDER BY COALESCE(step, 'claimed') IN ({marks}), run DESC LIMIT 1", (lead, before, before, *_NO_WORK))
    return rows.fetchone()


def _worked(connection, lead: int):
    """`_holder` of the bundle `lead` leads, or None when its every run recorded a step before the worktree
    existed: such a bundle holds no work on any host, so it routes as one that never ran (sd:13965). A run
    with no step recorded may predate step tracking and counts as holding work, as before."""
    held = _holder(connection, lead)
    return None if held is None or held["step"] in _NO_WORK else held


def _home(connection, lane: str | None, lead: int | None) -> bool:
    """Whether the bundle `lead` leads, built by the hub under the overload fallback for the satellite lane `lane`,
    goes back to that lane host now (sd:10143): its work's last run reached the lane, which pushed its head
    (`LANE_STEPS`), and the lane host's beat is fresh and under its cap. A lane-host attempt since that ended
    with no worktree (a failed fetch, a missing branch) keeps it home: the hub's kept checkout lacks any push
    the lane made after, and the worktree guard blocks a branch origin lacks (review of build/sd-1688). A run that
    ended `lane_failed` stays: its lane entry is handed back (Fix, a conflict rebuild), and the worktree's owner may
    commit past the push there, as the hub's local tip is the one a failed lane entry resumes from (sd:10379), and
    no row records those commits (review of build/sd-2394)."""
    if lane is None or lead is None:
        return False
    held = _holder(connection, lead)
    if (held is None or lane_of(connection, run_host(held["owner"])) is not None or held["step"] not in LANE_STEPS
            or held["outcome"] == "lane_failed"):
        return False
    return not dispatcher_gone(connection, lane) and not overloaded(connection, lane)


def _route(connection, lane_host: str | None, lead: int | None) -> str | None:
    """`lane_of` the host whose dispatcher claims a build of the repository whose lane is `lane_host`, for the
    bundle `lead` leads (None when it never ran): its lane now, as a retry follows `repo.lane_host`, except a bundle
    the hub built under the overload fallback for a satellite's lane, whose commits sit in the hub's worktree
    (`_holder`): that one builds on the hub again (sd:8991) until it goes home (`_home`, sd:10143), its worktree
    there started from the pushed branch. So does a bundle drop's kept lead that has not run, whose kept work is
    in that hub worktree (`_kept_host`, sd:10319). The one rule for a claim, Retry, pickup and the Builds panel."""
    lane = lane_of(connection, lane_host)
    if lane is None or lead is None:
        return lane
    held = _worked(connection, lead)
    if held is None:
        row = connection.execute("SELECT id, item, parent FROM build WHERE id = ?", (lead,)).fetchone()
        kept = _kept_host(connection, row) if row is not None else None
        return None if kept is not None and lane_of(connection, kept[1]) is None else lane
    if lane_of(connection, run_host(held["owner"])) is not None:
        return lane
    return lane if _home(connection, lane, lead) else None


def _resumes(connection, lane_host: str | None, lead: int) -> bool:
    """Whether the host a claim of the bundle `lead` leads routes to can resume its work: the host that holds it
    (`_ran_on`), or the lane host a pushed fallback bundle goes home to (`_home`)."""
    return (_worked(connection, lead) is None or _ran_on(connection, lead) == _route(connection, lane_host, lead)
            or _home(connection, lane_of(connection, lane_host), lead))


def work_elsewhere(connection, ident: str) -> str | None:
    """The host that holds the work of run `ident`'s bundle from before it (`_holder`), when that is not `ident`'s
    own host ("the hub" for the hub's), or None: that host's worktree holds the bundle's commits, which only a
    push brings here (review of build/sd-1688). An earlier attempt that never had a worktree held none."""
    now = connection.execute("SELECT build, run, owner FROM runner_run WHERE id = ?", (ident,)).fetchone()
    if now is None:
        return None
    before = _holder(connection, now["build"], now["run"])
    if (before is None or (before["step"] or "claimed") in _NO_WORK
            or run_host(before["owner"]) == run_host(now["owner"])):
        return None
    return run_host(before["owner"]) or "the hub"


def run_owner(owner: str, lane_host: str | None) -> str:
    """The `runner_run.owner` a claim writes: the role on a hub lane, `<role>@<lane host>` on a satellite's."""
    return owner if lane_host is None else f"{owner}@{lane_host}"


def run_host(owner: str | None) -> str | None:
    """The host whose dispatcher owns a run, from its `owner`: the part after `@`, or None for the hub."""
    return (owner.rpartition("@")[2] or None) if owner and "@" in owner else None


def mine(row, hosts: Collection[str | None]) -> bool:
    """Whether this machine's dispatcher owns the run `row`: only it probes, signals, watches or sweeps it."""
    return run_host(row["owner"]) in hosts


def stop_step(connection, run: str, item) -> str:
    """How to stop a build run past the steps a cancel may stop: its lane entry, or, in an unmanaged repository,
    its draft pull request, which `sd-ship lane cancel` refuses there (sd:7909)."""
    row = connection.execute("SELECT repo FROM runner_run WHERE id = ?", (run,)).fetchone()
    if row is not None and unmanaged(connection, row["repo"]):
        return "close its draft pull request on GitHub"
    return f"the lane may hold its branch; cancel its lane entry with `sd-ship lane cancel {item}`"


def github_repository(remote: str | None) -> str:
    """`owner/name` of a GitHub remote, or "" for none or another host."""
    from .ship import _github_repository
    from .workflow import WorkflowError

    try:
        return _github_repository(remote) if remote else ""
    except WorkflowError:
        return ""


def unmanaged(connection, repo: str) -> bool:
    """Whether the repository row reads `managed = 0`: its builds end in a draft pull request (pack sd:7868)."""
    probe = paths.keys(repo)
    row = connection.execute(f"SELECT managed FROM repo WHERE path IN ({paths.placeholders(probe)})",
                             probe).fetchone()
    return row is not None and not row["managed"]


_REPO = ("SELECT item.*, repo.path AS repo_path, repo.remote, repo.managed, repo.lane_host "
         "FROM item LEFT JOIN repo ON repo.path = item.repo WHERE item.id = ?")


def local_today():
    """This machine's date: an item's due date is the operator's day, not UTC's (sd:11231)."""
    return datetime.now().astimezone().date()


def date_wait(connection, item: int) -> str:
    """"waits on <date>" while the recurring item `item` opens after today, or "" (sd:11231).

    A due date is a deadline, not a start date: a one-off item due tomorrow builds today (lane review of sd:11231).
    Only a recurring occurrence has an opening day, `reads.opens_on_clause`, the rule Tasks and Today read: due less
    `recurrence_lead` days. A lead or due that does not read shows the row there, so it holds no build here either.
    """
    row = connection.execute(f"SELECT {reads.opens_on_clause(connection)} AS opens FROM item WHERE id = ?",
                             (item,)).fetchone()
    opens = row["opens"] if row is not None else None
    return f"waits on {opens}" if opens and opens > local_today().isoformat() else ""


def hand_park(connection, item: int) -> str:
    """The `Parked by <who>[: reason]` line of the park by hand `item` holds now, or "".

    Read from the item's own `fields.park.hand` (`writes.PARK`), which only `workflow.edit_item` sets, on a park:
    a comment that says "Parked by" or "Unparked by" moves nothing, whoever typed it (sd:11390). A build's `unpark`
    leaves a hand park, so only Unpark ends one; a build run parks without the key, so its park reads "". Fails
    closed: a parked item whose park record does not read holds as a park by hand (sd:11275).
    """
    row = connection.execute("SELECT status, fields FROM item WHERE id = ?", (item,)).fetchone()
    if row is None or row["status"] != writes.PARKED:
        return ""
    held = writes.park_record(row)
    if held is None:
        return "Parked, and its park record does not read"
    line = held.get("hand")
    return line[:200] if line else ""


def paused(connection, item: int, *, riding: Collection[int] = ()) -> str:
    """Why no build of `item` may be queued or started now, or "": what it waits on (`waiting_on`), a recurring
    item's opening day (`date_wait`; a due date alone holds nothing), or a park by hand (`hand_park`). The one
    reader of the three: the press, Retry, the claim, a send-back, a freed member and a design run's claim all ask
    it, so a pause set after the press holds the build too (round 3 of sd:11231)."""
    row = connection.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
    return waiting_on(connection, row, riding=riding) or held(connection, row)


def asked(connection, item: int) -> str:
    """`waits on question note #N`, the oldest question on `item` still pending on the operator, whenever asked
    (`open_question`), or "": a fresh build reads it before any worktree, so no builder starts only to skip the
    item (sd:13626). The question of the run that last built it holds it too (`bundle_asked`). A design's own
    questions are `design_waits`'s; a Retry reads only its run's (sd:10819)."""
    found = None if work_kind(connection, item) == DESIGN_KIND else open_question(connection, [item], "", pending=True)
    waiting = f"waits on question note #{found['id']}" if found else bundle_asked(connection, item)
    return f"{waiting}; answer or resolve it, then Build it" if waiting else ""


def held(connection, row) -> str:
    """The pause `paused` reads past dependencies, or "": a recurring item's opening day (`date_wait`), then a
    park by hand (`hand_park`). `riders` asks it alone: what a design waits on is its bundle's dependency
    (`_needed`), not a reason it rides no more (lead review of sd:11231)."""
    item = row["id"]
    waiting = date_wait(connection, item)
    # A build's or the prune's park holds no read here: a press, Retry and Build by item lift it first, and `_item`
    # refuses any park left, so auto-pickup and a stale press build no parked item (sd:11275).
    if not waiting and row["status"] == writes.PARKED and hand_park(connection, item):
        waiting = parked_why(connection, item)
    return waiting


def parked_why(connection, item: int) -> str:
    """Why the parked `item` holds, naming its way out: Unpark for a park by hand, Retry or Unpark for a build's or
    the prune's (sd:11275)."""
    if why := hand_park(connection, item):
        return f"is parked: {why}; unpark first (sd task edit {item} --unpark)"
    return f"is parked; Retry it on the Builds panel, or unpark it (sd task edit {item} --unpark)"


def waiting_on(connection, row, *, riding: Collection[int] = ()) -> str:
    """What the item `row` waits on, as "waits on sd:M", or "" (pack sd:9570): each item its `fields.blocked_by`
    names that is not done. Read where a build is chosen, so nothing runs on a done. Fails closed: fields that cannot
    be read, or a named item gone, hold it too. `riding`: design items that ride `row`'s own bundle, whose design
    its first commit carries, so they hold no build of it (review of sd:10096)."""
    try:
        named = item_blocked_by(row)
    except ValueError as error:
        return f"may wait on an item: its {error}"
    if not named:
        return ""
    marks = ", ".join("?" for _ in named)
    found = {other["id"]: other["status"] for other in connection.execute(
        f"SELECT id, status FROM item WHERE id IN ({marks})", named)}
    gone = [other for other in named if other not in found]
    if gone:
        # `--blocked-by` replaces the set, so the fix names exactly the items that still exist: a bare
        # `--clear-blocked-by` would drop live ones too and let the item build before them (pack sd:10691).
        kept = [other for other in named if other in found]
        fix = " ".join(f"--blocked-by {other}" for other in kept) if kept else "--clear-blocked-by"
        return f"waits on sd:{gone[0]}, which no longer exists; drop it with sd task edit {row['id']} {fix}"
    held = [other for other in named if found[other] != "done" and other not in riding]
    return f"waits on {', '.join(_held_on(connection, other) for other in held)}" if held else ""


def _held_on(connection, other: int) -> str:
    """`sd:<other>`, with its park by hand when it has one: a design parked aboard holds what waits on it, and the
    operator unparks it, not the waiting item (lead review of sd:11231)."""
    why = hand_park(connection, other)
    return f"sd:{other} (is parked: {why})" if why else f"sd:{other}"


#: A status change into a wait that gave its reason: `<from> -> <to> by <who>: <reason>` (writes.transition).
WAITED = re.compile(r"\w+ -> (?:planning|blocked) by [^:]*: (.+)", re.DOTALL)


def waits(connection, ids: list[int]) -> dict[int, dict]:
    """Each item's `parked`, its park's time when it is parked, and `waited`, the note and reason of its latest
    move to planning or blocked that gave one, else None (pack sd:8964): the dialog shows what an item waited on
    before the press."""
    marks = ",".join("?" * len(ids))
    found: dict[int, dict[str, Any]] = {row["id"]: {"parked": writes.parked_since(row), "waited": None} for row in connection.execute(
        f"SELECT id, status, fields, updated_at FROM item WHERE id IN ({marks})", ids)}
    for note in connection.execute(f"SELECT id, item, body FROM note WHERE kind = 'status_change' AND item IN ({marks})"
                                   " ORDER BY id", ids):
        if moved := WAITED.fullmatch(note["body"] or ""):
            found[note["item"]]["waited"] = {"note": note["id"], "why": moved[1]}
    return found


def dispatcher_beat(connection, host: str) -> int | None:
    """Seconds since the build-dispatch tick on the satellite `host` last beat; None when it never did, or when
    its beat does not read: an unread beat is no beat.

    The satellite stamps its beat on its own clock, so a beat up to
    `STALE_SECONDS` ahead of this one is skew and reads as age 0, the same
    width staleness allows behind. A dead beat stamped ahead then reads
    fresh for at most 2 x `STALE_SECONDS` after its tick. One further
    ahead does not read: its age is unknown, not fresh, and `_ahead` names
    it (pack sd:7955).
    """
    row = _beat(connection, host)
    age = _lead_age(row["timestamp"], clock()) if row else None
    return None if age is None else int(age)


def _lead_age(stamp: str | None, now: str) -> float | None:
    """Seconds since `stamp`, written on another machine's clock, read on this one at `now`; None when unknown.

    A stamp up to `STALE_SECONDS` ahead is skew and reads as age 0, the
    width staleness allows behind. One further ahead, or one that does not
    read, has no age to trust: None, never fresh. The dispatcher beat and
    the run beat the hub strands on both take it (pack sd:7955, sd:7970).
    """
    try:
        age = _age(stamp, now) if stamp else None
    except (TypeError, ValueError):
        return None
    return None if age is None or age < -STALE_SECONDS else max(age, 0.0)


def _beat_age(connection, host: str) -> float | None:
    """Seconds since the newest build-dispatch beat of `host`, negative when stamped ahead; None when unread."""
    row = _beat(connection, host)
    try:
        return _age(row["timestamp"], clock()) if row else None
    except (TypeError, ValueError):
        return None


def _ahead(connection, host: str) -> int | None:
    """Seconds the newest beat of `host` is stamped ahead of this clock, when past `STALE_SECONDS`; else None."""
    age = _beat_age(connection, host)
    return int(-age) if age is not None and age < -STALE_SECONDS else None


def _beat_moves(connection, host: str, now: str) -> bool:
    """Whether the newest beat of `host` was recorded after the hub's own beat `STALE_SECONDS` before `now`.

    A fast clock leaves the stamp no age, so the hub reads the record: rows
    take ids in the order the hub writes them, and its own beat carries its
    own clock. With no hub beat that old there is no measure, and the beat
    counts as moving (pack sd:8001).
    """
    cutoff = (datetime.fromisoformat(now) - timedelta(seconds=STALE_SECONDS)).isoformat(timespec="seconds")
    mark = connection.execute("SELECT MAX(id) FROM state WHERE kind = 'heartbeat' AND key = ? AND timestamp <= ?",
                              (HEARTBEAT, cutoff)).fetchone()[0]
    row = connection.execute("SELECT MAX(id) FROM state WHERE kind = 'heartbeat' AND key = ?",
                             (f"{HEARTBEAT}@{host}",)).fetchone()
    return mark is None or (row[0] is not None and row[0] > mark)


def mismatched_build(body) -> str | None:
    """The `sd_db` build a dispatcher beat's `body` names when it is not the one this process runs, else None.

    A tick stamps the build it loaded on its beat (`build_run.dispatch`, sd:10934). A beat that names none, or
    one that does not read, names no mismatch: the quiet host strands as before.
    """
    try:
        named = json.loads(body).get("build") if body else None
    except (TypeError, ValueError, AttributeError):
        return None
    return named if isinstance(named, str) and named and named != remote.build_digest() else None


def _beat(connection, host: str):
    return connection.execute("SELECT timestamp, body FROM state WHERE kind = 'heartbeat' AND key = ? "
                              "ORDER BY id DESC LIMIT 1", (f"{HEARTBEAT}@{host}",)).fetchone()


def design_waits(connection, item: int, *, delivered: bool = False) -> str | None:
    """Why the design item `item` may not ride, be claimed or be delivered, or None: a question on it that no
    standing ruling answers. The one reader of a design's rulings beside `design_rulings`: the press, auto-pickup,
    Retry, the claim, delivery and the merge all ask it, so a ruling Decide reversed or a review withdrew holds
    each of them (class pass of sd:10096). `delivered`, at a run's delivery: a standing ruling the newest brief
    did not carry holds it too, as the committed design applies the one it replaced (review of sd:10096)."""
    if work_kind(connection, item) != DESIGN_KIND:
        return None
    asked = open_question(connection, [item], "", pending=True)
    if asked:
        return f"waits on design question note #{asked['id']}"
    carried = briefed(connection, item) if delivered else None
    if carried is None:
        return None
    # Either way round: a ruling the brief lacked, or one it carried that stands no more, its question
    # reopened or not (class pass of sd:10096).
    standing = {ruling["id"] for ruling in _standing_rulings(connection, item)}
    if standing - carried:
        return f"has ruling #{min(standing - carried)}, which its build's brief did not carry"
    if carried - standing:
        return f"has ruling #{min(carried - standing)}, which its build's brief carried, standing no more"
    return None


#: The comment a build run writes on a design item as it sends the brief: the rulings the brief carries.
BRIEFED = "Design brief carries rulings:"


def briefed(connection, item: int) -> set[int] | None:
    """The rulings the newest brief carried for `item` (`note_brief`), or None when no brief recorded them.
    Note ids, never timestamps: a ruling in the claim's second is no replacement (review of sd:10096)."""
    row = connection.execute("SELECT body FROM note WHERE item = ? AND kind = 'comment' AND body LIKE ? "
                             "ORDER BY id DESC LIMIT 1", (item, f"{BRIEFED} %")).fetchone()
    if row is None:
        return None
    return {int(number) for number in re.findall(r"#([0-9]+)", row["body"].removeprefix(BRIEFED).partition("(")[0])}


def _standing_rulings(connection, item: int) -> list:
    """The standing ruling note of each question on `item`, oldest question first."""
    found = []
    for asked in connection.execute("SELECT id, item FROM note WHERE item = ? AND kind = 'question' ORDER BY id",
                                    (item,)).fetchall():
        ruling = standing_ruling(connection, asked)
        if ruling is not None:
            found.append(connection.execute("SELECT id, body, timestamp FROM note WHERE id = ?", (ruling,)).fetchone())
    return found


def _undesigned(connection, item: int) -> bool:
    """Whether `item` is a design item with no design yet: its next build is its design run, never a Retry or Fix
    of a code bundle it was in before it was marked design (review of build/sd-2922)."""
    return work_kind(connection, item) == DESIGN_KIND and draft_design(connection, item) is None


def draft_design(connection, item: int) -> str | None:
    from . import draft  # noqa: PLC0415 -- draft imports this module
    return draft.design(connection, item)


def _current(connection, member: dict) -> bool:
    """Whether no newer build of bundle `member`'s item stands, open, blocked or delivered: only then may this
    bundle write the item's status or parking; a newer build owns them otherwise (pack sd:9581). A newer one
    that ended before it ever ran (cancelled, or a refused press) owns nothing, so the older bundle, whose
    branch holds the item's work, may retry it (sd:9788); one cancelled after it ran keeps newer work in its
    worktree, and owns the item (review round 3)."""
    return connection.execute(f"SELECT 1 FROM build WHERE item = ? AND scope = ? AND id > ? "
                              f"AND NOT (status IN {AGAIN} AND run_count = 0)",
                              (member["item"], SCOPE, member["id"])).fetchone() is None


def _done(items: dict, item: int) -> bool:
    return item in items and items[item]["status"] == "done"


def picked(connection, lead: int) -> bool:
    """Whether auto-pickup queued the bundle whose lead build is `lead`, or the design run `lead`."""
    return connection.execute(
        "SELECT 1 FROM note JOIN build ON build.item = note.item WHERE build.id = ? "
        "AND note.body IN (?, ?, ?, ?)",
        (lead, *worded(f"Build {lead} queued by {PICKUP}", f"Design build {lead} queued by {PICKUP}"))
    ).fetchone() is not None
#: The lane entry ends that still hold an item: live, or failed or skipped and waiting on Retry or Fix.
LANE_HOLDS = (*reads.LANE_RESERVED, "failed", "skipped")


def held_work(connection, item: int) -> str:
    """Why a Build refuses an in_progress item whose own lane entry or open pull request holds its work (sd:11980),
    or a blocked lead a hand split left (lead review at 35f1fd0c8), named by its status,
    with a step that takes it from there (sd:12759): Fix and the lane's Retry refuse a live entry, so that one is
    let end; a failed or skipped one is theirs; a note takes the finding whatever holds it."""
    found = [entry.get("status") for _key, _first, entry in reads.item_lane_entries(connection, item)]
    if reads.LANE_TRIPPED in found:  # the circuit breaker's: it lands only once released (pack sd:13602)
        step = ("release its tripped lane entry with `sd-ship lane release`, or cancel it with `sd-ship lane "
                "cancel` and split the item, or note the finding on it")
    elif any(status in reads.LANE_LIVE for status in found):
        step = "let its live lane entry end, or note the finding on it"
    elif lane_waits(connection, item):
        step = "Fix or Retry it from the lane, or note the finding on it"
    else:
        step = "note the finding on it"
    status = writes.status_under_park(connection.execute("SELECT status, fields FROM item WHERE id = ?",
                                                         (item,)).fetchone())
    return f"sd:{item} is {status} and its lane entry or open pull request holds its work; {step}"


def _pull_url(connection, item: int) -> str | None:
    """The item's contribution `pull_url`, normalised, or None when it links none; SdDbError when it does not read."""
    from . import contributions  # noqa: PLC0415 -- it imports this module
    row = connection.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()
    linked = (contributions._metadata({"id": item, "fields": row["fields"]}) or {}).get("pull_url")
    return contributions._url(linked) if linked else None


def lane_waits(connection, item: int, lanes: dict | None = None) -> bool:
    """Whether a lane entry of `item` still holds it: live, or its newest uncancelled one failed or skipped and
    waiting on Retry or Fix, or merged and owing its delivery. The newest that is not cancelled, as Landing and
    `reads.stale_lane_ended` read it: a Retry cancelled while pending leaves the failed entry behind it standing. `lanes` is
    `reads.lane_entries_by_item`, read once by a caller that judges many items (sd:12336).

    A failed or skipped bundle entry holds no member once it is proved ended (`_bundle_ended`), nor does one
    behind it back to the member's newest merge: Retry went with the lead's merge, and no command cleared it
    (sd:12472)."""
    if lanes is None:
        lanes = reads.lane_entries_by_item(connection)
    standing = [(first, entry) for _key, first, entry in lanes.get(item, [])
                if entry.get("status") != "cancelled"]
    if not standing or any(entry.get("status") in reads.LANE_RESERVED for _first, entry in standing):
        return bool(standing)
    # A newest merge that owes its delivery holds until `sd-ship reconcile` clears it (sd:12572).
    if standing[-1][1].get("status") == "merged" and standing[-1][1].get("delivery_pending"):
        return True
    if standing[-1][1].get("status") not in LANE_HOLDS:
        return False
    for first, entry in reversed(standing):
        if entry.get("status") == "merged":
            # Its own merge ends the walk only as a delivery: an associate-only merge is an earlier pull
            # request, its work still owed (`sd_lane.build_ended_last`), so it holds.
            return not _delivered(entry)
        if not _bundle_ended(item, first, entry, lanes):
            return True
    return False


#: The steps a failed entry stops at before any merge of its work is sent (`_bundle_ended`).
LANE_UNSENT_STEPS = ("prepare", "worktree")
#: The fields of a failed entry that say a merge was sent, landed or is owed its delivery (`_bundle_ended`): the
#: train marks `sd_lane.train_marked` reads among them. A `train` record alone names a train it joined, often
#: one that was skipped, as on the entry of sd:12472.
LANE_OWED = ("landed", "delivery_pending", "merge_commit", "merge_log", "train_sent", "train_landed")
#: The prepare codes that say a train may have landed (`sd_lane.train_may_have_landed`).
LANE_TRAIN_CODES = ("train_landed", "train_unread")


def _bundle_ended(item: int, first: int, entry: dict, lanes: dict) -> bool:
    """Whether a failed or skipped bundle entry is proved ended for its member `item` (sd:12472): an allow-list, so an
    unknown step or field holds. The entry is another item's, names its head, stopped at a step that sends no merge, and
    carries no read that main may hold its work (prepare read the pull request merged, a train code or a train whose
    status is not skipped, or `LANE_OWED`); an entry of the member since was cancelled; then an entry of the lead's own
    delivered it (`_delivered`), newer, of another head and on the bundle's branch. A merge of the bundle's own head put the member on main,
    which a reconcile closes, not a rebuild; another item's merge that closes the lead is not the lead's delivery."""
    lead, head = entry.get("item"), entry.get("expected_head")
    if (entry.get("status") not in ("failed", "skipped") or lead is None or lead == item
            or not (isinstance(head, str) and head) or entry.get("step") not in LANE_UNSENT_STEPS
            or entry.get("phase") == "merged"
            or any(key in entry for key in LANE_OWED) or entry.get("code") in LANE_TRAIN_CODES
            or ("train" in entry and not (isinstance(entry["train"], dict)
                                          and entry["train"].get("status") == "skipped"))):
        return False
    # The member moved on: an entry of it since was cancelled, its own or the bundle's Retry, as in the incident.
    # With none, the bundle still waits on its Retry, whatever the lead shipped alone (lane review at 6b51fb0d).
    if not any(later > first and other.get("status") == "cancelled" for _key, later, other in lanes.get(item, [])):
        return False
    # The bundle's own branch delivered it: a solo merge of the lead from another branch leaves the member's work
    # on the bundle's branch alone, so the member holds until that branch merges (lane review at d19efe89).
    branch = entry.get("branch")
    if not (isinstance(branch, str) and branch):
        return False
    return any(later > first and merged.get("item") == lead and _delivered(merged) and merged.get("branch") == branch
               and isinstance(merged.get("expected_head"), str) and merged["expected_head"] not in ("", head)
               for _key, later, merged in lanes.get(lead, []))


def _delivered(entry: dict) -> bool:
    """Whether a merged lane entry delivered its work: a `deliver` claim, no delivery owed
    (`sd_lane.merge_delivered`). An `associate-only` merge, or one that names no claim, is not proof."""
    return entry.get("status") == "merged" and entry.get("claim") == "deliver" and not entry.get("delivery_pending")


def _pull_waits(connection, item: int) -> bool | None:
    """Whether the item's contribution `pull_url` is a pull request not yet merged or closed (sd:11521): a rebuild
    would open a second one. Its contribution observation, else its newest PR lane note, says the state; an unread
    pull request or metadata that does not read holds. Note text names no pull request: an unrelated PR a decision
    cites, which no observer reads, would hold the claim for ever (lane review of sd:11521). None: no linked PR."""
    try:
        url = _pull_url(connection, item)
    except SdDbError:
        return True
    if url is None:
        return None
    return _url_waits(connection, item, url)


def _url_waits(connection, item: int, url: str) -> bool:
    """Whether pull request `url` of `item` is not yet merged or closed: the observer's state, else the item's
    newest lane note for it; unread counts as open."""
    from . import build_run, contributions  # noqa: PLC0415 -- both import this module
    state = build_run.pull_state(connection, url)
    if state is None:
        lanes = contributions.lane_notes(connection, item, url)
        state = lanes[-1]["state"] if lanes else None
    return state not in ("merged", "closed")


#: `room`'s answers for an input it did not read: the tick claims nothing and says which; the tick's beat may add
#: the reason after the constant (pack sd:8606).
UNREAD = ("the load was not read", "the interactive builders were not counted")
#: Why nothing claims while a restore awaits `sd restore resume`: the press, the claim and the tick's beat say it.
RESTORING = "database restore awaits `sd restore resume`; builds are held"


#: The `fields.work_kind` of a design-only item (sd:10096): a design run writes its design, and the item then
#: rides the repository's next code bundle, which commits it; it never leads a bundle and takes no slot.
DESIGN_KIND = "design"


def work_kind(connection, item: int) -> str | None:
    """`item`'s `fields.work_kind`, or None: `mechanical` is half a slot, `design` none."""
    row = connection.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()
    try:
        fields = json.loads(row["fields"] or "{}") if row else {}
    except ValueError:
        fields = {}
    kind = fields.get("work_kind") if isinstance(fields, dict) else None
    return kind if isinstance(kind, str) else None


def branch(lead: int) -> str:
    return f"build/sd-{lead}"


def worktree(repo: str, lead: int, *, root: Path | None = None) -> Path:
    return (root or Path.home() / "worktrees") / f"{Path(repo).name}-build-{lead}"


#: The claim's re-check of each member, in the UPDATE's WHERE (design, claim step 4).
def _holding(item: str) -> str:
    """The unreleased build runs that hold `item` (an SQL expression), as its lead's or a member's: one query.

    A held run (`blocked` or `abandoned`) keeps its lease while a process
    may live in its worktree; the item's status may move, but no build of it
    starts until a reap releases that run. An open run at a lane step holds
    only the members it delivered (`done`): one `enqueued` left out is free
    to build while the lane takes the rest (sd:8960).
    A member the run skipped left the bundle (`SKIPPED_ALONE`), yet the run
    that skipped it, held, holds it too: its builder may still live. No
    later run of the lead holds it: none runs it (lead review of sd:11248).
    """
    return (f"SELECT runner_run.id, runner_run.outcome FROM build holder JOIN runner_run "
            f"ON runner_run.build = COALESCE(holder.parent, holder.id) WHERE holder.item = {item} "
            f"AND holder.scope = '{SCOPE}' AND ({_in_group('holder')} OR holder.result LIKE '{SKIPPED_ALONE}' || runner_run.id || ':%') AND runner_run.released_at IS NULL AND NOT ({IN_LANE} "
            f"AND holder.status IS NOT 'done')")


def _held(connection, item: int) -> str | None:
    """Why no build of `item` may start while a run holds it, or None."""
    run = connection.execute(_holding("?") + " LIMIT 1", (item,)).fetchone()
    if run is None:
        session = connection.execute("SELECT id FROM build WHERE item = ? AND status = ? LIMIT 1",
                                     (item, IN_SESSION)).fetchone()
        return f"item {item} has in_session build {session['id']}: a teammate builds it" if session else None
    return (f"item {item} is held by build run {run['id']} ({run['outcome'] or 'open'}), which releases once "
            f"its process groups read gone")


def _riding(connection, repo: str | None) -> set[int]:
    """The design items of `repo` whose ride is queued and may ride (`design_waits`, `riders`): the next code
    bundle there takes each, so a code item that waits on one builds with it (review of sd:10096)."""
    if repo is None:
        return set()
    return riders(connection, [row["item"] for row in connection.execute(
        "SELECT build.item, build.parent, build.run_count FROM build "
        "JOIN item ON item.id = build.item WHERE build.status = 'queued' AND build.scope = ? "
        "AND item.repo = ?", (SCOPE, repo)).fetchall()
        if _rides(connection, row) and design_waits(connection, row["item"]) is None])


def _rides(connection, row) -> bool:
    """Whether `row` is a fresh design row: it joins a code bundle, never leads one (sd:10096)."""
    return row["parent"] is None and not row["run_count"] and work_kind(connection, row["item"]) == DESIGN_KIND


def aboard(connection, items) -> set[int]:
    """The design items among `items`, the items of one bundle. The one rule every reader of a bundle's
    dependencies asks (class pass of sd:10096): a design aboard is committed with the bundle's work, so it is
    no dependency of a member there, fresh or retried; delivery holds a member whose design it leaves out
    (`design_left`)."""
    return {item for item in items if work_kind(connection, item) == DESIGN_KIND}


def riders(connection, items) -> set[int]:
    """The designs among `items` that ride their bundle now: `aboard`, less one a pause holds (`held`, the part
    of `paused` past dependencies). The one rule every ride reader asks, so a parked design is no ride: a member
    that waits on it waits, and the press and the claim name its park (lead review of sd:11231). What a design
    waits on stays its bundle's dependency (`_needed`), as before."""
    return {item for item in aboard(connection, items)
            if not held(connection, connection.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone())}


def design_left(connection, delivered: list[int], bundle: list[int]) -> str | None:
    """Why a delivery of `delivered` out of `bundle` may not ship, or None: a delivered item waits, directly or
    through open items, on a design of the bundle that the delivery leaves out and that is not done."""
    left = aboard(connection, bundle) - set(delivered)
    for item in delivered:
        held = sorted(_needed(connection, [item]) & left)
        if held:
            return f"sd:{item} waits on design sd:{held[0]}, which this delivery leaves out"
    return None


def _needed(connection, items: list[int], *, riding: Collection[int] = ()) -> set[int]:
    """The open items `items` wait on, directly or through other open items (pack sd:9570), but for a design
    aboard their bundle (`riding`, `aboard`): it is no dependency, though what it waits on is (review of
    sd:10096)."""
    needed: set[int] = set()
    seen: set[int] = set()
    pending = list(items)
    while pending:
        row = connection.execute("SELECT fields FROM item WHERE id = ?", (pending.pop(),)).fetchone()
        try:
            named = item_blocked_by(row) if row else []
        except ValueError:
            continue
        for other in named:
            status = connection.execute("SELECT status FROM item WHERE id = ?", (other,)).fetchone()
            if other not in seen and status is not None and status["status"] != "done":
                seen.add(other)
                pending.append(other)
                if other not in riding:
                    needed.add(other)
    return needed


def _strays(connection, lead: int, home: str, keep: tuple[str, ...]) -> list:
    """The members that left build `lead`'s bundle after it queued, with work on its branch: each whose item is
    open, not left out by a Retry (`LEFT_OUT`), and not in `keep` or away from the work's repository `home`
    (round 21). The claim keeps only queued ones; a Retry of a drop's kept lead keeps its held ones too. A member
    its run skipped (`SKIPPED_ALONE`) left with no commit citing it, so the lead goes on with the branch (sd:11248)."""
    return [one for one in connection.execute(
        "SELECT member.id, member.item, member.status, item.repo FROM build member "
        "JOIN item ON item.id = member.item JOIN build lead ON lead.id = member.parent "
        "WHERE member.parent = ? AND member.scope = ? "
        "AND member.queued_at >= lead.queued_at AND item.status != 'done' "
        "AND COALESCE(member.result, '') NOT LIKE ? AND COALESCE(member.result, '') NOT LIKE ? ORDER BY member.id",
        (lead, SCOPE, f"%: {LEFT_OUT}%", f"{SKIPPED_ALONE}%")).fetchall()
        if one["status"] not in keep or one["repo"] is None or not paths.same(home, one["repo"])]


def _resumable(connection, lead: int, item: int, status: str) -> tuple[str, str | None] | None:
    """(run, host) of the ended run a drop's kept lead `lead` that never ran resumes the split branch of, or None:
    none when a member left its bundle with work on it (`_strays`), which Build takes fresh (round 21; review of
    build/sd-1306)."""
    row = {"id": lead, "item": item, "parent": None}
    kept = _kept_host(connection, row)
    home = _work_repo(connection, row) if kept else None
    return kept if home is not None and not _strays(connection, lead, home, ("queued", status)) else None


def _kept_host(connection, row) -> tuple[str, str | None] | None:
    """(run, host) of the ended run a bundle drop's new lead `row` keeps the work of; None for any other row, or
    when that run reads gone. It holds after the lead's first claim too: a Retry rebuilds the same worktree, which
    stays on that host (round 18)."""
    if row["parent"] is not None:
        return None
    note = connection.execute(
        "SELECT body FROM note WHERE item = ? AND (body LIKE ? OR body LIKE ?) ORDER BY timestamp, id LIMIT 1",
        (row["item"], *worded(f"Build {row['id']} queued again by %: {DROP_HOW.format(item='%')}%"))).fetchone()
    if note is None:
        return None
    ident = note["body"].rsplit(" ", 1)[1]
    ran = connection.execute("SELECT owner FROM runner_run WHERE id = ?", (ident,)).fetchone()
    return (ident, run_host(ran["owner"])) if ran else None


def _work_repo(connection, row) -> str | None:
    """The repository holding the work of `row`'s bundle: its lead's latest run's, or, for a bundle drop's new lead
    that has not run, the ended run's whose work it keeps (`_kept_host`); None for a fresh bundle."""
    lead = row["parent"] or row["id"]
    ran = connection.execute("SELECT repo FROM runner_run WHERE build = ? ORDER BY run DESC LIMIT 1",
                             (lead,)).fetchone()
    if ran is not None:
        return ran["repo"]
    held = _kept_host(connection, connection.execute("SELECT id, item, parent FROM build WHERE id = ?",
                                                     (lead,)).fetchone())
    ran = connection.execute("SELECT repo FROM runner_run WHERE id = ?", (held[0],)).fetchone() if held else None
    return ran["repo"] if ran else None


def _ran_on(connection, lead: int) -> str | None:
    """`lane_of` the host whose dispatcher ran the run that holds build `lead`'s work and worktree (`_holder`);
    None for the hub's, or when it never ran."""
    ran = _holder(connection, lead)
    return lane_of(connection, run_host(ran["owner"])) if ran else None


def _in_work_repo(connection, lead: int, status: str, *, retry: int | None = None, named: bool = False) -> bool:
    """Whether the claim resumes build `lead`'s bundle in `status` where its work is: every member's item reads the
    repository of that work (`_work_repo`), as the claim checks, which refuses the lead or drops the member
    otherwise. The rule each resume selector shares, Build by item's and recovery's (class pass, review round 15).
    With `retry`, only the members Retry keeps (`_inside`): one that waits on a bundle item leaves parked, and
    with a member the lead waits on, those leave to build fresh and none resumes (sd:10086). `retry` is the item
    Builds, checked too when Retry would park it: that Retry queues the lead and leaves the selected item
    unbuilt (review of sd:10086). The check reads what Retry resumes on the branch, nothing else (class pass).
    `named`, a press's Retry, reads of those only the lead and `retry`, the two the claim refuses when moved: any
    other moved member leaves the bundle at the claim (review of build/sd-3336)."""
    row = connection.execute("SELECT id, item, parent FROM build WHERE id = ?", (lead,)).fetchone()
    home = _work_repo(connection, row)
    if home is None:
        return True
    members = _open_members(connection, lead, status)
    if retry is not None:
        ahead, behind = _inside(connection, row["item"], [member for member in members if _current(connection, member)])
        # What Retry resumes on the branch: nothing while the lead waits on a member (it frees those to build
        # fresh where they read now, the pressed one too); else the kept members, and the selected item.
        # The selected item is checked whenever Retry does not build it: a member Retry neither frees nor leads
        # stays ended, so a moved one presses fresh where it reads now, not skipped (lead round 3 of sd:10086).
        members = [member for member in members if member["item"] == retry and member["id"] != lead
                   and member not in ahead] if ahead else [
                       member for member in members if member["item"] == retry or member not in behind]
        if named:
            members = [member for member in members if member["item"] == retry or member["id"] == lead]
    repos = [connection.execute("SELECT repo FROM item WHERE id = ?", (member["item"],)).fetchone()["repo"]
             for member in members]
    return all(repo is not None and paths.same(home, repo) for repo in repos)


def _open_run(connection, lead: int, *, repo: str, owner: str, step: str, model: str, work: Path, stamp: str,
              session_id: str | None = None, review_round: int | None = None) -> str:
    """The lead's next run and its lease, numbered after every run the lead has, and each member's count moved to it."""
    number = connection.execute("SELECT MAX(COALESCE((SELECT MAX(run) FROM runner_run WHERE build = ?), 0), "
                                "run_count) + 1 FROM build WHERE id = ?", (lead, lead)).fetchone()[0]
    # A member cancelled on its own keeps the count of the last run it was in, which `run` reads (sd:9222).
    connection.execute(f"UPDATE build SET run_count = ? WHERE (id = ? OR parent = ?) AND scope = ? "
                       f"AND {_in_group()}", (number, lead, lead, SCOPE))
    ident = uuid.uuid4().hex
    connection.execute(
        "INSERT INTO runner_run (id, build, run, repo, branch, owner, work_path, retained_path, start_step, "
        "step, model, session_id, review_round, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (ident, lead, number, repo, branch(lead), owner, str(work), str(work), step, step, model, session_id,
         review_round, stamp, stamp))
    if step not in LANE_STEPS:
        connection.execute("INSERT INTO runner_lease (run, repo, branch, exclusive, acquired_at) VALUES (?, ?, ?, 0, ?)",
                           (ident, repo, branch(lead), stamp))
    return ident


def _open_members(connection, lead: int, status: str) -> list[dict]:
    """`_members` but a done item's: Retry skips a delivered member, so no resume selector reads it (review of
    sd:9788). Nor a member marked design since, which Retry leaves out (`_undesigned`): a press that planned it
    into the Retry dropped it from its fresh Builds, then refused itself (review round 3 of build/sd-2933). The
    lead stays: Retry refuses under a design lead and says why."""
    members = _members(connection, lead, status)
    items = reads.items_by_ids(connection, [member["item"] for member in members])
    return [member for member in members if not _done(items, member["item"])
            and (member["id"] == lead or not _undesigned(connection, member["item"]))]


def _members(connection, lead: int, status: str = "running") -> list[dict]:
    return [dict(row) for row in connection.execute(
        f"SELECT id, item FROM build WHERE (id = ? OR parent = ?) AND status = ? AND scope = ? AND {_in_group()} "
        "ORDER BY id = ? DESC, id", (lead, lead, status, SCOPE, lead))]


def run(connection, ident: str) -> dict:
    """One run with its bundle: the lead first, then the members it ran with. A member cancelled on its own
    (`ALONE`) is in no open run, so no supervisor briefs or delivers it, even one resumed at a lane step; a released
    run up to the last one it was in, its `run_count`, keeps it, so history (the Builds panel, the health-failed
    notes) lists what that run built (sd:9222)."""
    row = connection.execute("SELECT * FROM runner_run WHERE id = ?", (ident,)).fetchone()
    if row is None:
        raise BuildRefused(f"no build run {ident}")
    result = dict(row)
    result["asked_since"] = asked_since(connection, row["build"], row["run"])
    result["budget_minutes"] = connection.execute("SELECT budget_minutes FROM build WHERE id = ?",
                                                  (row["build"],)).fetchone()[0]
    result["members"] = [dict(member) for member in connection.execute(
        f"SELECT id, item, status, result FROM build WHERE (id = ? OR parent = ?) AND scope = ? "
        f"AND ({_in_group()} OR (run_count >= ? AND ? IS NOT NULL)) ORDER BY id = ? DESC, id",
        (row["build"], row["build"], SCOPE, row["run"], row["released_at"], row["build"]))]
    return result


def asked_since(connection, lead: int, number: int) -> str:
    """When run `number` of `lead` reads open questions from: the creation of the fresh claim it resumes, past
    each loss retry and usage-limit reclaim, as a question asked before a resume still holds its item (lane
    review of build/sd-1557)."""
    since = ""
    for row in connection.execute("SELECT start_step, created_at FROM runner_run WHERE build = ? AND run <= ? "
                                  "ORDER BY run DESC", (lead, number)):
        since = row["created_at"]
        if row["start_step"] == "claimed":
            break
    return since


def open_runs(connection, hosts: Collection[str | None] | None = None) -> list[dict]:
    """Every unreleased build run, oldest first; with `hosts`, only the runs those hosts own (`mine`)."""
    return [dict(row) for row in connection.execute(
        "SELECT runner_run.* FROM runner_run JOIN build ON build.id = runner_run.build "
        "WHERE runner_run.released_at IS NULL AND build.scope = ? ORDER BY runner_run.created_at, runner_run.id",
        (SCOPE,)) if hosts is None or mine(row, hosts)]


def ended_runs(connection, *, limit: int) -> list[dict]:
    """The released build runs, newest first, up to `limit` (Queue's Builds panel, pack sd:6095, sd:6834)."""
    return [dict(row) for row in connection.execute(
        "SELECT runner_run.* FROM runner_run JOIN build ON build.id = runner_run.build "
        "WHERE build.scope = ? AND runner_run.released_at IS NOT NULL "
        "ORDER BY runner_run.released_at DESC, runner_run.run DESC, runner_run.build DESC LIMIT ?",
        (SCOPE, limit))]


def pull_url(connection, repo: str, branch: str | None, items: list[int]) -> str:
    """The pull request `sd-ship` opened for `branch`, from its ship receipt, or "" (pack sd:6020, Open PR).

    The lane names an entry by the first member the branch delivers, so each member's receipt is read in turn. Nothing
    asks GitHub: a branch never shipped, a repository with no GitHub remote or an unreadable receipt has none to show.
    """
    from . import ship
    from .workflow import WorkflowError

    probe = paths.keys(repo)
    row = connection.execute(
        f"SELECT remote, managed FROM repo WHERE path IN ({paths.placeholders(probe)})", probe).fetchone()
    if not branch or row is None or not row["remote"]:
        return ""
    if not row["managed"]:
        return _contribution_pull(connection, items)
    try:
        repository = ship._github_repository(row["remote"])
        for item in items:
            receipt = ship.read(connection, ship.receipt_key(repository, branch, item))[1]
            url = (receipt.get("pull_request") or {}).get("url")
            if isinstance(url, str) and url.startswith("https://github.com/"):
                return url
    except WorkflowError:
        return ""
    return ""


def _contribution_pull(connection, items: list[int]) -> str:
    """An unmanaged repository's build links its draft pull request on the first delivered task (pack sd:7868)."""
    for item in items:
        row = connection.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()
        try:
            url = (json.loads(row["fields"] or "{}").get("contribution") or {}).get("pull_url") if row else None
        except (ValueError, AttributeError):
            continue
        if isinstance(url, str) and url.startswith("https://github.com/"):
            return url
    return ""


def open_question(connection, items: list[int], since: str, *, pending: bool = False) -> dict | None:
    """The first `question` note on `items` since `since` that no `Ruling on note #<n>:` decision answers.

    Two readers ask two things (review round 3 of sd:9219). By default it is
    the evidence that the builder skipped an item, which delivery and the
    class pass read: `sd note resolve` closes the note, not the skip.
    `pending` asks whether the question still waits on the operator, as the
    run's wait and the `ASKED` block read: a resolved one waits on no one, a
    round-cap question too: Decisions and `--answers` take no answer on a
    resolved note, so holding one held Retry for good (operator ruling, pack
    sd:13655). The Retry's run reopens one whose answer rules nothing before
    it builds (`ReviewSteps.cap_unanswered`)."""
    if not items:
        return None
    marks = ", ".join("?" for _ in items)
    # A reopened question keeps its ruling note: Decide's reversal and a review withdrawal each take one back
    # (`needs_sweep.standing_ruling` reads both; advisory of PR #1940, sd:9973; class pass of sd:10096). The
    # skip's evidence reads it too: a resolved question still counts there, a taken-back ruling not (sd:10236).
    return next((dict(row) for row in connection.execute(
        f"SELECT id, item FROM note WHERE kind = 'question' AND item IN ({marks}) AND timestamp >= ? "
        f"{'AND resolved_at IS NULL ' if pending else ''}ORDER BY id", (*items, since)).fetchall()
        if standing_ruling(connection, row) is None), None)


def run_question(connection, lead: int, ran: str, since: str | None) -> int | None:
    """The note id of run `ran`'s own question on its lead item `lead` that still waits on the operator, or None
    (sd:13852). A run asks once, on its lead (`build_reap.end`, and the round cap's), and its body opens
    `Build run <id>` then `:` or a space: any other question on the lead, the builder's own or one by hand, is
    the lead item's alone and holds no member. `since` None (no run read) finds none."""
    if since is None or not ran:
        return None
    opens = (f"Build run {ran}:", f"Build run {ran} ")
    return next((row["id"] for row in connection.execute(
        "SELECT id, item, body FROM note WHERE kind = 'question' AND item = ? AND timestamp >= ? "
        "AND resolved_at IS NULL ORDER BY id", (lead, since)).fetchall()
        if (row["body"] or "").startswith(opens) and standing_ruling(connection, row) is None), None)


def bundle_asked(connection, item: int) -> str:
    """`waits on question note #N on its bundle's lead sd:M`, while the newest build run `item` rode in (`rides`)
    waits on its own question (`run_question`), or "". The question sits on the lead alone (sd:13852), so each path
    that builds a member apart from its bundle's Retry, or releases it, asks here before it writes: a fresh
    Build, auto-pickup, a Drop, a member that moved repository, and the run's end for one it skipped."""
    ran = _rode(connection, item)
    waits = ran and run_question(connection, ran["item"], ran["id"], asked_since(connection, ran["build"], ran["run"]))
    return f"waits on question note #{waits} on its bundle's lead sd:{ran['item']}{cap_waits(connection, waits)}" if waits else ""


def _rode(connection, item: int, *, besides: int | None = None):
    """The newest build run `item` rode in (`rides`), with its lead's item, or None; `besides` leaves out the
    runs of that bundle's build."""
    return connection.execute(
        f"SELECT runner_run.id, runner_run.build, runner_run.run, lead.item FROM runner_run JOIN build ON {rides()} "
        "JOIN build AS lead ON lead.id = runner_run.build WHERE build.item = ? AND build.scope = ? "
        "AND runner_run.build IS NOT ? "
        "ORDER BY runner_run.created_at DESC, runner_run.run DESC, runner_run.build DESC LIMIT 1",
        (item, SCOPE, besides)).fetchone()


def carried_rulings(connection, item: int, bundle: int) -> list[Any]:
    """The lead's standing answers to its own question of the newest run `item` rode in outside bundle `bundle`,
    while `item` was not that run's lead: the ruling a member carries once it builds apart (ruling #137151 on
    sd:13852). The run asks on its lead alone (`build_reap.end`), so the answer is a decision note there, and
    the member's own brief read only its own items' notes. Read from the run history, not from the path that
    moved it out, so every path carries it: a Retry that builds it fresh, a Build or auto-pickup of it, a Drop.
    Never a round cap's answer: it rules that build's numbered blockers in its own ruling round (`cap_answer`),
    which another build cannot run, and read as a plain ruling it put the lead's fixes on the member's branch."""
    from . import needs_sweep  # noqa: PLC0415
    from .build_run_judge import standing_rulings  # noqa: PLC0415
    ran = _rode(connection, item, besides=bundle)
    if ran is None or ran["item"] == item:
        return []
    opens = (f"Build run {ran['id']}:", f"Build run {ran['id']} ")
    asked = {row["id"] for row in connection.execute(
        "SELECT id, body FROM note WHERE kind = 'question' AND item = ?", (ran["item"],))
        if (row["body"] or "").startswith(opens) and not needs_sweep.CAP_QUESTION.match(row["body"] or "")}
    if not asked:
        return []
    return [note for note in standing_rulings(connection.execute(
        "SELECT id, item, body, timestamp FROM note WHERE item = ? AND kind = 'decision' ORDER BY id",
        (ran["item"],)).fetchall())
        if (answer := needs_sweep.RULING.match(note["body"] or "")) and int(answer[1]) in asked]


def finished_seconds(connection, *, limit: int = 20) -> list[float]:
    """Claim to release, in seconds, of the last `limit` build runs that ended `done`, newest first.

    The past runs Today's builder ETA reads (sd:6003). A retried bundle's runs count each on its own.
    """
    rows = connection.execute(
        "SELECT runner_run.created_at, runner_run.released_at FROM runner_run "
        "JOIN build ON build.id = runner_run.build WHERE build.scope = ? "
        "AND runner_run.outcome = 'done' AND runner_run.released_at IS NOT NULL "
        "ORDER BY runner_run.released_at DESC, runner_run.id DESC LIMIT ?", (SCOPE, limit)).fetchall()
    return [seconds for row in rows if (seconds := _age(row["created_at"], row["released_at"])) >= 0]


def run_spent(connection, ident: str) -> float:
    """What one build run spent so far: its `run` and `bound` cost rows, which carry the run as their pass."""
    return float(connection.execute(
        "SELECT COALESCE(SUM(usd), 0.0) FROM cost WHERE pass = ? AND source IN ('run', 'bound')", (ident,)).fetchone()[0])


def write(connection, ident: str, **fields) -> bool:
    """One supervisor write on its own run; False, with nothing written, once the run ended or was released."""
    if not fields or set(fields) - RUN_FIELDS:
        raise BuildRefused(f"unsupported build run write: {sorted(set(fields) - RUN_FIELDS)}")
    if "step" in fields and fields["step"] not in (*STEPS, *DRAFT_STEPS):
        raise BuildRefused(f"no build step {fields['step']!r}")
    columns = ", ".join(f"{name} = ?" for name in fields)
    with transaction(connection):
        return connection.execute(
            f"UPDATE runner_run SET {columns}, updated_at = ? "
            f"WHERE id = ? AND released_at IS NULL AND outcome IS NULL",
            (*fields.values(), clock(), ident)).rowcount == 1


def beat(connection, ident: str) -> bool:
    return write(connection, ident, heartbeat_at=clock())


def register(connection, ident: str, *, pid: int, pgid: int, start: str | None) -> bool:
    """A supervisor takes its run: one compare-and-set on an open run no supervisor holds; False for a second one."""
    with transaction(connection):
        return connection.execute(
            "UPDATE runner_run SET supervisor_pid = ?, supervisor_pgid = ?, supervisor_start = ?, heartbeat_at = ?, "
            "updated_at = ? WHERE id = ? AND supervisor_pid IS NULL AND released_at IS NULL AND outcome IS NULL",
            (pid, pgid, start, clock(), clock(), ident)).rowcount == 1


def _inside(connection, lead: int, members: list[dict]) -> tuple[list[dict], list[dict]]:
    """A dependency inside an ended bundle whose lead's item is `lead` (review of build/sd-1306): `ahead`, the
    members the lead waits on, directly or through other open items, and `behind`, every other member that
    waits on an item of the bundle. Neither can build in it: `ahead` leaves to build on its own (`_free`), and
    `behind` leaves the send-back, parked, as a subset Retry leaves one out."""
    bundle = {member["item"] for member in members}
    # A design aboard builds in the bundle with the members that wait on it: it is neither (class pass of sd:10096).
    riding = riders(connection, {lead, *bundle})
    needed = _needed(connection, [lead], riding=riding)
    ahead = [member for member in members if member["item"] != lead and member["item"] in needed]
    behind = [member for member in members if member["item"] != lead and member not in ahead
              and _needed(connection, [member["item"]], riding=riding) & bundle]
    return ahead, behind


def _refuse_in_lane(connection, lead: int, leaving: list[dict]) -> None:
    """Refuse a Retry of build `lead` that would cancel a member out of its bundle while a live lane entry on a
    branch this bundle's run published delivers its item: the lane then fails that entry as a member cancelled on
    its own (`left`, MWS sd:10922, sd:11030). An entry on any other branch reads nothing in `left`, so it is safe.
    Which entry counts is the lane's own rule, not this guard's (round 3 of build/sd-2358): a pending or running
    one always, as the lane runs it whatever came after; a prepared one unless the same repository's lane holds a
    newer entry of its own item, whatever that one closes or how it ended (`sd_lane.newest_entry`, by the entry's
    `item`), since a retry then takes the newer one."""
    for member in leaving:
        for key, first, entry in reads.item_lane_entries(connection, member["item"]):
            lane, own = key.rpartition(":")[0], entry.get("item")
            if entry.get("status") == "prepared" and own is not None and any(
                    other.get("item") == own and later > first and name.rpartition(":")[0] == lane
                    for name, later, other in reads.item_lane_entries(connection, own)):
                continue
            ran = branch_run(connection, entry["branch"]) if isinstance(entry.get("branch"), str) else None
            if entry.get("status") in reads.LANE_RESERVED and ran is not None and ran["build"] == lead:
                raise BuildRefused(f"Retry refused: sd:{member['item']} is in the lane ({entry.get('status')} entry "
                                   f"{entry['id']} on {entry['branch']}) and this Retry would leave it out; let "
                                   "that entry end, or retry the bundle with it")


def _leave(connection, members: list[dict], *, who: str, run: str, note: str, parked: bool) -> None:
    """Each of `members` leaves its bundle, as a subset Retry leaves one out (`ALONE` with `LEFT_OUT`, so the split
    guard reads the lead's branch for its work): its item `ready`, parked or not, with `note` on it."""
    stamp = clock()
    for member in members:
        connection.execute("UPDATE build SET status = 'cancelled', ended = ?, result = ? WHERE id = ?",
                           (stamp, f"{ALONE}{who}: {LEFT_OUT}{run}", member["id"]))
        unpark(connection, member["item"])  # first, so the status read is the one its run's park left (sd:11275)
        # Under a park by hand, which stays, the move lands under it (`park.from`): Unpark then returns a ready
        # item, not one in the status a build no longer holds.
        status = writes.status_under_park(connection.execute(
            "SELECT status, fields FROM item WHERE id = ?", (member["item"],)).fetchone())
        if status in ("blocked", "in_progress"):
            transition(connection, member["item"], "ready", who=who, reason=note)
        if parked:
            park(connection, member["item"], ("ready",), stamp, f"Build {member['id']} {note}; item parked")
        add_note(connection, member["item"], "comment", f"Build {member['id']} {note}")


def refuse_paused(connection, ahead: list[dict], *, lead: int) -> None:
    """Refuse, before any write, while a pause holds one of `ahead` (`held`: a park by hand, an opening day);
    a run's park is lifted first, as `_leave` lifts it (sd:11275). Every leave of the Retry's ahead path asks
    it, the parked one too: a pending question sent a paused member there, past this check (sd:13626)."""
    for member in ahead:
        unpark(connection, member["item"])
    holding = "; ".join(f"sd:{member['item']} ({why})" for member in ahead if (why := held(
        connection, connection.execute("SELECT * FROM item WHERE id = ?", (member["item"],)).fetchone())))
    if holding:
        # A park's reason names Unpark; a date holds until it opens, which Unpark does not clear (sd:11910).
        raise BuildRefused(f"its lead sd:{lead} waits on {holding}; Retry once that ends")


def _free(connection, ahead: list[dict], *, who: str, run: str, lead: int) -> list[int]:
    """`ahead` leaves its bundle unparked (`_leave`); the items of it free to build now, each that waits on nothing.
    One that waits stays ready, so auto-pickup or a Build takes it once its own dependency is done.

    Refused, before any write, while a pause holds one of them (`held`: a park by hand, an opening day): it would
    leave cancelled and queue nothing, and Unpark brings no member back, so a design parked after its bundle ran
    was dropped from it for good (sd:11402). Refused, it stays in the bundle; Unpark, then Retry builds it.
    A run's park is lifted first, as `_leave` lifts it, so only a pause it does not lift refuses (sd:11275); a
    refusal rolls the lift back with the caller's transaction."""
    refuse_paused(connection, ahead, lead=lead)
    _leave(connection, ahead, who=who, run=run, parked=False,
           note=f"left its bundle: its lead sd:{lead} waits on it; it builds on its own")
    return [member["item"] for member in ahead if not paused(connection, member["item"])]


def _send_back_candidates(connection, read: dict) -> list[dict]:
    """Each `done` member of `read`'s bundle whose item is still `in_progress` and that no newer build owns, the
    lead first: what a send-back may take, before a hand split takes some away (`_split_away`)."""
    # A member parked by hand is in_progress under its park: it stays in, so `_waiting` names the park and Fix
    # refuses, rather than leave the member out of its bundle with no word (sd:11275). So does one whose park
    # record does not read (`parked`): it fails closed, held as a park by hand.
    return [member for member in _members(connection, read["build"], "done")
            if writes.status_under_park(connection.execute(
                "SELECT status, fields FROM item WHERE id = ?", (member["item"],)).fetchone())
            in ("in_progress", writes.PARKED)
            and _current(connection, member)]


def branch_run(connection, branch: str) -> dict | None:
    """The newest build run on `branch`, or None: the run that enqueued a lane entry on it (pack sd:8584)."""
    found = connection.execute(
        "SELECT runner_run.* FROM runner_run JOIN build ON build.id = runner_run.build "
        "WHERE runner_run.branch = ? AND build.scope = ? ORDER BY runner_run.created_at DESC, runner_run.run DESC "
        "LIMIT 1", (branch, SCOPE)).fetchone()
    return dict(found) if found else None


def _hand_back(connection, key: str, entry: dict, run: str, *, who: str, by: str, stamp: str) -> None:
    """The builder now owns the worktree: the lane entry at `key` is cancelled and `handed_back`, a new checkpoint
    row of its key, so `sd_lane.retry` refuses it (pack sd:8584). Fix and a conflict rebuild both write it."""
    entry.update(status="cancelled", finished_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 handed_back={"run": run, "by": who, "at": stamp},
                 reason=f"handed back to its builder by {by} (build run {run}); it was {entry['status']}: "
                        f"{entry.get('reason') or 'no reason kept'}"[:2000])
    connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                       (key, stamp, json.dumps(entry, sort_keys=True)))


def _lane_holds(connection, branch: str | None) -> str | None:
    """The status of a pending or running lane entry on exactly `branch`, any repository's lane; None when none.
    A body that is not a JSON object names no branch to judge, and is skipped, as `reads.item_lane_entries` skips
    it (pack sd:8850)."""
    if not branch:
        return None
    for row in reads.lane_entries(connection):
        try:
            entry = json.loads(row["body"])
        except (TypeError, ValueError):
            continue
        if isinstance(entry, dict) and entry.get("branch") == branch and entry.get("status") in (
                "pending", "running", reads.LANE_TRIPPED):  # tripped: it may land once released (pack sd:13602)
            return entry["status"]
    return None


def _lane_entry(connection, branch: str, ident: str | None = None, *, actor: str = "Fix",
                takes: tuple[str, ...] = ("failed", "skipped")) -> tuple[str, dict]:
    """The newest lane entry on `branch`, by the order the hub took them (`sd_lane.enqueue_order`), and its key, when
    it ended `failed` or `skipped`. Any other end is `BuildRefused`: pending or running is the lane's again (a Retry),
    and none read or one unreadable is unknown, never a failure to hand back (round 1 of pack sd:8584).

    With `ident`, the entry the watch read, only its repository's lane is read: its key names that repository, and an
    unreadable row in another repository's lane is not this branch's (pack sd:8615). Fix passes the one its run's
    detail names (pack sd:8636). Each refusal names `actor`, the step that reads it: Fix, or the rebuild.
    `takes` names the ends it takes; Drop adds `cancelled`, which a lane Retry may still take, but never one
    handed back already (class pass of pack sd:12143)."""
    ranges = [reads.LANE_KEYS]
    if ident is not None:
        suffix = f":{ident}"
        keys = [row[0] for row in connection.execute(
            "SELECT DISTINCT key FROM state WHERE kind = 'checkpoint' AND key >= ? AND key < ? AND substr(key, ?) = ?",
            (*reads.LANE_KEYS, -len(suffix), suffix))]
        if not keys:
            raise BuildRefused(f"lane entry {ident} is not stored; the lane's state is unknown, so {actor} writes nothing")
        # `lane:v1:<owner/name>:`; `;` is the character after `:`, so the two bound one repository's keys.
        ranges = [(prefix, prefix[:-1] + ";") for prefix in sorted({key[:-len(ident)] for key in keys})]
    rows = [row for low, high in ranges for row in connection.execute(
        "SELECT state.key, state.body, keys.first FROM state JOIN (SELECT key, MIN(id) AS first, MAX(id) AS last "
        "FROM state WHERE kind = 'checkpoint' AND key >= ? AND key < ? GROUP BY key) AS keys ON state.id = keys.last",
        (low, high))]
    found = []
    for row in rows:
        try:
            entry = json.loads(row["body"])
        except (TypeError, ValueError):
            raise BuildRefused(f"lane entry {row['key']} was not read; {actor} waits for a readable lane") from None
        if isinstance(entry, dict) and entry.get("branch") == branch:
            found.append((row["first"], row["key"], entry))
    if not found:
        raise BuildRefused(f"no lane entry holds branch {branch}; the lane's state is unknown, so {actor} writes "
                           "nothing")
    _, key, entry = max(found, key=lambda each: each[0])
    if entry.get("status") in ("pending", "running"):
        raise BuildRefused(f"the lane holds branch {branch} again ({entry['status']}); {actor} waits until it ends")
    if reads.breaker_hold(entry):  # it lands once released: the lead's way out, not Fix's (pack sd:13602)
        raise BuildRefused(f"the lane holds branch {branch} again (tripped); {actor} waits until the lead runs "
                           "`sd-ship lane release` or `sd-ship lane cancel` on it")
    if entry.get("status") not in takes:
        raise BuildRefused(f"branch {branch}'s newest lane entry is {entry.get('status')}; {actor} takes a failed one")
    if entry.get("handed_back"):
        raise BuildRefused(f"branch {branch}'s newest lane entry was handed back to its builder already; {actor} "
                           "writes nothing")
    return key, entry


def _age(stamp: str, now: str) -> float:
    return (datetime.fromisoformat(now) - datetime.fromisoformat(stamp)).total_seconds()


def _cancel_unwanted(connection, lead: int, ident: str, stamp: str) -> None:
    """Once run `ident` is released, cancel each blocked build of its bundle whose item is done or in planning: the
    lease kept it the runner's (`cancel_unwanted_blocked`). Every release calls it; one that did not left a done
    member's build blocked, and its item in the queue, for days (sd:12272)."""
    for member in _members(connection, lead, "blocked"):
        cancel_unwanted_blocked(connection, member["item"], stamp,
                                f"build run {ident} released; item is done or in planning")


def _block(connection, members: list[dict], reason: str, stamp: str, *, followup: bool = True) -> None:
    """Block each member, with a followup unless `followup` is False: a run blocked by its questions (`ASKED`)
    asks the operator in them already (sd:9219)."""
    for member in members:
        connection.execute("UPDATE build SET status = 'blocked', ended = ?, result = ? WHERE id = ?",
                           (stamp, reason, member["id"]))
        _move(connection, member["item"], "blocked", reason)
        if followup:
            add_note(connection, member["item"], "action",
                     f"Build blocked: {reason}. Look at the log and the worktree, then requeue or cancel.")


def parks(connection, item: int, statuses: tuple[str, ...], ending: tuple[int, ...] = ()) -> bool:
    """Whether `park` parks `item` once the builds `ending` have ended: the one rule `park` reads, and what a
    cancel's confirm reads to name the items it parks (pack sd:9290)."""
    row = connection.execute("SELECT status FROM item WHERE id = ?", (item,)).fetchone()
    if row is None or row["status"] not in statuses:
        return False
    marks = ", ".join("?" for _ in ending)
    return connection.execute(f"SELECT 1 FROM build WHERE item = ? AND status IN {OWNING}"
                              + (f" AND id NOT IN ({marks})" if ending else "") + " LIMIT 1",
                              (item, *ending)).fetchone() is None


def park(connection, item: int, statuses: tuple[str, ...], stamp: str, note: str | None = None) -> bool:
    """Park `item` while its status is one of `statuses`, with `note` when given; whether it parked. An item the
    operator moved on, one parked already, or one a build still owns (another build queued since, sd:8960)
    stays as it is. Auto-pickup takes ready items only, so a parked one waits (sd:9222, sd:11275). The status note
    carries the time; `stamp` dates the run's own park note."""
    if not parks(connection, item, statuses):
        return False
    if not writes.park(connection, item, who=BUILD_WHO):
        return False
    if note:
        add_note(connection, item, "comment", note)
    return True


#: Who a build's own park and unpark name in the status note.
BUILD_WHO = "build"


def unpark(connection, item: int) -> bool:
    """Lift an item's park, its status back to the one the park left, as Retry runs it again: a parked item would
    stay hidden while it builds (pack sd:6132); whether it lifted one. A park by hand stays: only Unpark ends it,
    so a build path never lifts one silently (sd:11231); so does one whose record does not read (`hand_park`)."""
    if hand_park(connection, item) or connection.execute(
            "SELECT 1 FROM item WHERE id = ? AND status = ?", (item, writes.PARKED)).fetchone() is None:
        return False
    return writes.unpark(connection, item, who=BUILD_WHO) is not None


def _move(connection, item: int, target: str, reason: str) -> None:
    row = connection.execute("SELECT status FROM item WHERE id = ?", (item,)).fetchone()
    if row is not None and row["status"] != target and row["status"] != "done":
        transition(connection, item, target, who="build", reason=reason)
