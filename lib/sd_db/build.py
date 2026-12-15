"""The Build queue and its claim, on the retired runner's tables (pack sd:6093).

Design: system `docs/work/2026-10-24-build-dispatcher/design.md`, step 1.

A Build queues one `build` per item: role `author`, lane
`parallel`, scope `build`. A claim takes up to `BUNDLE_MAX` queued builds of
one repository as a bundle, more when they are small (`bundled`): one
`runner_run` (the attempt) and one `runner_lease` on branch `build/sd-<lead>`, every member `running` with its
`parent` the lead, and every item `in_progress`. While a build is
queued or running, `workflow.change_status` refuses the item's status writes
(criterion 7.19); a cancel is the way out.

Every write a supervisor makes is a compare-and-set on its own run, open and
unreleased (`write`, `enqueued`), so a late old supervisor writes nothing.
`reap` ends a run that fails `alive` in three steps, each safe to stop after:
the compare-and-set of its outcome, the kill of its builder's process group,
and one transaction that releases it and retries, blocks or cancels. A tick
that dies between them leaves an ended, unreleased run, and the next `reap`
starts at the kill.

Nothing here runs a process but the kill and the liveness probe; the
dispatcher (`build_run`, step 2) reads the load and the interactive builders,
which are not in the database, and passes them in.
"""

from __future__ import annotations

import fnmatch
import json
import math
import os
import re
import signal
import subprocess
import time
import uuid
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import hub, pack, paths, reads, remote, sessions, writes
from .database import served_by, transaction
from .errors import SdDbError
from .needs_sweep import standing_ruling
from .runner import (
    ALONE,
    IN_SESSION,
    OWNING,
    RUNNABLE_KINDS,
    queue_state,
    requeue,
    restoration_pending,
)
from .schema import renames
from .ship import this_host
from .workflow import item_area, item_blocked_by, item_hotfix, item_urgent
from .writes import (
    UNBUILT,
    UNCHECKED,
    TransitionRefused,
    add_note,
    cancel_unwanted_blocked,
    create_build,
    create_item,
    read_settings,
    set_item_fields,
    set_setting,
    transition,
)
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


def bundle_of(connection, rows, riders: Collection[int], item=lambda row: row["item"]) -> dict:
    """Each fresh row's bundle within one repository, by row id: an urgent lead's row id, or None for the ordinary
    bundle. `rows` come in claim order, and `item` gives a row's item id. `riders` are the repository's design
    rides (`_riding`), sized into every bundle as pickup sizes them: a ride reading normal keeps an urgent bundle
    at `bundle_max`, and a kin past it is ordinary (lead review of sd:11299).

    The one rule auto-pickup and the claim share (review of sd:11327): an urgent row leads a bundle beside the
    ordinary one; a later row of its area joins it while it fits (`bundled`); every other row is ordinary. A kin
    that sorts before its urgent lead, or past its cap, is ordinary. Priority no longer puts an urgent lead
    first, so a claim that formed its bundles by another rule stranded a row pickup had queued.
    """
    leads: list[tuple[Any, list[int]]] = []
    out = {}
    for row in rows:
        near = next((entry for entry in leads if kin(entry[0], row)
                     and bundled(connection, [*entry[1], item(row)], riders) > len(entry[1])), None)
        if near is not None:
            near[1].append(item(row))
            out[row["id"]] = near[0]["id"]
        elif beside(row):
            leads.append((row, [item(row)]))
            out[row["id"]] = row["id"]
        else:
            out[row["id"]] = None
    return out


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
#: The result the dropped item's own row ends with: its next build, queued now or after a question it
#: parked on is answered, builds alone (`queue_row`, sd:13170).
DROPPED_ALONE = "left to build alone, " + DROPPED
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


def unclaimed(connection) -> dict[str, str]:
    """Each queued build of another host's lane whose fresh beat names why it claims nothing, by id, to
    "<host> claims nothing: <why>": the hub's claim leaves those rows queued, and the Builds panel names the reason
    (review round 5). A build of a paused repository says so: it waits for Resume (sd:11820)."""
    found = {}
    halted = paused_repos(connection)["paused"]
    for row in connection.execute(
            "SELECT build.id, build.parent, build.run_count, item.repo, repo.lane_host FROM build "
            "JOIN item ON item.id = build.item LEFT JOIN repo ON repo.path = item.repo "
            "WHERE build.scope = ? AND build.status = 'queued'", (SCOPE,)):
        if is_paused(halted, row["repo"]):
            found[str(row["id"])] = "its repository's builds are paused: Resume on the Queue page claims it"
            continue
        host = _route(connection, row["lane_host"], _lead(row))
        why = dispatcher_why(connection, host) if host and not dispatcher_gone(connection, host) else None
        if why:
            found[str(row["id"])] = f"{host} claims nothing: {why}"
    return found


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
    held = _holder(connection, lead)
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
    return (_ran_on(connection, lead) == _route(connection, lane_host, lead)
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


def _item(connection, item: int, *, lead: int | None = None, riding: Collection[int] = (),
          lift: bool = False) -> dict:
    """The item a build may take, or the refusal that names why not; `lead` is the bundle a Retry queues again,
    whose lane `_route` reads (sd:8991); `riding`, designs of the same press that ride its bundle (`_riding`).
    `lift`: read a build's park as the press will once it lifts it, at the status it left, for a read that
    writes nothing (the Build dialog's plan, sd:11275)."""
    row = connection.execute(_REPO, (item,)).fetchone()
    if row is None:
        raise BuildRefused(f"no item {item}")
    if row["kind"] not in RUNNABLE_KINDS:  # named before the status, as a press of a chore reads it
        raise BuildRefused(_press_refusal(connection, row))
    status = row["status"]
    if status == writes.PARKED:  # a press lifts a build's park first (`queue`); what is left holds (sd:11275)
        record = writes.park_record(row) if lift and not hand_park(connection, item) else None
        if record is None:
            raise BuildRefused(f"item {item} {parked_why(connection, item)}")
        status = record["from"]
    if status == "in_progress" and (away := split_left(connection, item)) is not None:
        # A member a hand split left behind builds fresh, as Fix's refusal names, from every Build: Tasks, its
        # plan and `queue_again` (lead review round 5 of sd:12374); its own held work still refuses it.
        if _split_holds(connection, item, away):
            raise BuildRefused(held_work(connection, item))
    elif status != "ready" and not (status == "blocked" and split_held(connection, item)):
        if status != "blocked" or (since := _rebuild_since(connection, item)) is None:
            raise BuildRefused(f"item {item} is {status}; a build takes a ready item")
        _answered(connection, item, since)
    refused = _press_refusal(connection, row, lead=lead, riding=riding)
    if refused:
        raise BuildRefused(refused)
    return dict(row)


def _press_refusal(connection, row, *, lead: int | None = None, riding: Collection[int] = ()) -> str | None:
    """Why the press refuses the item `row` once it is ready, or None: `_item`'s checks past its status, a read
    only, so Build by item asks it of each member Retry would queue (`_retry_row`, class pass, review of sd:9788)."""
    item = row["id"]
    if row["kind"] not in RUNNABLE_KINDS:
        return (f"item {item} is a {row['kind']} item; a build takes only "
                f"{', '.join(RUNNABLE_KINDS[:-1])} and {RUNNABLE_KINDS[-1]} items")
    # A design its ride brings into this item's bundle holds it no more: else each waited on the other
    # forever (review of sd:10096).
    here = {other for other in riding if connection.execute(
        "SELECT repo FROM item WHERE id = ?", (other,)).fetchone()["repo"] == row["repo"]}
    # A dependency, a date or a park by hand (`sd task edit --park`, Park) holds every build path: the press, Retry,
    # a drop, Build by item and the design handoff all ask here (sd:11231). A park a build run made presses fresh
    # (sd:9222).
    waiting = paused(connection, item, riding=here | _riding(connection, row["repo"]))
    if waiting:
        return f"item {item} {waiting}"
    refused = _repo_refusal(row, connection)
    if refused:
        return refused
    away = _route(connection, row["lane_host"], lead)
    gone = dispatcher_refusal(connection, away) if away else None
    if away and gone:
        # Nothing claims a satellite's press until its own dispatcher ticks, and the press locks the item. A beat
        # too far ahead names the skew alone: its dispatcher may well tick (pack sd:7955).
        dead = "" if _ahead(connection, away) is not None else ": no dispatcher there would claim it"
        return f"item {item}'s lane runs on {away}, and {gone}{dead}"
    active = connection.execute(
        f"SELECT id, status FROM build WHERE item = ? AND status IN {OWNING} LIMIT 1", (item,)).fetchone()
    if active:
        return f"item {item} has {active['status']} build {active['id']}"
    if work_kind(connection, item) == DESIGN_KIND:
        if draft_design(connection, item) is None:
            # Its design run comes first, and design runs start on the hub only (review of sd:10096).
            from . import draft  # noqa: PLC0415 -- draft imports this module
            refused = draft.repo_refusal(row, connection)
            if refused:
                return refused
    waits = design_waits(connection, item)
    if waits:
        return f"item {item} {waits}; rule on it, then Build it"
    return _held(connection, item)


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


def _pressed_rides(connection, items: Collection[int]) -> set[int]:
    """The designs of one press of `items` that ride it: a written design pressed with a code item that waits on it
    rides that item's bundle (review of sd:10096). The press and every read that predicts it ask here
    (`_tasks_refusals`), so both check a selection alike (review round 2 of build/sd-3300)."""
    return riders(connection, [item for item in items if work_kind(connection, item) == DESIGN_KIND
                               and draft_design(connection, item) is not None
                               and design_waits(connection, item) is None])


def queue(connection, items: list[int], *, who: str, expected_revisions: dict | None = None) -> list[dict]:
    """The Build: one queued build per item, or the whole selection refused."""
    if not items or len(set(items)) != len(items) or any(type(item) is not int for item in items):
        raise BuildRefused("select one or more distinct items")
    if not isinstance(who, str) or not who.strip():
        raise BuildRefused("a press names who pressed it")
    with transaction(connection):
        if restoration_pending(connection):
            raise BuildRefused(RESTORING)
        if expected_revisions is not None:
            from .workflow import item_state
            if {str(key) for key in expected_revisions} != {str(item) for item in items}:
                raise BuildRefused("the press needs one expected revision per selected item")
            for item in items:
                expected = expected_revisions.get(item, expected_revisions.get(str(item)))
                if item_state(connection, item)["revision"] != expected:
                    raise BuildRefused(f"item {item} changed; refresh the selection")
        # A written design pressed with a code item that waits on it rides that item's bundle (review of sd:10096).
        riding = _pressed_rides(connection, items)
        for item in items:
            # A press lifts a build's park, as Retry does (sd:9222); a park by hand stays, and `_item` refuses it.
            # Auto-pickup lifts none: it reads ready items alone, and a stale one refuses a parked item (sd:11275).
            if who != PICKUP:
                unpark(connection, item)
            _item(connection, item, riding=riding)
        created = []
        for item in items:
            status = reads.items_by_ids(connection, [item])[item]["status"]
            if status == "blocked":  # `_item` took it blocked
                transition(connection, item, "ready", who=who,
                           reason="its bundle's branch is held after a split" if split_held(connection, item)
                           else "Build after its bundle ended")
            elif status == "in_progress":  # `_item` took it as a member a hand split left (`split_left`)
                transition(connection, item, "ready", who=who,
                           reason="Build after a hand split of its lane-failed bundle")
            if work_kind(connection, item) == DESIGN_KIND and draft_design(connection, item) is None:
                # A design item with no design yet runs a design run first, beside the code (sd:10096).
                from . import draft  # noqa: PLC0415 -- draft imports this module
                ident = draft.queue_design(connection, item, who=who)
            else:
                ident = queue_row(connection, item, who=who, riding=riding)
            created.append(ident)
        return [queue_state(connection, ident) for ident in created]


def queue_row(connection, item: int, *, who: str, riding: Collection[int] = ()) -> int:
    """One queued build of `item`, with its note, or the Build's refusal (`_item`): the one writer of
    a queued build, so the ride a design run queues passes every check a press does (class pass of sd:10096)."""
    _item(connection, item, riding=riding)
    # An item a bundle drop took out builds alone, as the drop promises, also once a question it parked on is
    # answered (sd:13170): a claim bundles only fresh rows (no parent, `run_count` 0) together, and takes a row
    # that counts a run as its own bundle, its lead (`_bundle`). No run row backs the count.
    last = connection.execute("SELECT result FROM build WHERE item = ? AND scope = ? ORDER BY id DESC LIMIT 1",
                              (item, SCOPE)).fetchone()
    alone = last is not None and (last["result"] or "").rpartition(": ")[2].startswith(DROPPED_ALONE)
    ident = create_build(connection, item=item, role="author", status="queued", lane="parallel",
                              budget_minutes=BUDGET_MINUTES)
    connection.execute("UPDATE build SET scope = ?, queued_at = ?, started = NULL, run_count = ? WHERE id = ?",
                       (SCOPE, clock(), int(alone), ident))
    add_note(connection, item, "comment", f"Build {ident} queued by {who}",
             harness_session=sessions.harness())  # `lane watch --mine` follows it (sd:11249)
    return ident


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


def note_brief(connection, item: int, ident: str) -> None:
    """Record the standing rulings a brief sent now carries for the design item `item` (`briefed`)."""
    carried = " ".join(f"#{ruling['id']}" for ruling in _standing_rulings(connection, item)) or "none"
    add_note(connection, item, "comment", f"{BRIEFED} {carried} (build run {ident})")


def briefed(connection, item: int) -> set[int] | None:
    """The rulings the newest brief carried for `item` (`note_brief`), or None when no brief recorded them.
    Note ids, never timestamps: a ruling in the claim's second is no replacement (review of sd:10096)."""
    row = connection.execute("SELECT body FROM note WHERE item = ? AND kind = 'comment' AND body LIKE ? "
                             "ORDER BY id DESC LIMIT 1", (item, f"{BRIEFED} %")).fetchone()
    if row is None:
        return None
    return {int(number) for number in re.findall(r"#([0-9]+)", row["body"].removeprefix(BRIEFED).partition("(")[0])}


def design_rulings(connection, item: int) -> list[str]:
    """The standing ruling of each question on the design item `item`, oldest question first: the newest ruling
    that no reversal or withdrawal took back (`needs_sweep.standing_ruling`), never one before it."""
    return [ruling["body"] for ruling in _standing_rulings(connection, item)]


def _standing_rulings(connection, item: int) -> list:
    """The standing ruling note of each question on `item`, oldest question first."""
    found = []
    for asked in connection.execute("SELECT id, item FROM note WHERE item = ? AND kind = 'question' ORDER BY id",
                                    (item,)).fetchall():
        ruling = standing_ruling(connection, asked)
        if ruling is not None:
            found.append(connection.execute("SELECT id, body, timestamp FROM note WHERE id = ?", (ruling,)).fetchone())
    return found


def waits_on_operator(connection, item: int, since: str) -> bool:
    """Whether `item` waits on the operator at delivery: a question since `since` (`open_question`), or a design
    whose ruling was taken back, whenever its question was asked, or replaced since its brief (`design_waits`)."""
    return (open_question(connection, [item], since) is not None
            or design_waits(connection, item, delivered=True) is not None)


def _undesigned(connection, item: int) -> bool:
    """Whether `item` is a design item with no design yet: its next build is its design run, never a Retry or Fix
    of a code bundle it was in before it was marked design (review of build/sd-2922)."""
    return work_kind(connection, item) == DESIGN_KIND and draft_design(connection, item) is None


def _design_first(item: int) -> str:
    return (f"sd:{item} is a design item with no design; its design run comes first: Build sd:{item} on its own, "
            "or Retry its bundle, which leaves it out")


def draft_design(connection, item: int) -> str | None:
    from . import draft  # noqa: PLC0415 -- draft imports this module
    return draft.design(connection, item)


def parked_finding(detail: str | None) -> str:
    """The finding for a run parked after REVIEW_ROUNDS: the last round's blockers, then the class pass; "" for any
    other run. Send to builder prefills it, and a plain Retry sends it (pack sd:9262, sd:9498)."""
    parked = REVIEW_PARKED.search(detail or "")
    if not parked:
        return ""
    return (f"The last review round left these blockers: {parked[1].strip()}"[:FINDING_MAX - len(REVIEW_CLASS_PASS) - 1]
            + "\n" + REVIEW_CLASS_PASS)


def retry_state(connection, run: dict, *, held: bool = False) -> dict:
    """Retry on an ended run: only the lead's latest run, released, whose bundle ended blocked or cancelled.

    `held` True admits a bundle held after a split (`split`): bundle drop checks each commit's citation itself and
    leaves the earlier work aside, on a fresh branch, so it may salvage one (pack sd:9863).

    A bundle blocks on a `blocked` outcome and on a second loss at one step, whose run keeps the loss as its
    outcome (`LOSSES`); the lead build's `blocked` status covers both. A `lane_failed` run's bundle ended
    otherwise, so it refuses. A cancelled bundle keeps its worktree too, so Send to builder may resume it (pack sd:6020).
    """
    current = queue_state(connection, run["build"])
    latest = current["run"]
    reason = ""
    if latest["id"] != run["id"]:
        reason = f"run {latest['id']} is newer"
    elif latest["released_at"] is None:
        reason = "the run still holds its lease"
    elif _detached(latest):
        # A removed repository's run (sd:2581): a claim reads no repo from it, so it would skip the moved-repository
        # guard and build wherever the item lives now, without the old work (lead review of sd:12519).
        reason = f"its repository {latest['detached_from']} was removed; Build its items to build them fresh"
    elif current["status"] not in AGAIN:
        reason = f"the bundle ended {current['status']}; Retry takes a blocked or cancelled one"
    elif not held and split(connection, run["build"]) == "held":
        reason = ("its branch holds work from before a subset Retry; Build its items to build them fresh on a "
                  "new branch")
    return {"build": run["build"], "revision": current["revision"], "allowed": not reason, "reason": reason,
            "bundle": current["status"]}


def retry(connection, build: int, *, who: str, finding: str = "", only: Collection[int] | None = None) -> dict:
    """Retry a blocked or cancelled build bundle under its lead `build`: each such member's item to `ready`, a
    `finding` note on it when one is sent (Send to builder), then its build queued again, in one transaction.
    A plain Retry of a run parked after REVIEW_ROUNDS notes its blockers as a REVIEWED note (`parked_finding`), so
    the next builder reads them as the reviewer's, not the operator's (pack sd:9498).
    Each item must pass the Build's own check once it is ready, so a retried bundle is one the next claim can take.
    The Builds panel and `sd builds build` share it (pack sd:8785).
    `only`, the items a retry names, retries those alone: it must name the lead, whose worktree holds the work,
    and each member it leaves out leaves the bundle (`ALONE`), its item ready and parked (pack sd:9581)."""
    with transaction(connection):
        current = queue_state(connection, build)
        if current["scope"] != SCOPE:
            raise BuildRefused(f"build {build} is not a build")
        # A lead a bundle drop took out (`ALONE`, which only a drop writes on a lead) leads no bundle: its kept
        # members moved under a new lead, and a Retry would resume the branch that holds their commits (sd:13170).
        if current["parent"] is None and _alone(connection, build):
            raise BuildRefused(f"Retry refused: build {build} left its bundle in a drop; press Build on "
                               f"sd:{current['item']}")
        last = current["run"]
        # A drop's kept lead never ran; its worktree is the split's, so a Retry of it held resumes that (review of
        # build/sd-1306). It names the ended run whose work it keeps, and it retries whole.
        resumes = None if last or current["parent"] is not None else _resumable(
            connection, build, current["item"], current["status"])
        if last:
            state = retry_state(connection, last)
        elif resumes and current["status"] in AGAIN and only is None:
            state = {"allowed": True}
        else:
            state = {"allowed": False, "reason": "it never ran" if not resumes or only is None else
                     "it never ran since its bundle drop; Retry it whole"}
        if not state["allowed"]:
            raise BuildRefused(f"Retry refused: {state['reason']}")
        ran = last["id"] if last else resumes[0] if resumes else ""
        ran_row = run(connection, ran) if ran else None
        since = ran_row["asked_since"] if ran_row else None  # its questions, not older ones (sd:10819)
        # A branch the lane holds is the lane's: a Retry would rebuild under an entry that may still merge, as the
        # press retried ended bundle #2292 while its branch sat pending (sd:11050).
        # A drop's kept lead that never ran resumes its own split branch, not the ended run's (`drop_reserve`).
        resumed = last["branch"] if last else branch(build) if resumes else None
        held_by = _lane_holds(connection, resumed)
        if held_by:
            raise BuildRefused(f"Retry refused: the lane holds branch {resumed} ({held_by}); "
                               "wait until its entry ends, or cancel it, then Retry")
        members = _members(connection, build, current["status"])
        if not members:
            raise BuildRefused(f"Retry refused: build run {ran} has no {current['status']} member")
        # Who leaves is read from the members the retried run built (`run`), not from this filtered view: a member
        # whose item moved to done or planning (its blocked build cancelled, `UNBUILT`) or that is done since
        # by another build (sd:9015) is left out too, as one `only` omits, so the split guard reads the branch for
        # its earlier work. A member an operator cancelled on its own (`ALONE`) left already (sd:9222), and one
        # Retry would not end (not `AGAIN`, as a member delivered `done` beside a skipped lead) stays as it is.
        # A drop's kept lead that never ran has no run to read them from: its members in its status are what the
        # split branch holds, so one this Retry omits is marked left out too (review of build/sd-1306).
        # A member its run skipped (`SKIPPED`) left then, its item ready: no Retry parks it (review of sd:11248).
        built = [member for member in (run(connection, last["id"])["members"][1:] if last else [
                     dict(row) for row in connection.execute(
                         "SELECT id, item, status, result FROM build WHERE parent = ? AND status = ? "
                         "AND scope = ? ORDER BY id", (build, current["status"], SCOPE))])
                 if member["status"] in AGAIN and not (member["result"] or "").startswith((ALONE, SKIPPED))]
        # Each status below is the one under a park (sd:11275): Retry lifts a run's park only on what it queues
        # (`_queue_members`), so a member it leaves out keeps its park and its time; one by hand stays, and the
        # press check refuses it.
        items = _under_parks(connection, reads.items_by_ids(
            connection, [current["item"], *(member["item"] for member in members + built)]))
        # A done or planning lead refuses: the claim would lead with a member, on a new branch and worktree.
        if _unbuilt(items, current["item"]):
            raise BuildRefused(f"Retry refused: its lead sd:{current['item']} is {items[current['item']]['status']}")
        if _undesigned(connection, current["item"]):
            raise BuildRefused(f"Retry refused: its lead sd:{current['item']} is a design item with no design; "
                               "its design run comes first, and its members build once it is done")
        if only is not None and current["item"] not in only and {member["item"] for member in members} - set(only):
            raise BuildRefused(f"Retry refused: a retry of part of the bundle names its lead sd:{current['item']}, "
                               f"whose worktree holds its work")
        # A retry that names a planning item would drop it with no word: Build sets it ready (build/sd-1653).
        for number in sorted(only or ()):
            if number in items and items[number]["status"] == "planning":
                raise BuildRefused(f"Retry refused: sd:{number} is planning; Build it to set it ready")
        # A member whose item wants no build (`UNBUILT`) leaves as one `only` omits: a cancelled bundle keeps a
        # member moved to planning in its view, and queueing it refused the whole Retry (pack sd:10113).
        # A member marked design since leaves too: its design run comes first, fresh (review of build/sd-2922),
        # and once that run queued its code row, the member rides that row (lead review of build/sd-2933).
        members = [member for member in members if (only is None or member["item"] in only)
                   and not _unbuilt(items, member["item"]) and not _undesigned(connection, member["item"])
                   and not (work_kind(connection, member["item"]) == DESIGN_KIND
                            and not _current(connection, member))]
        stamp = clock()
        # A dependency inside the bundle (`_inside`, review of build/sd-1306): a lead that waits on its members
        # cannot retry, so they leave and build fresh on their own branch while the lead stays ended; a member
        # that waits on another item of the bundle leaves this Retry, parked.
        ahead, behind = _inside(connection, current["item"],
                                [member for member in members if _current(connection, member)])
        if ahead:
            if finding:  # these build fresh, with no builder to send it to; the lane-failed path refuses it too
                names = ", ".join("sd:" + str(member["item"]) for member in ahead)
                raise BuildRefused(f"Retry refused: its lead sd:{current['item']} waits on {names}, which would "
                                   "build fresh; send the finding once they are done")
            _refuse_in_lane(connection, build, ahead)
            asked = _asked(connection, ahead, since)  # leaves parked, not queued fresh: its question waits (sd:10819)
            _leave(connection, [member for member in ahead if member["item"] in asked], who=who, run=ran, parked=True,
                   note=f"left its bundle: its lead sd:{current['item']} waits on it, and its question waits on "
                        "the operator")
            free = _free(connection, [member for member in ahead if member["item"] not in asked], who=who, run=ran,
                         lead=current["item"])
            fresh = queue(connection, free, who=who) if free else []
            return {"run": ran, "queued": [{"id": row["id"], "item": row["item"], "status": row["status"]}
                                                 for row in fresh]}
        # A member whose question still waits on the operator leaves this Retry, parked, as `behind` does: its
        # builder would only skip it again (sd:10819). The lead stays: its worktree holds the bundle's work, so
        # its own question refuses the Retry, which wrote nothing yet (sd:11146).
        if lead_asked := _asked(connection, [{"item": current["item"]}], since):
            raise BuildRefused(f"Retry refused: its lead sd:{current['item']} waits on question note "
                               f"#{lead_asked[current['item']]}; answer it, then Retry")
        # Every member's question, the ones this Retry leaves out too: a member marked design leaves before this
        # read, and its question must still park it (lead review of build/sd-2933).
        asked = _asked(connection, [member for member in built if member["item"] != current["item"]], since)
        members = [member for member in members if member not in behind and member["item"] not in asked]
        kept = {member["id"] for member in members}
        _refuse_in_lane(connection, build, [member for member in built if member["id"] not in kept])
        for member in [member for member in built if member["id"] not in kept]:
            owns = _current(connection, member)  # read before this row's own write below
            connection.execute("UPDATE build SET status = 'cancelled', ended = ?, result = ? WHERE id = ?",
                               (stamp, f"{ALONE}{who}: {LEFT_OUT}{ran}", member["id"]))
            if not owns:  # a newer build owns the item: its state is that build's, not this bundle's
                continue
            if member["item"] in items and items[member["item"]]["status"] == "blocked":
                transition(connection, member["item"], "ready", who=who,
                           reason=f"left out of a Retry of build run {ran}")
            if _undesigned(connection, member["item"]) and member["item"] not in asked:
                unpark(connection, member["item"])  # the blocked run's park; one by hand stays (sd:12051)
                continue  # ready and unparked: the next press or pickup starts its design run
            why = (f"its question note #{asked[member['item']]} waits on the operator" if member["item"] in asked
                   else "named other items")
            park(connection, member["item"], ("ready",), stamp,
                 f"Build {member['id']} left its bundle: a Retry of build run {ran} by {who} "
                 f"{why}; item parked; Unpark it, then Build it")
        newer = [member for member in members if not _current(connection, member)]
        if newer:
            owner = connection.execute("SELECT id FROM build WHERE item = ? AND scope = ? ORDER BY id DESC "
                                       "LIMIT 1", (newer[0]["item"], SCOPE)).fetchone()["id"]
            raise BuildRefused(f"Retry refused: sd:{newer[0]['item']} has a newer build, build {owner}")
        parked = "" if finding or not last else parked_finding(last.get("detail"))
        how = f"{'Send to builder' if finding else 'Retry'} of build run {ran}"
        return {"run": ran, "queued": _queue_members(connection, members, items, lead=build, who=who,
                                                             finding=finding, parked=parked, how=how, verb="Retry")}


def _under_parks(connection, items: dict) -> dict:
    """`items` (`reads.items_by_ids`), a parked one's status the one its park left (`writes.status_under_park`)."""
    for number, row in items.items():
        if row["status"] == writes.PARKED:
            items[number] = {**dict(row), "status": writes.status_under_park(connection.execute(
                "SELECT status, fields FROM item WHERE id = ?", (number,)).fetchone())}
    return items


def _queue_members(connection, members: list[dict], items: dict, *, lead: int, who: str, finding: str, parked: str,
                   how: str, verb: str) -> list[dict]:
    """Queue each ended bundle member again under `lead`, its item ready and unparked, with the finding or the
    parked run's blockers as a note: Retry's and bundle drop's one path (pack sd:9709)."""
    queued = []
    riding = riders(connection, [member["item"] for member in members])  # queued again together (class pass)
    for member in members:
        unpark(connection, member["item"])  # first, so the status read is the one its run's park left (sd:11275)
        item = reads.items_by_ids(connection, [member["item"]]).get(member["item"]) if member["item"] in items else None
        if item is not None and item["status"] == "blocked":
            transition(connection, member["item"], "ready", who=who, reason=how)
        # The one writer Retry and bundle drop queue an ended code build with: a design item with no design
        # never passes it, whoever calls (class pass, review round 2 of build/sd-2922).
        if _undesigned(connection, member["item"]):
            raise BuildRefused(f"{verb} refused: {_design_first(member['item'])}")
        try:
            _item(connection, member["item"], lead=lead, riding=riding)
        except BuildRefused as refusal:
            raise BuildRefused(f"{verb} refused: {refusal}") from None
        fresh = queue_state(connection, member["id"])["revision"]
        queued.append(requeue(connection, member["id"], expected_revision=fresh, who=who))
        add_note(connection, member["item"], "comment", f"Build {member['id']} queued again by {who}: {how}",
                 harness_session=sessions.harness())
        # After the queue's note, where a lead with no earlier run starts its brief's findings (rounds 14 and 16).
        if finding:
            add_note(connection, member["item"], "comment", FINDING + finding)
        elif parked:
            add_note(connection, member["item"], "comment", REVIEWED + parked)
    return [{"id": row["id"], "item": row["item"], "status": row["status"]} for row in queued]


def drop_plan(connection, item: int) -> dict:
    """Bundle drop (pack sd:9709): what taking `item` out of its ended build bundle moves, or BuildRefused.

    The bundle must be one Retry takes. The kept members are its other open members, under a new lead on a new
    branch and worktree beside the old ones, which keep the dropped item's work and its ignored files: a drop in
    place left those for the kept bundle's next builder (round 13); `drop_reserve` reserves its id. `revision` is
    the lead's, which `drop_writes` checks again before it writes."""
    row = connection.execute("SELECT id, parent, result FROM build WHERE item = ? AND scope = ? "
                             "ORDER BY id DESC LIMIT 1", (item, SCOPE)).fetchone()
    if row is None:
        raise BuildRefused(f"Drop refused: sd:{item} has no build")
    # A lead too: one a drop parked on its question keeps its `ALONE` row as its newest (sd:13170).
    if (row["result"] or "").startswith(ALONE):
        raise BuildRefused(f"Drop refused: sd:{item} left its bundle already; Build it to build it alone")
    lead = row["parent"] or row["id"]
    current = queue_state(connection, lead)
    last = current["run"]
    state = retry_state(connection, last, held=True) if last else {"allowed": False, "reason": "it never ran"}
    # A bundle whose lane entry failed ends `done` with its run `lane_failed`: it drops too, once that entry ended
    # failed or skipped, and the writes hand it back as Fix does, so a lane Retry cannot merge the old branch
    # (sd:12294). Read by key alone: the entry's body moves when the writes hand it back.
    entry = None
    if last and last["outcome"] == "lane_failed" and current["status"] == "done" and last["released_at"]:
        try:
            entry = _failed_entry(connection, last)[0]
        except BuildRefused as refused:
            raise BuildRefused(f"Drop refused: {refused}") from None
    elif not state["allowed"]:
        raise BuildRefused(f"Drop refused: {state['reason']}")
    # A lane entry on another branch holds the item's work (`held_elsewhere`, a hand split's own entry): that
    # entry ships it, so a build of it alone would ship it twice (lead review of build/sd-3059).
    if held_elsewhere(connection, item, last["branch"]):
        raise BuildRefused(f"Drop refused: a lane entry on another branch holds sd:{item}'s work; let it end first")
    # A run or live teammate holding the dropped item owns it: the question path parks it past the queue that
    # refused it, so the drop refuses before any write (ruling round of sd:13170).
    if holder := _held(connection, item):
        raise BuildRefused(f"Drop refused: {holder}")
    members = _members(connection, lead, current["status"])
    # A lane-failed bundle's rows all stay `done`, whatever its items did since: a member taken to planning and
    # back kept its row and replayed its old commits. Its members are the ones Fix sends back, in_progress and no
    # newer build's (`_send_back_candidates`), the lead too, none a hand split moved to an entry of its own; and
    # its lead when done, the way out of a bundle whose lead landed by hand (class pass of pack sd:12143). The lead
    # takes the members' test: kept whatever it did since, it replayed its commits (lead review of build/sd-3059).
    if entry is not None:
        done_lead = _done(_under_parks(connection, reads.items_by_ids(connection, [current["item"]])),
                          current["item"])
        members = [member for member in members if done_lead and member["id"] == lead] + [
            member for member in _send_back_candidates(connection, dict(last))
            if not held_elsewhere(connection, member["item"], last["branch"])]
    # A done lead's own transition cancels its blocked row (`cancel_unwanted_blocked`) and leaves its members
    # blocked: the bundle ended blocked, so its members are the lead and the blocked rows. A cancelled member row
    # is not one: its item went to planning (and maybe back) after the run (lead review).
    if current["status"] == "cancelled" and _done(_under_parks(connection, reads.items_by_ids(
            connection, [current["item"]])), current["item"]):
        # With no blocked row left, a cancelled member cannot say which way it went, so none is kept: the drop
        # refuses below and writes nothing.
        members = [member for member in members if member["id"] == lead] + _members(connection, lead, "blocked")
    if row["id"] not in {member["id"] for member in members}:
        raise BuildRefused(f"Drop refused: sd:{item} is not a {current['status']} member of build {lead}")
    # Each status under its park (sd:11275): a member parked from planning read `parked`, was kept, and the
    # queue refused the drop on its park (class pass of pack sd:12143).
    items = _under_parks(connection, reads.items_by_ids(connection, [member["item"] for member in members]))
    # Nor is one a lane entry elsewhere holds kept, in any bundle: its commits ship with that entry.
    kept = [member for member in members if member["id"] != row["id"]
            and (member["item"] not in items or items[member["item"]]["status"] not in UNBUILT)
            and not held_elsewhere(connection, member["item"], last["branch"])]
    # As Retry: a done lead kept as the parent would not lead the claim, which would start a member's own branch
    # and skip the cherry-picked one (round 2). Dropping the lead itself is the way out.
    if row["id"] != lead and _done(items, current["item"]):
        raise BuildRefused(f"Drop refused: its lead sd:{current['item']} is done")
    # A kept member whose question since the run's claim still waits on the operator is set aside, parked, as
    # Retry leaves it out (`_asked`, sd:10819): kept, it queued fresh past its question (sd:13170).
    asked = _asked(connection, kept, run(connection, last["id"])["asked_since"]) if last else {}
    kept = [member for member in kept if member["item"] not in asked]
    if not kept:
        raise BuildRefused(f"Drop refused: sd:{item} is the only open item of build {lead} that waits on no "
                           f"question; Retry or cancel it")
    # A design ships with code (`design_only_delivery`): one dropped builds alone, and a kept bundle of designs
    # alone leads one; either run blocks at delivery (review of sd:10096). A done design builds no more,
    # and dropping a done lead is the way to the kept commits once main delivers it (`done` below).
    if aboard(connection, [item]) and not _done(items, item):
        raise BuildRefused(f"Drop refused: sd:{item} is a design, which ships with its bundle's code; "
                           f"move it to planning to take it out")
    if aboard(connection, [member["item"] for member in kept]) == {member["item"] for member in kept}:
        raise BuildRefused(f"Drop refused: build {lead} keeps only design items without sd:{item}, and a design "
                           f"ships with code; Retry or cancel it")
    # A kept member marked design since has no design: its design run comes first, never this code bundle
    # (review round 2 of build/sd-2922). Retry of the bundle leaves it out; then drop.
    for member in kept:
        if _undesigned(connection, member["item"]):
            raise BuildRefused(f"Drop refused: {_design_first(member['item'])}")
    # As Retry: a kept member whose item a newer build owns would resume this older branch over that work.
    for member in kept:
        if not _current(connection, member):
            owner = connection.execute("SELECT id FROM build WHERE item = ? AND scope = ? ORDER BY id DESC "
                                       "LIMIT 1", (member["item"], SCOPE)).fetchone()["id"]
            raise BuildRefused(f"Drop refused: sd:{member['item']} has a newer build, build {owner}")
    # The kept work stays in the run's repository: a kept item moved since would queue where no claim resumes it,
    # as the claim blocks a member away from its bundle's work (round 24).
    for member in kept:
        now = items[member["item"]]["repo"] if member["item"] in items else None
        if now is None or not paths.same(now, last["repo"]):
            raise BuildRefused(f"Drop refused: sd:{member['item']} moved to {now or 'no repository'}, away from "
                               f"build run {last['id']}'s work in {last['repo']}; move it back first")
    # The kept work is in the new worktree on the machine that ran the run, not on the repo's lane as it reads now:
    # the drop runs there, and the new lead, which never ran, must route there (round 12). A lane moved since would
    # claim it elsewhere, fresh.
    ran_on = run_host(last["owner"])
    if ran_on not in lane_hosts(connection):
        raise BuildRefused(f"Drop refused: build run {last['id']} ran on {ran_on or 'the hub'}; "
                           f"drop it on {ran_on or 'the hub'}")
    lane = connection.execute("SELECT repo.lane_host FROM repo WHERE repo.path = ?", (last["repo"],)).fetchone()
    # Routed as the ended bundle: one the hub built for a satellite's lane builds on the hub again (sd:10319).
    claims = _route(connection, lane["lane_host"] if lane else None, lead)
    if claims != lane_of(connection, ran_on):
        raise BuildRefused(f"Drop refused: its kept items would build on {claims or 'the hub'}, but build run "
                           f"{last['id']} ran on {ran_on or 'the hub'}, which holds their work; Retry it whole")
    # Every item the bundle built that is not kept, as Retry reads who leaves from the run's membership: a member
    # cancelled out before (`ALONE`, round 3) or moved to planning (`UNBUILT`, round 8). Its commits stay on the old
    # branch, and the split must not carry them. Nor a done member's: reopened before enqueue, its replayed
    # `Closes:` would close it again (pack sd:9863 review).
    built = [one["item"] for one in connection.execute(
        "SELECT item FROM build WHERE (id = ? OR parent = ?) AND scope = ?", (lead, lead, SCOPE))]
    # The stored repo is a key (`~/...`); git needs the disk path, as `Supervisor` expands it (round 3).
    repo, work = paths.expand(last["repo"]), Path(last["work_path"])
    states = _under_parks(connection, reads.items_by_ids(connection, built))
    return {"item": item, "build": row["id"], "lead": lead, "kept": kept, "run": last["id"],
            "aside": sorted(set(built) - {member["item"] for member in kept} | {item}), "built": sorted(set(built)),
            # A done member's commits stay aside only once the base delivers it (`sd_bundle_drop`, sd:10021);
            # so do a dropped done item's: a kept commit may need them (review of sd:10096).
            "done": sorted(one for one in set(built) - {member["item"] for member in kept}
                           if one in states and states[one]["status"] == "done"),
            "revision": current["revision"], "repo": str(repo), "work": str(work), "branch": last["branch"],
            "lane_entry": entry}


def _failed_entry(connection, last: dict) -> tuple[str, dict]:
    """The lane entry a `lane_failed` run's detail names, and its key, as Fix reads it: failed or skipped, or
    cancelled, as closing a done lead cancels its entry (`writes.cancel_done_lane`), which a lane Retry may still
    take at its head; one handed back already refuses (class pass of pack sd:12143)."""
    named = LANE_ENTRY.match(last["detail"] or "")
    return _lane_entry(connection, last["branch"], named.group(1) if named else None, actor="Drop",
                       takes=("failed", "skipped", "cancelled"))


def drop_reserve(connection, plan: dict) -> dict:
    """`plan` with its new lead: the drop queues the kept items as fresh rows under it, so the ended run keeps its
    members by `parent` (round 10). Its id names the branch and worktree the split makes, so it is reserved by a
    committed row before the split: a predicted `MAX(id) + 1` went to a build queued meanwhile, whose branch and
    worktree the refused drop's undo then removed (round 14). `drop_writes` makes the row the lead; a drop that
    does not commit deletes it (`drop_release`)."""
    with transaction(connection):
        new = connection.execute(
            "INSERT INTO build (role, status, scope, result) VALUES ('author', 'cancelled', ?, ?)",
            (RESERVED, f"reserved by a bundle drop of sd:{plan['item']}")).lastrowid
    return {**plan, "new_lead": new, "new_work": str(worktree(plan["repo"], new, root=Path(plan["work"]).parent)),
            "new_branch": branch(new)}


def drop_release(connection, plan: dict) -> None:
    """Delete the row `drop_reserve` made for a drop that did not commit."""
    with transaction(connection):
        connection.execute("DELETE FROM build WHERE id = ? AND scope = ?", (plan["new_lead"], RESERVED))


def drop_writes(connection, plan: dict, *, who: str, note: str, left: str) -> list[dict]:
    """Bundle drop's writes, once its branch holds the kept commits alone (pack sd:9709), in one transaction: the
    dropped member leaves its bundle (`ALONE`), the kept members queue as fresh rows under the new lead with `note`
    as the finding, and the dropped item queues alone as a fresh build, `left` noted on it. Each queued build,
    the kept first."""
    with transaction(connection):
        # The whole plan, read again: a kept member moved during the split (to planning and back, its build
        # cancelled) leaves the lead's revision as it was, and would queue again (round 10).
        if drop_plan(connection, plan["item"]) != {key: plan[key] for key in plan if key not in RESERVED_KEYS}:
            raise BuildRefused(f"Drop refused: build {plan['lead']} changed since the drop read it; drop again")
        stamp, lead, gone = clock(), plan["new_lead"], plan["build"]
        if plan["lane_entry"]:
            _hand_back(connection, *_failed_entry(connection, run(connection, plan["run"])), plan["run"], who=who,
                       by="Drop", stamp=stamp)
        connection.execute("UPDATE build SET status = 'cancelled', ended = ?, result = ? WHERE id = ?",
                           (stamp, f"{ALONE}{who}: {DROPPED_ALONE}{plan['run']}", gone))
        # The old rows stay in the ended run's bundle, cancelled out of it (`ALONE`) at the count of its last run,
        # which `run` and the sweep read; fresh rows queue under the reserved lead, and a claim takes a lead that
        # counts a run as its own bundle (`_bundle`). No run row backs the count.
        members: list[dict] = []
        for member in plan["kept"]:
            connection.execute("UPDATE build SET status = 'cancelled', ended = ?, result = ? WHERE id = ?",
                               (stamp, f"{ALONE}{who}: {DROPPED}{plan['run']}", member["id"]))
            if not members:  # the reserved row becomes the lead
                made = connection.execute(
                    "UPDATE build SET item = ?, lane = 'parallel', budget_minutes = ?, scope = ?, run_count = 1, "
                    "result = NULL WHERE id = ? AND scope = ?", (member["item"], BUDGET_MINUTES, SCOPE, lead, RESERVED))
                if made.rowcount != 1:
                    raise BuildRefused(f"Drop refused: the reserved build {lead} is gone; drop again")
                members.append({"id": lead, "item": member["item"]})
                continue
            cursor = connection.execute(
                "INSERT INTO build (item, role, status, parent, lane, budget_minutes, scope, run_count) "
                "VALUES (?, 'author', 'cancelled', ?, 'parallel', ?, ?, 1)",
                (member["item"], lead, BUDGET_MINUTES, SCOPE))
            members.append({"id": int(cursor.lastrowid), "item": member["item"]})
        items = reads.items_by_ids(connection, [plan["item"], *(member["item"] for member in members)])
        how = DROP_HOW.format(item=plan["item"]) + plan["run"]
        # A lane-failed bundle's items wait in_progress for Fix, where a blocked bundle's wait blocked (sd:12294).
        # A run's park is lifted first, as `_queue_members` lifts it, so the status read is the one it left: read
        # raw, a parked member stayed in_progress and the queue refused the drop (class pass of pack sd:12143).
        for member in members if plan["lane_entry"] else ():
            unpark(connection, member["item"])
            if member["item"] in items and connection.execute(
                    "SELECT status FROM item WHERE id = ?", (member["item"],)).fetchone()[0] == "in_progress":
                transition(connection, member["item"], "ready", who=who, reason=how)
        items = reads.items_by_ids(connection, list(items))
        queued = _queue_members(connection, members, items, lead=lead, who=who, finding=note, parked="",
                                how=how, verb="Drop")
        # Each item the drop leaves off the kept branch ends ready, its old branch cleared, so the next build takes
        # it on its own: dropped members sat in_progress on the old branch for days (pack sd:10167). A branch
        # the operator named since stays theirs; a done one keeps its record. One a newer build or a
        # live teammate owns (`_ours`) is left, whatever its branch field says (review of build/sd-1654).
        marks, held = ", ".join("?" for _ in plan["aside"]), set()
        # A member set aside whose question since the run's claim still waits on the operator parks, as Retry
        # parks one (`_asked`, sd:10819): set ready and unparked, auto-pickup built it before the answer, as the
        # enqueue had blocked it for that question (class pass of pack sd:12143).
        # The dropped item too: it parks, not queued alone past its question (sd:13170).
        questions = _asked(connection, [{"item": one} for one in plan["aside"]],
                           run(connection, plan["run"])["asked_since"])
        # Each is taken by id, whatever its branch field says: one whose branch the operator cleared or
        # renamed kept its row as the old bundle's, unparked, and the dropped one queued past its question
        # (sd:13170). `_ours` and `held_elsewhere` below leave one another build or entry owns.
        for row in connection.execute(
                f"SELECT id, status, branch FROM item WHERE id IN ({marks}) AND status != 'done'",
                plan["aside"]).fetchall():
            # One a lane entry on another branch holds is that entry's: left as it is (lead review of
            # build/sd-3059), as one a newer build or a live teammate owns.
            if row["id"] != plan["item"] and (not _ours(connection, row["id"], plan["lead"])
                                              or held_elsewhere(connection, row["id"], plan["branch"])):
                continue
            # A run's park is lifted to read the status it left, and set again from ready (sd:11275).
            lifted = unpark(connection, row["id"])
            # Under a park by hand, which stays, the move lands under it, as `_leave` moves one.
            status = writes.status_under_park(connection.execute(
                "SELECT status, fields FROM item WHERE id = ?", (row["id"],)).fetchone())
            # A member off the bundle's branch that waits blocked was blocked by hand: the block stays, and
            # no question parks it; its row still leaves (ruling round of sd:13170).
            by_hand = row["id"] != plan["item"] and row["branch"] != plan["branch"] and status == "blocked"
            if status in ("in_progress", "blocked") and not by_hand:
                transition(connection, row["id"], "ready", who=who, reason=how)
            if row["id"] in questions and not by_hand:
                held.add(row["id"])
                park(connection, row["id"], ("ready",), stamp,
                     f"Left its bundle in a {how}: its question note #{questions[row['id']]} waits on the operator; "
                     "item parked; Unpark it, then Build it")
            elif lifted and row["id"] != plan["item"]:
                park(connection, row["id"], ("ready",), stamp)
            # Its row leaves the bundle with it, whatever its status: left, a stale blocked build showed in
            # today.builds for an item set aside ready (sd:12977), and a cancelled or done one, the lead's too,
            # kept it in the bundle, so Build retried the old branch with the kept items' commits (sd:13170).
            connection.execute("UPDATE build SET status = 'cancelled', ended = ?, result = ? WHERE item = ? "
                               f"AND (id = ? OR parent = ?) AND scope = ? AND COALESCE(result, '') NOT LIKE '{ALONE}%'",
                               (stamp, f"{ALONE}{who}: {DROPPED}{plan['run']}", row["id"], plan["lead"],
                                plan["lead"], SCOPE))
            if row["branch"] == plan["branch"]:  # a branch the operator named since is theirs
                set_item_fields(connection, row["id"], branch=None)
        # A done lead leaves its bundle and nothing more: there is nothing left to build (pack sd:9863).
        if _done(items, plan["item"]):
            return queued
        if plan["item"] in held:  # parked above with its question's note: no build until it is answered
            add_note(connection, plan["item"], "comment", left)
            return queued
        unpark(connection, plan["item"])
        if connection.execute("SELECT status FROM item WHERE id = ?", (plan["item"],)).fetchone()[0] == "blocked":
            transition(connection, plan["item"], "ready", who=who, reason=how)
        add_note(connection, plan["item"], "comment", left)
        alone = queue(connection, [plan["item"]], who=who)  # alone: `queue_row` reads `DROPPED_ALONE`
        return queued + [{"id": row["id"], "item": row["item"], "status": row["status"]} for row in alone]


def _ours(connection, item: int, lead: int) -> bool:
    """Whether build `lead`'s bundle still owns `item`: no newer build of it stands (`_current`) and no run or
    live teammate holds it (`_held`)."""
    row = connection.execute("SELECT id, item FROM build WHERE item = ? AND (id = ? OR parent = ?) "
                             "AND scope = ? ORDER BY id DESC LIMIT 1", (item, lead, lead, SCOPE)).fetchone()
    return row is not None and _current(connection, dict(row)) and _held(connection, item) is None


def drop_committed(connection, plan: dict) -> bool:
    """Whether `drop_writes` of `plan` committed: its dropped member reads cancelled out of this run's bundle. An
    interrupt after the commit must keep the branch the queued builds read (round 7)."""
    row = connection.execute("SELECT status, result FROM build WHERE id = ?", (plan["build"],)).fetchone()
    return (row is not None and row["status"] == "cancelled"
            and (row["result"] or "").endswith(f"{DROPPED}{plan['run']}"))


def left(connection, branch: str, items) -> set[int]:
    """Of `items`, each a member an operator cancelled on its own (`ALONE`) out of the build bundle whose run
    published `branch` (`branch_run`). A lane entry on that branch neither closes nor demands one, whatever its
    commits, title or body say: an older run's `Closes:` trailer may still cite it (review rounds 4 and 5 of sd:9222).
    The branch names the bundle whichever member the entry claims first, and a fresh build of the member elsewhere
    is another bundle and another branch; an entry on any other branch reads nothing here. The lead counts too: a
    bundle drop cancels it out (`ALONE`) when it leaves its branch (pack sd:9709, round 14)."""
    run = branch_run(connection, branch) if branch else None
    if run is None:
        return set()
    wanted = set(items)
    return {row["item"] for row in connection.execute(
        f"SELECT item FROM build WHERE (id = ? OR parent = ?) AND scope = ? "
        f"AND COALESCE(result, '') LIKE '{ALONE}%'",
        (run["build"], run["build"], SCOPE)) if row["item"] in wanted}


def left_out(connection, lead: int) -> list[tuple[int, int]]:
    """`(item, run)` of each member of build `lead` a subset Retry left out (`LEFT_OUT`), `run` the number of the
    run that Retry retried: what the branch and worktree held when the next run started may hold that item's
    work (pack sd:9581)."""
    left = []
    for row in connection.execute(
            "SELECT item, result FROM build WHERE parent = ? AND scope = ? AND result LIKE ? ORDER BY id",
            (lead, SCOPE, f"{ALONE}%: {LEFT_OUT}%")):
        # A run of another build, the ended run a drop's kept lead keeps the work of, reads as run 0: the
        # lead's first run is the first after the Retry (review of build/sd-1306).
        retried = connection.execute("SELECT run FROM runner_run WHERE id = ? AND build = ?",
                                     (row["result"].rsplit(LEFT_OUT, 1)[1], lead)).fetchone()
        left.append((row["item"], retried["run"] if retried else 0))
    return left


def left_mark(connection, lead: int) -> str:
    """The tail a member leaving build `lead`'s bundle on its own (`ALONE`) ends its result with, ": LEFT_OUT<run>"
    of the lead's latest run, so the next run's split check reads the branch for its commits, as after a subset
    Retry; "" when the lead never ran (round 21)."""
    ran = connection.execute("SELECT id FROM runner_run WHERE build = ? ORDER BY run DESC LIMIT 1",
                             (lead,)).fetchone()
    return f": {LEFT_OUT}{ran['id']}" if ran else ""


def split(connection, lead: int) -> str:
    """Where build `lead` stands after its latest subset Retry (pack sd:9581): "" when none left a member out;
    "unread" until a run after it checked its branch; "clear" once one found no earlier work there (it recorded
    its start head, `base_head`); "held" once one found some (its detail carries SPLIT). Held is for good: a rebase
    or rebuild gives the earlier changes new ids, so no later git state proves them gone."""
    left = left_out(connection, lead)
    if not left:
        return ""
    runs = connection.execute("SELECT detail, base_head FROM runner_run WHERE build = ? AND run > ?",
                              (lead, max(run for _, run in left))).fetchall()
    if any(SPLIT in (run["detail"] or "") for run in runs):
        return "held"
    return "clear" if any(run["base_head"] for run in runs) else "unread"


def _current(connection, member: dict) -> bool:
    """Whether no newer build of bundle `member`'s item stands, open, blocked or delivered: only then may this
    bundle write the item's status or parking; a newer build owns them otherwise (pack sd:9581). A newer one
    that ended before it ever ran (cancelled, or a refused press) owns nothing, so the older bundle, whose
    branch holds the item's work, may retry it (sd:9788); one cancelled after it ran keeps newer work in its
    worktree, and owns the item (review round 3)."""
    return connection.execute(f"SELECT 1 FROM build WHERE item = ? AND scope = ? AND id > ? "
                              f"AND NOT (status IN {AGAIN} AND run_count = 0)",
                              (member["item"], SCOPE, member["id"])).fetchone() is None


def split_held(connection, item: int, selected: Collection[int] = (), *, moved: Collection[int] = ()) -> bool:
    """Whether the build bundle Build reads for `item` (`_retry_row`) is held after a split (`split`): Build takes
    it fresh, blocked as it is, on a new branch; Retry refuses that bundle (pack sd:9581). The same row Retry
    would take, not merely the newest, which may be a cancelled build (review of sd:9788), read with the Build's
    `selected` items when it has some, so a bundle the press narrowed to is the one read (build/sd-1654)."""
    row = _retry_row(connection, item, selected, moved=moved)
    return (row is not None and row["status"] in AGAIN and not _alone(connection, row["id"])
            and split(connection, row["parent"] or row["id"]) == "held")


def queued_members(connection, lead: int) -> list[tuple[int, int]]:
    """`(build, item)` of each queued member of a build `lead`: what a cancel of the queued lead cancels and
    parks with it, and what its confirm names (sd:9222)."""
    return [(row["id"], row["item"]) for row in connection.execute(
        "SELECT id, item FROM build WHERE parent = ? AND status = 'queued' AND scope = ? ORDER BY id",
        (lead, SCOPE))]


def blocked_members(connection, lead: int) -> list[tuple[int, int]]:
    """`(build, item)` of each blocked member still in build `lead`'s bundle (`_in_group`): what a cancel of
    the blocked lead ends with it, so one verb releases a stale blocked bundle and no member leaves it on its own
    (`ALONE`), which would refuse its branch's enqueue (sd:11049)."""
    return [(row["id"], row["item"]) for row in connection.execute(
        "SELECT id, item FROM build WHERE parent = ? AND status = 'blocked' AND scope = ? "
        f"AND {_in_group()} ORDER BY id", (lead, SCOPE))]


def _alone(connection, build: int) -> bool:
    """Whether an operator cancelled this bundle member on its own (`ALONE`)."""
    row = connection.execute("SELECT result FROM build WHERE id = ?", (build,)).fetchone()
    return row is not None and (row["result"] or "").startswith(ALONE)


def _done(items: dict, item: int) -> bool:
    return item in items and items[item]["status"] == "done"


def _unbuilt(items: dict, item: int) -> bool:
    """Whether `item` wants no build (`UNBUILT`): done, or back in planning (pack sd:10113)."""
    return item in items and items[item]["status"] in UNBUILT


def queue_again(connection, items: list[int], *, who: str, finding: str = "",
                expected_branch: str | None = None) -> list[dict]:
    """`sd builds build`: an item whose latest build bundle ran and ended blocked or cancelled is Retry of that
    bundle (`retry`, its builds and worktree kept); one whose lane entry failed is Fix (`lane_fix`, pack sd:8791);
    every other item is the Build (`queue`), a `planning` one set ready first: the one verb that starts a
    build, so a task just filed builds with no status step (sd:9063). One transaction, so one refusal writes
    nothing, the ready step included (pack sd:8785).
    A `finding` is Send to builder (pack sd:8792): a Retry's or Fix's builder reads it, and a fresh build's builder
    reads it from the note written after its queue note (sd:10320).
    `expected_branch` is the branch the caller read: every build the press queued must build on it, each
    selected item among them, read in the write's transaction, or the press refuses and writes nothing
    (sd:10897, `_bound`)."""
    if not items or len(set(items)) != len(items) or any(type(item) is not int for item in items):
        raise BuildRefused("select one or more distinct items")
    finding = finding.strip()
    with transaction(connection):
        # A press lifts a build's park on each named item first, as Retry and the Build do, so every read below
        # sees the status its run left (sd:11275); a park by hand stays, and the Build's check refuses it.
        for item in items:
            unpark(connection, item)
        # A pressed member moved to another repository leaves its bundle before any read below, so each of them
        # (`_retry_row`, `_part`, `retry`) reads one bundle, not the press's and the Retry's (review of build/sd-3336).
        # Only these count as named moved members in the part reads below (`_part`): a member that left before
        # this press is no part of what it names (review of build/sd-3418).
        detached = {item for item in items if _leave_moved(connection, item, who=who)}
        leads, fixes, fresh = [], [], []
        held: set[int] = set()
        # Left behind by a hand split of a lane-failed bundle, each with that bundle's branch (sd:12374).
        split_off: dict[int, str] = {}
        # Each lane-failed run this press split, and every member of its bundle: the split settled each, so a
        # later one of them is done, whatever the order (review of build/sd-1306).
        freed: dict[str, set[int]] = {}
        for item in items:
            # The split this press made settled it: `_free` queued it if it waits on nothing, and the lead stays
            # lane_failed for Fix. Read before `alone`, which the split itself sets (review of build/sd-1306).
            if any(item in done for done in freed.values()):
                continue
            row = _retry_row(connection, item, items, moved=detached)
            # A member cancelled on its own left its bundle: building it is a fresh Build, not the bundle's Retry.
            # A lead too: a drop that parks it on its question leaves no newer row than its `ALONE` one (sd:13170).
            alone = row is not None and _alone(connection, row["id"])
            lead = row and (row["parent"] or row["id"])
            state = queue_state(connection, lead) if lead else None
            # A bundle whose lane entry failed is the panel's Fix when its check passes (pack sd:8791); a state Fix
            # refuses, such as an item moved back to ready, is a fresh Build with that Build's own check.
            # A member that left the bundle (`alone`) is a fresh Build, never the bundle's Fix (review of build/sd-1306).
            if state and not alone and (state["run"] or {}).get("outcome") == "lane_failed":
                # The members its lead waits on leave first, so they build on their own (review of build/sd-1306).
                sent = _sent_back(connection, state["run"])
                ahead = _inside(connection, sent[0]["item"], sent)[0] if sent else []
                if ahead:
                    # Refuse before `_free` writes, as `retry` does (lead triage of build/sd-1306): a finding has
                    # no builder to go to, and only the lead or a member it waits on frees what it needs.
                    lead_item = sent[0]["item"]
                    names = ", ".join("sd:" + str(member["item"]) for member in ahead)
                    if finding:
                        raise BuildRefused(f"--finding goes to a Retry or a Fix; its lead sd:{lead_item} waits on "
                                           f"{names}, which would build fresh; send the finding once they are done")
                    # The selection, not this item, decides: with the lead or a member it waits on in it, the
                    # split settles every selected member of the bundle (review of build/sd-1306).
                    if not set(items) & {lead_item, *(member["item"] for member in ahead)}:
                        raise BuildRefused(f"its lead sd:{lead_item} waits on {names}; Build sd:{lead_item} or "
                                           f"{names} to build those first, then Fix the bundle once they are done")
                    # A lane entry sent back to the lane is the lane's again: the bundle's PR may still merge, so
                    # no member leaves it, as Fix reads it (`_lane_entry`, review of build/sd-1306).
                    entry = LANE_ENTRY.match(state["run"]["detail"] or "")
                    _lane_entry(connection, state["run"]["branch"], entry.group(1) if entry else None, actor="Build")
                    fresh += _free(connection, ahead, who=who, run=state["run"]["id"], lead=lead_item)
                    freed[state["run"]["id"]] = {member["item"] for member in sent}
                    continue
                try:
                    members = lane_fix_check(connection, state["run"]["id"])[0]
                except BuildRefused:
                    members = []
                    # A member of it left after a hand split (`split_left`): this item builds fresh on a new
                    # branch, as Fix's refusal names. A member that waits holds only itself: its own press
                    # refuses with its wait (lead review round 5 of sd:12374).
                    if (away := split_left(connection, item, items)) is not None:
                        split_off[item] = away
                    elif _waiting(connection, _sent_back(connection, state["run"])):
                        raise  # a Fix that waits on a dependency is no fresh Build either
                if item in [member["item"] for member in members]:
                    fixes += [] if state["run"] in fixes else [state["run"]]
                    continue
            # A build cancelled before any claim, or one the claim refused (`_refuse`), never ran: no worktree to
            # resume, so it is a fresh Build, as the dashboard's "it never ran" hint says. A bundle may end mixed
            # (`enqueued` marks a delivered member done): `retry` takes only members in the lead's status, so the
            # item's own build must be in it, or Retry would requeue the lead's items and not this one.
            # A skipped lead of a run still in the lane is no ended bundle: the run holds it no longer (sd:8960).
            # Its branch may hold a left item's work: a fresh Build, new branch.
            if split_held(connection, item, items, moved=detached):
                fresh.append(item)
                held.add(item)  # `queue` takes it blocked as it stands: no question holds it (lane review)
                continue
            # A drop's kept lead never ran, and its Retry resumes the split branch (`retry`, review of build/sd-1306).
            if (state and state["status"] in AGAIN and row["status"] == state["status"] and not alone
                    and (state["run"] is not None
                         or _resumable(connection, lead, state["item"], state["status"]) is not None)
                    and not (state["run"] and state["run"]["outcome"] is None and state["run"]["step"] in LANE_STEPS)
                    # A removed repository's run (sd:2581) has no old work to resume: Retry refuses it, so a fresh
                    # Build (lane review of sd:12519).
                    and not _detached(state["run"])
                    # The pressed item or the lead moved to another repository since: the claim refuses the old
                    # work, so a fresh Build where it reads now (sd:13070). A moved member the press does not name
                    # leaves the bundle at the claim, so Retry stands (review of build/sd-3336).
                    and _in_work_repo(connection, lead, state["status"], retry=item, named=True)
                    and not _undesigned(connection, item)
                    # A lead with a newer build (its design run queued its code row) owns the lead; Retry
                    # refuses, so the member builds fresh (lead review of build/sd-2933).
                    and _current(connection, {"id": lead, "item": state["item"]})
                    # Under its park (sd:11275), as Retry reads it: a lead parked from planning routed the
                    # member into a Retry that refused it (class pass of pack sd:12143).
                    and not (_unbuilt(lead_items := _under_parks(connection, reads.items_by_ids(
                                 connection, [state["item"]])), state["item"])
                             and not (state["item"] in items and lead_items[state["item"]]["status"] == "planning"))):
                leads += [] if lead in leads else [lead]
            else:
                fresh.append(item)
        # The plan, read before any Retry writes: each lead's part (`_part`, the rule `_retry_takes` read), and a
        # named item a whole-bundle Retry takes goes with it, not fresh, or the press queues it twice and refuses
        # with a cause it made itself (lane cases 1 and 3, review of build/sd-1654).
        parts: dict[int, set[int] | None] = {}
        named: dict[int, set[int]] = {}
        for lead in leads:
            state = queue_state(connection, lead)
            parts[lead] = _part(connection, lead, state["status"], items, detached)
            takes = {member["item"] for member in _open_members(connection, lead, state["status"])}
            fresh = [item for item in fresh if parts[lead] is not None or item not in takes]
            # The selected items this Retry takes, read before it writes: the part it names, or the whole bundle's
            # open members; a done one it skips (review of build/sd-1654).
            part = parts[lead]
            named[lead] = set(items) & takes & (takes if part is None else part)
        # A design item with no design runs a design run first (`queue`), which reads no finding, and its code
        # build's window opens after that: the finding would be lost unsaid (lane review of build/sd-1782).
        drafts = [item for item in fresh if work_kind(connection, item) == DESIGN_KIND
                  and draft_design(connection, item) is None] if finding else []
        if drafts:
            raise BuildRefused(f"--finding: {', '.join(f'sd:{item}' for item in drafts)} would start a design run, "
                               "which reads no finding; note it on the item for the design, or build without it")
        # A named planning item is set ready first, as a fresh Build sets one: Retry leaves a planning member out,
        # and the press then queued only the rest (review of build/sd-1653).
        from .workflow import change_status, item_state
        for item in sorted({item for lead in leads for item in named[lead]}):
            state = item_state(connection, item)
            if state["item"]["status"] == "planning":
                change_status(connection, item, "ready", who=who, expected_revision=state["revision"])
        # One named item is the row's Retry of its whole bundle; two or more name the part to retry (pack sd:9581).
        queued = []
        for lead in leads:
            ended = queue_state(connection, lead)["status"]
            built = retry(connection, lead, who=who, finding=finding, only=parts[lead])["queued"]
            # Every selected item is built or the press refuses, read from what Retry queued, not predicted: its
            # split (`_inside`) frees only the members the lead waits on, each that waits on nothing, or parks a
            # member that waits on bundle work (class pass, review of build/sd-1742). The lead alone is excused:
            # a Build of it frees what it waits on, as Retry of its row does. The refusal undoes Retry's writes.
            lead_item = queue_state(connection, lead)["item"]
            # A Retry that freed only what the lead waits on leaves the lead and its other members ended, together:
            # a selected one of those builds with the lead's next Retry, once that work is done, so the press goes
            # ahead and says so on the item (lane review of build/sd-1654, build.py:1327).
            waits = {member["item"] for member in _members(connection, lead, ended)} if built and queue_state(
                connection, lead)["status"] == ended else set()
            for item in sorted(named[lead] & waits - {lead_item}):
                add_note(connection, item, "comment",
                         f"Build by {who} built sd:{', sd:'.join(str(entry['item']) for entry in built)} first: "
                         f"its lead sd:{lead_item} waits on that work; Build sd:{item} again once it is done")
            for item in sorted(named[lead] - {entry["item"] for entry in built} - {lead_item} - waits):
                names = ", ".join(f"sd:{entry['item']}" for entry in built) or "no item now"
                # The item that waits builds only once what it waits on is done: a Build of the lead alone first
                # parks it or frees it waiting, and its next Build refuses until then (sd:12759).
                waiter = connection.execute("SELECT * FROM item WHERE id = ?", (item,)).fetchone()
                if wait := waiting_on(connection, waiter):
                    # The lead's Build starts what this Retry would build (`built`, the lead with it), so it is
                    # named whenever the wait reaches one of those through open items (`_needed`), whatever the
                    # chain: C may wait on a member the Retry builds, not on the lead (lane review of
                    # build/sd-3300, build.py:1751). Each open item between that waits on those is named in turn.
                    first = ""
                    starts = {entry["item"] for entry in built} | {lead_item}
                    if starts & (needed := _needed(connection, [item])):
                        between = ", ".join(f"sd:{other}" for other in sorted(needed - starts)
                                            if starts & _needed(connection, [other]))
                        first = (f"Build its lead sd:{lead_item} alone first, then "
                                 + (f"{between} once what it waits on is done, then " if between else ""))
                    raise BuildRefused(f"sd:{item} would stay unbuilt: a Retry of its bundle builds only {names}, "
                                       f"and sd:{item} {wait}; {first}Build sd:{item} once that is done")
                raise BuildRefused(f"sd:{item} would stay unbuilt: a Retry of its bundle builds only {names}; "
                                   f"Build its lead sd:{lead_item} alone first, then Build sd:{item}")
            queued += built
        for run in fixes:
            fixed = lane_fix(connection, run["id"],
                             finding or f"the lane entry failed; fix what it names: {run['detail']}"[:2000], who=who)
            queued += [{"id": member["id"], "item": member["item"], "status": "queued"}
                       for member in _members(connection, run["build"], "queued") if member["item"] in fixed]
        if fresh:
            for item in fresh:
                state = item_state(connection, item)
                # A finding for an in_progress item (a lane-failed one Fix cannot take) sets it ready here, in
                # the press's transaction: set ready by hand first, auto-pickup queued it without the finding
                # (sd:12051). `queue` still refuses one a build owns or a run holds, and that undoes this. Its
                # lane entry or open pull request holds its work: a fresh build from main is empty (sd:11980).
                # A split-off item's own work is held the same way, finding or not: its open pull request, a
                # live lane entry on any branch, the old bundle's included (a lane Retry), or an entry of its own
                # elsewhere that failed and waits on Retry or Fix. The old bundle's failed entry is the split's and
                # holds nothing (lead review of sd:12374).
                if state["item"]["status"] == "in_progress" and (
                        (item in split_off and _split_holds(connection, item, split_off[item]))
                        or (finding and item not in split_off
                            and (lane_waits(connection, item) or _pull_waits(connection, item)))):
                    raise BuildRefused(held_work(connection, item))
                if state["item"]["status"] == "planning" or (
                        (finding or item in split_off) and state["item"]["status"] == "in_progress"):
                    change_status(connection, item, "ready", who=who, expected_revision=state["revision"])
                elif (state["item"]["status"] == "blocked" and item not in held
                      and (since := _build_blocked(connection, item)) is not None):
                    # A member its run blocked, whose bundle cannot retry (its lead done: the code shipped
                    # without it), builds fresh once its builder's question is answered (pack sd:10294): one
                    # that run raised, as delivery read it (`asked_since`), not an older unrelated one.
                    _answered(connection, item, since)
                    transition(connection, item, "ready", who=who, reason="Build after its bundle ended")
        fresh = list(dict.fromkeys(fresh))
        built = queue(connection, fresh, who=who) if fresh else []
        # After the queue's note, where a fresh build's brief starts its findings (sd:10320).
        for item in fresh if finding else []:
            add_note(connection, item, "comment", FINDING + finding)
        queued += built
        if expected_branch is not None:
            _bound(connection, items, queued, expected_branch)
        return queued


def _build_blocked(connection, item: int) -> str | None:
    """When the build run that blocked `item` reads questions from (`asked_since`), if `item`'s block
    is that build's, which a Build lifts; else None. The block is the build's while that build ended
    blocked and the item's latest status change is the build's move to blocked with that build's
    reason. A block someone wrote after it, an operator's hold, is not the build's (review of build/sd-1867)."""
    row = connection.execute("SELECT id, parent, status, result FROM build WHERE item = ? AND scope = ? "
                             "ORDER BY id DESC LIMIT 1", (item, SCOPE)).fetchone()
    if row is None or row["status"] != "blocked" or not row["result"]:
        return None
    moved = _last_move(connection, item)
    if moved is None or re.fullmatch(r"\w+ -> blocked by build(?:, under its park)?: " + re.escape(row["result"]),
                                     moved, re.DOTALL) is None:
        return None
    lead = row["parent"] or row["id"]
    number = _blocking_run(connection, lead, row["result"])
    # A block that names no run of its bundle reads every question: no time stands in for the run.
    return asked_since(connection, lead, number) if number is not None else ""


def _last_move(connection, item: int) -> str | None:
    """The body of `item`'s newest status change that moved its work, or None: a park and the lift that returns it
    to the status it left, by a build or by hand, set it aside and back and move nothing (sd:11275), as does a park
    not lifted yet. A lift to another status than the park left is the move."""
    returned = None
    for (body,) in connection.execute("SELECT body FROM note WHERE item = ? AND kind = 'status_change' "
                                      "ORDER BY id DESC", (item,)):
        body = body or ""
        if lift := re.match(r"parked -> (\w+) by ", body):
            if returned is not None:
                return body
            returned = lift[1]
            continue
        if parked := re.match(r"(\w+) -> parked by ", body):
            if returned is not None and returned != parked[1]:
                return body
            returned = None
            continue
        # A move made under the park (`writes._move_under_park`) set the status the lift returned to: it is the move.
        return body if returned is None or body.partition(" by ")[0].endswith(f" -> {returned}") else None
    return None


def _detached(run) -> bool:
    """Whether `run` is a removed repository's (sd:2581): Retry has no old work to resume, so its items build fresh."""
    return bool(run) and run["repo"] is None and bool(run["detached_from"])


def _rebuild_since(connection, item: int) -> str | None:
    """`_build_blocked` for an item a fresh Build may take blocked: its bundle Retry no longer takes, as
    its lead ended otherwise or its lead's item is done (the code shipped without it, pack sd:10294).
    The dashboard's press and dialog read it through `_item`, as Build by item does (review of sd-1867)."""
    since = _build_blocked(connection, item)
    if since is None:
        return None
    row = connection.execute("SELECT id, parent FROM build WHERE item = ? AND scope = ? "
                             "ORDER BY id DESC LIMIT 1", (item, SCOPE)).fetchone()
    state = queue_state(connection, row["parent"] or row["id"])
    if (state["status"] == "blocked" and not _done(reads.items_by_ids(connection, [state["item"]]), state["item"])
            and not _detached(state["run"])):
        return None  # Retry of the bundle resumes its branch
    return since


def _answered(connection, item: int, since: str) -> None:
    """Refuse while a question the blocking run raised on `item` still waits on the operator."""
    if asked := open_question(connection, [item], since, pending=True):
        raise BuildRefused(f"item {item} waits on question note #{asked['id']}; answer it, then Build it")


def _blocking_run(connection, lead: int, reason: str) -> int | None:
    """The number of the run of `lead` that a build block's `reason` names, or None. Every block a run writes
    (`_block`) begins `build run <id> `, so the run is read by its id, never by time or as the newest: a
    lane Fix runs the bundle again after it, even in the block's own second, and did not build the blocked
    item, so its start would hide the question the item waits on (class pass of build/sd-1867)."""
    named = re.match(r"build run ([0-9a-f]{32}) ", reason)
    row = named and connection.execute("SELECT run FROM runner_run WHERE id = ? AND build = ?",
                                       (named.group(1), lead)).fetchone()
    return row["run"] if row else None


def _bound(connection, items: list[int], queued: list[dict], expected: str) -> None:
    """Refuse unless every build the press queued builds on `expected`, its lead's branch, and every item in
    `items` is among them: read from what was queued, not predicted, since a Retry's split or a fresh Build
    queues on another branch (review of build/sd-2260). The caller's transaction undoes the press."""
    on = {}
    for entry in queued:
        row = connection.execute("SELECT id, parent FROM build WHERE id = ?", (entry["id"],)).fetchone()
        on[entry["item"]] = branch(row["parent"] or row["id"])
    for item, built in on.items():
        if built != expected:
            raise BuildRefused(f"sd:{item} would build on {built}, not the expected branch {expected}; read it "
                               "again")
    for item in items:
        if item not in on:
            raise BuildRefused(f"sd:{item} queues no build on the expected branch {expected}; read it again")


def _part(connection, lead: int, status: str, selected: Collection[int],
          moved: Collection[int] = ()) -> set[int] | None:
    """The `only` a Build of `selected` hands `retry` for build `lead`'s bundle in `status`: the bundle items
    it names whose row Build reads for the item (`_reads`), when two or more; None, the whole bundle, otherwise.
    One named item is the row's Retry of its whole bundle, and a part must name the lead (pack sd:9581).
    `_retry_takes` reads it and `queue_again` writes it, with the same inputs, so the press runs the Retry its
    read chose (lane cases 1 to 3, review of build/sd-1654). A done member counts as named: `retry` skips it, but
    the press named a part, so an unnamed open member must not ride along (review of build/sd-1654, build.py:1209).
    `moved`, the items this press's `_leave_moved` took out of their bundle, count as named, then leave the part:
    that leave turned a part into the whole bundle and queued an unnamed member (sd:13101). A member that left
    before the press is not in it (review of build/sd-3418)."""
    # The press decides part or whole; a member marked design since then leaves the part, as Retry leaves it out,
    # and its design run is its own fresh Build (review round 3 and lane review of build/sd-2933).
    chosen = set(selected)
    detached = [dict(row) for row in connection.execute(
        f"SELECT id, item FROM build WHERE parent = ? AND scope = ? AND COALESCE(result, '') LIKE '{ALONE}%'",
        (lead, SCOPE)) if row["item"] in set(moved) and row["item"] in chosen]
    named = {member["item"] for member in _members(connection, lead, status) + detached
             if member["item"] in chosen and _reads(connection, member)}
    kept = named - {member["item"] for member in detached}
    head = connection.execute("SELECT item FROM build WHERE id = ?", (lead,)).fetchone()
    if len(named) < 2 or head is None:
        return None
    if kept != named and len(kept) < 2:
        # A moved member left one named item, or none. Two or more read above as the press names them without
        # it, the lead among them or not (review round 3 of build/sd-3418). One that is not the lead is that
        # member's press, its whole bundle's Retry (review of build/sd-3336). The lead alone is the part, no
        # unnamed member riding along (sd:13101), unless it waits on a member: then the whole Retry, which frees
        # that member, where the part's would refuse the lead (review of build/sd-3418).
        current = [member for member in _open_members(connection, lead, status) if _current(connection, member)]
        if kept != {head["item"]} or _inside(connection, head["item"], current)[0]:
            return None
    return {item for item in kept if not _undesigned(connection, item)}


def _past_cancel(rows: list):
    """Of an item's build rows, newest first: the newest that ran, when the newest was cancelled before it ran;
    None otherwise. The one rule for the row `_retry_row` reads past a cancelled press, which `_retry_takes`
    reads too for each member a press names (class pass, review of build/sd-1654). A press refused before a
    claim (blocked, never ran) is not read past: its item builds fresh."""
    if rows and rows[0]["status"] == "cancelled" and not rows[0]["run_count"]:
        return next((row for row in rows[1:] if row["run_count"]), None)
    return None


def _reads(connection, member: dict) -> bool:
    """Whether Build reads bundle `member`'s row for its item (`_retry_row`): it is the item's newest build, or
    the newest that ran under one cancelled before it ran. `queue_again` hands `retry` only such items."""
    rows = connection.execute("SELECT id, status, run_count FROM build WHERE item = ? AND scope = ? "
                              "ORDER BY id DESC", (member["item"], SCOPE)).fetchall()
    return member["id"] in (rows[0]["id"], (_past_cancel(rows) or rows[0])["id"])


def _leave_moved(connection, item: int, *, who: str) -> bool:
    """A pressed bundle member whose item moved to another repository, its lead still where the bundle's work is,
    leaves that bundle (as the claim drops one, `ALONE` with `LEFT_OUT`): its Build is fresh where it
    reads now, and a Retry of the rest in the same press no longer takes it, which queued it twice and refused the
    press (class pass, review of build/sd-3336). The row is the one Build reads (`_reads`). Not a bundle that
    never ran, one in the lane or one whose lane entry failed (Fix's), nor a member Retry frees itself (`_inside`,
    which `_in_work_repo` reads). A refusal later in the press rolls it back. True when it left."""
    rows = connection.execute("SELECT id, item, parent, status, run_count FROM build WHERE item = ? AND scope = ? "
                              "ORDER BY id DESC", (item, SCOPE)).fetchall()
    row = (_past_cancel(rows) or rows[0]) if rows else None
    if row is None or row["parent"] is None or row["status"] not in AGAIN or _alone(connection, row["id"]):
        return False
    state = queue_state(connection, row["parent"])
    last = state["run"]
    repo = connection.execute("SELECT repo FROM item WHERE id = ?", (item,)).fetchone()["repo"]
    if (state["status"] != row["status"] or last is None or last["outcome"] in (None, "lane_failed")
            or _detached(last) or repo is None):
        return False
    lead = row["parent"]
    if (_in_work_repo(connection, lead, state["status"], retry=state["item"], named=True)
            and not _in_work_repo(connection, lead, state["status"], retry=item, named=True)):
        _refuse_in_lane(connection, lead, [{"id": row["id"], "item": item}])
        # The item keeps the status its fresh Build reads, and that Build's own checks: `_leave` set it ready,
        # past its builder's unanswered question, a block by hand and held in_progress work (ruling round of
        # build/sd-3336). Only its run's block lifts here, once answered, as the fresh Build lifts one: the row
        # `_build_blocked` reads it from ends below.
        status = connection.execute("SELECT status FROM item WHERE id = ?", (item,)).fetchone()["status"]
        if status == "blocked" and (since := _build_blocked(connection, item)) is not None:
            _answered(connection, item, since)
            transition(connection, item, "ready", who=who, reason="Build after its bundle ended")
        connection.execute("UPDATE build SET status = 'cancelled', ended = ?, result = ? WHERE id = ?",
                           (clock(), f"{ALONE}{who}: {LEFT_OUT}{last['id']}", row["id"]))
        add_note(connection, item, "comment", f"Build {row['id']} left its bundle: its item moved to {repo}, away "
                                              "from its bundle's work; it builds fresh there")
        return True
    return False


def _retry_row(connection, item: int, selected: Collection[int] = (), *, moved: Collection[int] = ()):
    """The build `sd builds build` reads for `item`: its newest that ran, past newer ones that
    never ran (cancelled or blocked before a claim), when the newest was cancelled before it ran: the bundle that
    ran last holds the item's newest work (sd:9788, review rounds 2 and 3). A cancelled bundle that ran keeps its
    worktree, so it stays the one read, as does a member a subset Retry left out. A newest row that ran, or no
    older row that ran in a bundle ended as it did and not left on its own, reads the newest. `selected`, the
    items a Build names, narrows the bundle to the members that Build would retry (`_retry_takes`)."""
    rows = connection.execute("SELECT id, item, parent, status, run_count FROM build WHERE item = ? "
                              "AND scope = ? ORDER BY id DESC", (item, SCOPE)).fetchall()
    ran = _past_cancel(rows)
    # Only a bundle Retry can take: every member it would queue owns its item (`_current`), or Retry refuses the
    # whole Build and Build reads a fresh one instead (class pass, review round 7); and every member in the
    # work's repository (`_in_work_repo`), or the claim refuses it and every later press reads it again (round 14).
    # Of those, the lead and the pressed item, as the press's Retry reads it (`named`, review of build/sd-3336).
    if ran is not None and ran["status"] in AGAIN and not _alone(connection, ran["id"]):
        lead: int = ran["parent"] or ran["id"]
        # Its claim routes where its last run ran, which holds its worktree: not a bundle a satellite ran whose
        # lane moved to another satellite or to the hub (reviews of build/sd-1378), as `_stranded` reads for
        # beat recovery (pack sd:9964).
        host = connection.execute(_REPO, (ran["item"],)).fetchone()["lane_host"]
        if (queue_state(connection, lead)["status"] == ran["status"]
                and _in_work_repo(connection, lead, ran["status"], retry=item, named=True)
                and _resumes(connection, host, lead)
                and _retry_takes(connection, lead, ran["status"], selected, moved)):
            return ran
    return rows[0] if rows else None


def _retry_takes(connection, lead: int, status: str, selected: Collection[int] = (),
                 moved: Collection[int] = ()) -> bool:
    """Whether Retry queues build `lead`'s bundle in `status`, read, not tried: its lead's item is not done, and
    each member it would queue (`_open_members`) owns its item (`_current`) and passes the Build's check once
    ready (`_press_refusal`), as `retry` and its `_queue_members` refuse otherwise (class pass, review of sd:9788).
    Build by item reads a fresh Build instead of a bundle whose Retry refuses.
    Retry's dependency split (`_inside`) refuses neither case: members the lead waits on leave to build on their
    own, and a member that waits on another bundle item leaves parked, so neither is press-checked (sd:10022).
    A press naming two or more of the bundle's items retries those alone (`retry`'s `only`): a member it leaves
    out leaves the bundle, so its newer build refuses nothing (pack sd:9936). The read names the set `queue_again`
    hands `retry`, `_part`, or Build picks a Retry that refuses (class pass, review of build/sd-1654): only a
    member whose row Build reads for its item counts (`_reads`), and a part that leaves the lead out is no
    Retry, so Build reads a fresh Build."""
    row = connection.execute("SELECT item FROM build WHERE id = ?", (lead,)).fetchone()
    if row is None or _done(reads.items_by_ids(connection, [row["item"]]), row["item"]):
        return False
    members = _open_members(connection, lead, status)
    part = _part(connection, lead, status, selected, moved)
    if part is not None and row["item"] not in part:
        return False  # Retry refuses a part without its lead: Build reads a fresh Build (lane case 2)
    members = [member for member in members if part is None or member["item"] in part]
    if not members or not all(_current(connection, member) for member in members):
        return False
    ahead, behind = _inside(connection, row["item"], members)
    ran = connection.execute("SELECT id FROM runner_run WHERE build = ? ORDER BY run DESC LIMIT 1",
                             (lead,)).fetchone()
    since = run(connection, ran["id"])["asked_since"] if ran else None
    asked = _asked(connection, [member for member in members if member["item"] != row["item"]], since)
    riding = riders(connection, [member["item"] for member in members if member not in behind])
    return bool(ahead) or all(
        _press_refusal(connection, connection.execute(_REPO, (member["item"],)).fetchone(), lead=lead,
                       riding=riding) is None
        for member in members if member not in behind and member["item"] not in asked)


def _asked(connection, members: list[dict], since: str | None) -> dict[int, int]:
    """The note id of each member item's question asked since the retried run's claim (`asked_since`) that still
    waits on the operator (sd:10819): Retry leaves such a member out, parked. A question from before the build
    did not stop that run from building the item, so it holds no Retry either; no run read (None), none holds."""
    if since is None:
        return {}
    return {member["item"]: found["id"] for member in members
            if (found := open_question(connection, [member["item"]], since, pending=True))}


def eligible(connection, *, now: str | None = None) -> list[dict]:
    """The ready items a build may take, highest priority first: auto-pickup's selection.

    `reads.backlog_items` gives the unparked rows in priority order; a
    recurring row, every row `queue` would refuse and another host's lane
    are left out: each lane host's dispatcher picks for its own lanes,
    under its own caps, and its claim takes the row (sd:8393, pack sd:7933).
    A recurring row is a chore, not code: a weekly one was picked up and
    skipped (pack sd:8861); a press still takes one by hand.
    """
    hosts, found = lane_hosts(connection), []
    # An item whose own build the hub blocked on a quiet dispatcher waits for that build to queue again
    # (`_requeue_beat_blocked`): a fresh one from main drops its branch's work (sd:9774).
    # Only one recovery would queue (`_recoverable`): pickup builds any other fresh, as one stranded on a
    # satellite its lane left (round 4 of sd:9774).
    waiting = {row["item"] for row in _recoverable(connection)}
    halted = paused_repos(connection)["paused"]  # a paused repository's items wait for Resume (sd:11820)
    lanes: dict | None = None
    for row in reads.backlog_items(connection, status="ready", now=now):
        if row["recurrence"] or row["id"] in waiting:  # a scheduled occurrence recurs too
            continue
        if is_paused(halted, row["repo"]):
            continue
        try:
            taken = _item(connection, row["id"])
        except BuildRefused:
            continue
        if lane_of(connection, taken["lane_host"]) not in hosts:  # first: another host's items cost no reads
            continue
        # Its work already waits in the lane or on its pull request: a fresh build from main is empty and
        # blocks the item (sd:11980). The lane is read once per call, not once per item (sd:12336).
        if lanes is None:
            lanes = reads.lane_entries_by_item(connection)
        if lane_waits(connection, row["id"], lanes) or _pull_waits(connection, row["id"]):
            continue
        if work_kind(connection, row["id"]) == DESIGN_KIND and connection.execute(
                "SELECT 1 FROM build WHERE id = (SELECT MAX(id) FROM build WHERE item = ? AND scope = ?) "
                "AND status = 'blocked'", (row["id"], DRAFT)).fetchone():
            # A blocked design run waits on the operator's Build, as a blocked build does; picked again, it
            # ran again every tick (review of sd:10096).
            continue
        found.append({"id": row["id"], "title": row["title"], "repo": row["repo"], "priority": row["priority"],
                      "fields": row["fields"]})
    return found


def pickup_state(connection, *, now: str | None = None) -> dict:
    """Auto-pickup now: `on`, `value` (the text stored, or None) and `since` (when the setting was last written).

    Only "on" reads on: any other value, such as an old build's end, is off, never on. `now` is unused and kept
    for the callers that pass the tick's clock."""
    value = read_settings(connection, [AUTO_PICKUP]).get(AUTO_PICKUP)
    row = connection.execute("SELECT timestamp FROM state WHERE kind = 'setting' AND key = ? ORDER BY id DESC LIMIT 1",
                             (AUTO_PICKUP,)).fetchone()
    return {"on": value == "on", "value": value, "since": row["timestamp"] if row else None}


def set_pickup(connection, on: bool, *, now: str | None = None, before: Any = UNCHECKED) -> dict:
    """On writes "on"; Off writes none. The state after. `before`, when given, is the value the caller read:
    one that moved since is `SettingStale`, and nothing is written (pack sd:10001)."""
    set_setting(connection, AUTO_PICKUP, "on" if on else None, before=before)
    return pickup_state(connection, now=now)


def paused_repos(connection) -> dict:
    """Paused repositories: `paused`, each path key to `{"since", "by"}`, and `value`, the text stored, which
    a write is bound to. A value that does not read raises: unknown is not unpaused."""
    value = read_settings(connection, [PAUSED]).get(PAUSED)
    if value is None:
        return {"paused": {}, "value": None}
    try:
        found = json.loads(value)
    except ValueError:
        found = None
    if not isinstance(found, dict) or not all(isinstance(key, str) and isinstance(entry, dict)
                                              for key, entry in found.items()):
        raise SdDbError(f"the {PAUSED} setting does not read; set it again with `sd builds pickup`")
    return {"paused": found, "value": value}


def is_paused(paused: dict, repo: str | None) -> bool:
    """Whether `repo` is a key of `paused` (`paused_repos`), compared as one repository, not by text."""
    return repo is not None and any(paths.same(repo, key) for key in paused)


def set_paused(connection, repo: str, paused: bool, *, by: str, before: Any = UNCHECKED) -> dict:
    """Pause or resume `repo`, a registered repository; the state after. `before` binds the write to the value
    the caller read, as `set_pickup` does: one that moved since is `SettingStale`."""
    with transaction(connection):
        found = connection.execute(f"SELECT path FROM repo WHERE path IN ({paths.placeholders(paths.keys(repo))})",
                                   paths.keys(repo)).fetchone()
        if found is None:
            raise BuildRefused(f"{repo} is not a registered repository; `sd-db repo list` names them")
        state = paused_repos(connection)
        held = {key: entry for key, entry in state["paused"].items() if not paths.same(key, found["path"])}
        if paused:
            held[found["path"]] = state["paused"].get(found["path"]) or {"since": clock(), "by": by}
        set_setting(connection, PAUSED, json.dumps(held, sort_keys=True) if held else None,
                    before=state["value"] if before is UNCHECKED else before)
    return paused_repos(connection)


def picked(connection, lead: int) -> bool:
    """Whether auto-pickup queued the bundle whose lead build is `lead`, or the design run `lead`."""
    return connection.execute(
        "SELECT 1 FROM note JOIN build ON build.item = note.item WHERE build.id = ? "
        "AND note.body IN (?, ?, ?, ?)",
        (lead, *worded(f"Build {lead} queued by {PICKUP}", f"Design build {lead} queued by {PICKUP}"))
    ).fetchone() is not None


def pickup(connection, available: dict, *, now: str | None = None) -> list[int]:
    """One tick of auto-pickup while it is on: queue `eligible` items, as `PICKUP`, to fill the room; the items.

    The press queue goes first: while any build of this host's lanes is
    queued in a repository with room, nothing is picked and the claim
    drains it. A press waiting on a full repository holds no other one: at
    one bundle building per repository it may wait a whole build (pack sd:8158).
    Each free builder slot takes one bundle (`bundled`) of
    one repository, each repository at most its `room_for`. No room, or no
    item, queues nothing.
    """
    if available["why"] or not pickup_state(connection, now=now)["on"]:
        return []
    # Only this host's presses hold it: the hub never claims a satellite's.
    hosts = lane_hosts(connection)
    with transaction(connection):  # a build blocked on a quiet beat is this host's press again (sd:9775)
        _requeue_beat_blocked(connection, hosts)
    # A ride row waits for a code bundle, not the claim, so it holds no pickup (review of sd:10096); nor does
    # a row the claim holds for a bundle in the lane (`lane_holds`), or one such row would stop every repository.
    queued = connection.execute(
        f"SELECT build.id, build.item, build.parent, build.run_count, item.repo, item.fields, "
        f"{LEAD_FIELDS}, "
        "repo.lane_host "
        "FROM build JOIN item ON item.id = build.item "
        "LEFT JOIN repo ON repo.path = item.repo WHERE build.status = 'queued' AND build.scope = ?",
        (SCOPE,)).fetchall()
    held = lane_holds(connection, [row for row in queued if row["parent"] is None and not row["run_count"]
                                   and not _rides(connection, row)])
    # A paused repository's press waits for Resume, so it holds no pickup elsewhere (sd:11820).
    halted = paused_repos(connection)["paused"]
    if any(not is_paused(halted, row["repo"]) and _route(connection, row["lane_host"], _lead(row)) in hosts
           and room_for(available, row["repo"], urgent=_leads_beside(row)) > 0 and not _rides(connection, row)
           and row["id"] not in held for row in queued):
        return []
    slots, chosen = available["machine"], []
    bundles: dict[str, list[list[int]]] = {}
    urgent: list[tuple[dict, list[int]]] = []  # each urgent bundle's lead and items, as the claim forms them
    from . import draft  # noqa: PLC0415 -- draft imports this module
    # Design runs start one at a time (`draft.running`): one may start now only while none runs, and only the
    # first this tick takes a builder; a later one waits its turn and keeps none from code (review of sd:11299).
    drafts = 0 if draft.running(connection) else 1
    rows = eligible(connection, now=now)
    # The claim sizes a fresh bundle with every design ride of its repository (`_bundle`): the queued rides and
    # the written designs this tick queues to ride. Pickup sizes each bundle with them too, or a ride reading
    # normal left the claim at `bundle_max` and pickup's low-risk bundle queued past it (lane review of sd:11326).
    # A ride takes no slot and leads nothing, so pickup only queues it.
    rides = {row["id"] for row in rows if work_kind(connection, row["id"]) == DESIGN_KIND
             and draft_design(connection, row["id"]) is not None}
    riders: dict[str, list[int]] = {}
    for row in rows:
        if row["repo"] not in riders:
            # The claim's own rides (`_riding`): no design a question or a pause holds (lead review of sd:11299).
            riders[row["repo"]] = sorted(_riding(connection, row["repo"]))
        if row["id"] in rides:
            riders[row["repo"]].append(row["id"])
    # An item a bundle in the lane would hold stays ready: queued, the claim would only hold it (sd:11408).
    held = lane_holds(connection, [
        {"id": row["id"], "item": row["id"], "repo": row["repo"], "lead_fields": fields, "fields": fields}
        for row in rows if row["id"] not in rides
        for fields in [connection.execute("SELECT fields FROM item WHERE id = ?", (row["id"],)).fetchone()[0]]])
    for row in rows:
        repo = row["repo"]
        if row["id"] in held:
            continue
        if row["id"] in rides:
            chosen.append(row["id"])
            continue
        taken = bundles.setdefault(repo, [])
        if work_kind(connection, row["id"]) == DESIGN_KIND:
            # Selected apart from code bundles, as the claim leaves rides out of `bundle_of`: a design leads no
            # bundle, urgent or not, and gathers no code (lane review of sd:11299). A design run that may start
            # now takes a builder, not the repository's slot; a written design rides the next code bundle and
            # takes none.
            if draft_design(connection, row["id"]) is None and drafts:
                if slots <= 0:
                    continue
                slots, drafts = slots - 1, 0
            chosen.append(row["id"])
            continue
        near = next((items for lead, items in urgent if lead["repo"] == repo and kin(lead, row)
                     and bundled(connection, [*items, row["id"]], riders[repo]) > len(items)), None)
        if near is not None:
            near.append(row["id"])
        elif beside(row):
            if slots <= 0 or room_for(available, repo, urgent=True) <= 0:
                continue
            urgent.append((row, [row["id"]]))
            slots -= 1
        elif taken and bundled(connection, [*taken[-1], row["id"]], riders[repo]) > len(taken[-1]):
            taken[-1].append(row["id"])
        elif slots > 0 and len(taken) < room_for(available, repo):
            taken.append([row["id"]])
            slots -= 1
        else:
            continue
        chosen.append(row["id"])
    if not chosen:
        return []
    try:
        queue(connection, chosen, who=PICKUP)
    except BuildRefused:
        return []  # an item moved since `eligible` read it: the next tick reads again
    return chosen


#: How long an in_progress item no live build holds and no note touched stays claimed (sd:11251).
STALE_CLAIM_SECONDS = 2 * 3600
#: A claim's status note: `<status> -> in_progress by <who>[: <reason>]`, `who` not a machine's for a hand claim;
#: one made while parked reads `<status> -> in_progress by <who>, under its park[: <reason>]`
#: (`writes._move_under_park`).
HAND_CLAIM = re.compile(r"-> in_progress by ([^\s,:]+)(?:, under its park)?(: \S)?")
#: An Unpark back to in_progress, with no reason: it restores the claim its park left and makes none, so the claim
#: read is the one before it (review of build/sd-3003).
UNPARKED_CLAIM = re.compile(r"^parked -> in_progress by [^:]+$")
#: The actors whose claims are a build's or the lane's, never a hand claim.
MACHINE_CLAIMANTS = ("build", "runner", "sd-ship")
#: The lane entry ends that still hold an item: live, or failed or skipped and waiting on Retry or Fix.
LANE_HOLDS = (*reads.LANE_LIVE, "failed", "skipped")


def held_work(connection, item: int) -> str:
    """Why a Build refuses an in_progress item whose own lane entry or open pull request holds its work (sd:11980),
    with a step that takes it from there (sd:12759): Fix and the lane's Retry refuse a live entry, so that one is
    let end; a failed or skipped one is theirs; a note takes the finding whatever holds it."""
    if any(entry.get("status") in reads.LANE_LIVE for _key, _first, entry in reads.item_lane_entries(connection, item)):
        step = "let its live lane entry end, or note the finding on it"
    elif lane_waits(connection, item):
        step = "Fix or Retry it from the lane, or note the finding on it"
    else:
        step = "note the finding on it"
    return f"sd:{item} is in_progress and its lane entry or open pull request holds its work; {step}"


def _claim_held(connection, item: int, cutoff: str) -> bool:
    """Whether something still holds `item`'s in_progress claim, so `release_stale_claims` leaves it.

    An owning build; a run of any of its builds open, or its standing build's ended `lane_failed` and
    waiting on Fix (`lane_fix_check`); a live lane entry, or its newest uncancelled one failed or skipped (Retry);
    a note since `cutoff`; an item it waits on not done; a hand claim with a reason; or its own pull request open
    (`_pull_waits`). A hand claim no build followed holds too (sd:12399, sd:12567: a study run or a hand-opened PR
    has no build to watch), until its linked pull request or a lane entry ends after it (`_ended_after`). Each of
    those is judged by its time against the claim's: an end older than the claim says nothing of the work the claim
    began."""
    if connection.execute(
            f"SELECT 1 FROM build WHERE item = ? AND status IN ({', '.join('?' for _ in OWNING)}) UNION ALL "
            "SELECT 1 FROM note WHERE item = ? AND timestamp > ? LIMIT 1", (item, *OWNING, item, cutoff)).fetchone():
        return True
    # Every build is read, not the newest alone: a newer build cancelled before it ran owns nothing
    # (`_current`), so the bundle behind it still waits on Fix.
    for row in connection.execute("SELECT id, parent, scope FROM build WHERE item = ?", (item,)).fetchall():
        run = connection.execute("SELECT outcome FROM runner_run WHERE build = ? ORDER BY run DESC LIMIT 1",
                                 (row["parent"] or row["id"],)).fetchone()
        if run is not None and (run["outcome"] is None or run["outcome"] == "lane_failed" and row["scope"] == SCOPE
                                and _current(connection, {"item": item, "id": row["id"]})):
            return True
    if lane_waits(connection, item):
        return True
    # An item it waits on that is not done holds it: ready would offer work that cannot start, such as an item
    # waiting on another's open pull request (sd:12089). Unreadable fields hold too (`waiting_on` fails closed).
    # A queued written design rides the item's bundle and leads none, so it holds nothing, as at the press
    # (`_riding`): else the claim strands, since pickup reads ready items only (lane review of sd:12374).
    row = connection.execute("SELECT id, repo, fields FROM item WHERE id = ?", (item,)).fetchone()
    if waiting_on(connection, row, riding=_riding(connection, row["repo"])):
        return True
    # An Unpark that returns a claim its park left (`in_progress -> parked`, then `parked -> in_progress`) makes no
    # claim, so the one before it is read; a claim of an item parked from another status is a claim of its own
    # (lead review of build/sd-3003).
    changes = connection.execute("SELECT body, timestamp FROM note WHERE item = ? AND kind = 'status_change' "
                                 "ORDER BY id DESC", (item,)).fetchall()
    claim = next((change for at, change in enumerate(changes) if "-> in_progress by " in (change["body"] or "")
                  and not (UNPARKED_CLAIM.match(change["body"]) and at + 1 < len(changes)
                           and (changes[at + 1]["body"] or "").startswith("in_progress -> parked"))), None)
    hand = HAND_CLAIM.search(claim["body"]) if claim else None
    if hand and hand[1] not in MACHINE_CLAIMANTS and hand[2]:
        return True
    if _pull_waits(connection, item):
        return True
    if claim is None or not hand or hand[1] in MACHINE_CLAIMANTS:
        return False
    # Strictly after, each: a build cancelled in the claim's second came before it (sd:12567).
    # A build with no time reads as after the claim, and releases as before sd:12399.
    return not _ended_after(connection, item, claim["timestamp"]) and not connection.execute(
        "SELECT 1 FROM build WHERE item = ? AND (COALESCE(ended, started, queued_at) IS NULL "
        "OR COALESCE(ended, started, queued_at) > ?) LIMIT 1", (item, claim["timestamp"])).fetchone()


def _ended_after(connection, item: int, at: str) -> bool:
    """Whether work of `item` that holds nothing now ended after `at`, a hand claim's time: one of its lane entries
    took its present status since, or its linked pull request merged or closed since.

    An end is dated by a time stored once, not by its newest row: the lane stores a merged entry again when it
    settles post-merge work, the observer writes an ended state again on each sync, and retention prunes the
    older rows, so the oldest row left can read after the claim (sd:12655). A lane entry's end is its stored
    `finished_at`, which every path that ends an entry writes again. A pull request ended after `at` when an
    observation in its checkpoints read it open after `at`, by its own `observed_at`, or holds a close event
    after `at`, or when the shadow's
    `merged_at` or `closed_at` is after `at`; a PR lane note or a row's time dates neither an open read nor an end. An entry with no `finished_at` is dated by the oldest of the
    unbroken run of its rows. A time that does not read is after `at`: the end decides, as before the hold."""
    from . import contributions  # noqa: PLC0415 -- it imports this module

    def after(stamp) -> bool:
        try:
            return datetime.fromisoformat(stamp) > datetime.fromisoformat(at)
        except (TypeError, ValueError):
            return True

    def read(body, *path):
        try:
            value = json.loads(body)
            for name in path:
                value = value[name]
            return value if isinstance(value, str) else None
        except (TypeError, ValueError, KeyError, RecursionError):
            return None

    def zoned(stamp) -> bool:
        try:
            return datetime.fromisoformat(stamp).tzinfo is not None
        except (TypeError, ValueError):
            return False

    for key, _first, entry in reads.item_lane_entries(connection, item):
        if zoned(entry.get("finished_at")):
            if after(entry["finished_at"]):
                return True
            continue
        rows = connection.execute("SELECT timestamp, body FROM state WHERE kind = 'checkpoint' AND key = ? "
                                  "ORDER BY id DESC", (key,)).fetchall()
        began = None
        for row in rows:
            if read(row["body"], "status") != read(rows[0]["body"], "status"):
                break
            began = row["timestamp"]
        if after(began):
            return True
    try:
        url = _pull_url(connection, item)
    except SdDbError:
        return False  # not reached: `_pull_waits` holds on a link that does not read
    if url is None:
        return False
    # The sources are read together, not first hit wins: an old end in one must not hide a later open read in
    # another (a reopening no note recorded, a shadow not yet synced), or the claim would hold for ever.
    # An open read is dated by the observation's own `observed_at`, and one that names none is no read: a
    # notification or an acknowledgement stores the cached observation again, and a lane note of its state, long
    # after the observer read it, so neither a row's time nor a note's says when the pull request was open.
    bodies = [row["body"] for row in connection.execute(
        "SELECT body FROM state WHERE kind = 'checkpoint' AND key = ?",
        ("contribution:" + contributions._key("github:" + url),))]
    seen = [(read(body, "observation", "state"), read(body, "observation", "observed_at")) for body in bodies]
    ended = ("merged", "closed")
    if any(state is not None and state not in ended and zoned(stamp) and after(stamp) for state, stamp in seen):
        return True  # seen open after `at`, and ended now (`_pull_waits`): it ended after `at`

    def closes(body) -> list:
        # GitHub's own close times: a pull request closed after the claim, before any read saw it open.
        try:
            events = json.loads(body)["observation"]["events"]
        except (TypeError, ValueError, KeyError, RecursionError):
            return []
        return [event["at"] for event in events if isinstance(event, dict) and event.get("kind") == "closed"
                and isinstance(event.get("at"), str)] if isinstance(events, list) else []
    if any(zoned(stamp) and after(stamp) for body in bodies for stamp in closes(body)):
        return True
    seen += [(note["state"], None) for note in contributions.lane_notes(connection, item, url)]
    times = contributions._shadow_times(connection, url)
    closed = next((stamp for stamp in (times.get("merged_at"), times.get("closed_at")) if zoned(stamp)), None)
    if closed:
        return after(closed)
    # A record of the end is when the store first saw it, not when it happened (a pull request linked already
    # closed, a late sync's first read): it dates nothing. With no record at all, the end decides, as before.
    return not any(state in ended for state, _stamp in seen)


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
    if not standing or any(entry.get("status") in reads.LANE_LIVE for _first, entry in standing):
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


def release_stale_claims(connection, *, now: str | None = None) -> list[int]:
    """Return each stale claim to ready, with a note naming its last build; the items (sd:10876, sd:11251).

    Stale: a build kind in a registered repository, in_progress, that nothing
    holds (`_claim_held`). Each item is judged and moved in one transaction,
    so a build, note or lane end since the select keeps the claim.
    """
    cutoff = (datetime.fromisoformat(now or clock()) - timedelta(seconds=STALE_CLAIM_SECONDS)).isoformat(
        timespec="seconds")
    kinds = ", ".join("?" for _ in RUNNABLE_KINDS)
    rows = connection.execute(
        f"SELECT item.id FROM item JOIN repo ON repo.path = item.repo WHERE item.status = 'in_progress' "
        f"AND item.kind IN ({kinds}) AND item.recurrence IS NULL ORDER BY item.id", RUNNABLE_KINDS).fetchall()
    released = []
    for row in rows:
        item = row["id"]
        try:
            with transaction(connection):
                if connection.execute("SELECT status FROM item WHERE id = ?", (item,)).fetchone()[0] != "in_progress" \
                        or _claim_held(connection, item, cutoff):
                    continue
                last = connection.execute("SELECT id, status FROM build WHERE item = ? ORDER BY id DESC LIMIT 1",
                                          (item,)).fetchone()
                named = f"{last['id']} ({last['status']})" if last else "none"
                transition(connection, item, "ready", who=PICKUP,
                           reason=f"stale claim: no queued or running build and no note for "
                                  f"{STALE_CLAIM_SECONDS // 3600} h; last build {named}")
                released.append(item)
        except TransitionRefused:
            continue  # a row only its source moves (a vault base row): the next tick reads it again
    return released


def stop_on_blocks(connection, *, now: str | None = None) -> str | None:
    """Two auto-pickup bundles in a row that end blocked, since On was written, turn auto-pickup off with no push.

    A bundle ends `done` (it reached the lane) or `blocked`; a blocked run,
    a second loss and a denied run each end it blocked. A cancel is the
    operator's and does not count, nor does a build the claim refused before
    it started (`started` NULL): a dependency wait, a moved item or a quiet
    lane is no build failure (review of pack sd:9570). The note on the
    latest one's item says why. The reason, or None.
    """
    state = pickup_state(connection, now=now)
    if not state["on"]:
        return None
    rows = connection.execute(
        "SELECT id, item, status FROM build WHERE scope IN (?, ?) AND parent IS NULL "
        "AND status IN ('done', 'blocked') AND started IS NOT NULL AND ended >= ? ORDER BY ended DESC, id DESC",
        (SCOPE, DRAFT, state["since"])).fetchall()
    ended = [row for row in rows if picked(connection, row["id"])][:2]
    if len(ended) < 2 or any(row["status"] != "blocked" for row in ended):
        return None
    reason = (f"auto-pickup is off: builds {ended[1]['id']} and {ended[0]['id']} ended blocked in a row; "
              f"turn it on again on Queue once they are looked at")
    with transaction(connection):
        set_setting(connection, AUTO_PICKUP, None)
        add_note(connection, ended[0]["item"], "comment", reason[0].upper() + reason[1:])
    return reason


def health_failed(connection, ident: str, why: str) -> int:
    """A failed health check after an auto-pickup merge: auto-pickup off first, then one item filed per branch,
    in one transaction; the tick's push reads the item (`today.push_due`). No revert. The item's id."""
    row = run(connection, ident)
    title = f"{HEALTH}{row['branch']}"
    with transaction(connection):
        set_setting(connection, AUTO_PICKUP, None)
        found = connection.execute("SELECT id FROM item WHERE title = ? AND status != 'done'", (title,)).fetchone()
        if found:
            return found["id"]  # a check run again after a kill files nothing twice
        filed = create_item(connection, kind="task", title=title, repo=row["repo"])
        add_note(connection, filed, "comment",
                 f"Build run {ident} merged {row['branch']}, and the health check after it failed: {why}. Auto-pickup "
                 f"({AUTO_PICKUP}) is off; nothing was reverted. Look at `dashboard.sh health`, then turn it on again.")
        for member in row["members"]:
            add_note(connection, member["item"], "comment",
                     f"Build run {ident}: health failed after the merge; auto-pickup is off, item {filed} filed")
        return filed


def _key(repo: str | None) -> str | None:
    return paths.key(repo) if isinstance(repo, str) and repo.startswith("/") else repo


#: `room`'s answers for an input it did not read: the tick claims nothing and says which; the tick's beat may add
#: the reason after the constant (pack sd:8606).
UNREAD = ("the load was not read", "the interactive builders were not counted")
#: Why nothing claims while a restore awaits `sd restore resume`: the press, the claim and the tick's beat say it.
RESTORING = "database restore awaits `sd restore resume`; builds are held"


def unread(load: float | None, load_cap: float | None, interactive: list[dict] | None) -> str:
    """`room`'s `UNREAD` answer for these inputs, or "": the tick reads it before its beat, `room` after."""
    if not (isinstance(load, (int, float)) and isinstance(load_cap, (int, float))
            and math.isfinite(load) and math.isfinite(load_cap)):
        return UNREAD[0]
    return UNREAD[1] if interactive is None else ""


#: Builders start only while load5 is at most this many times the cores: the builder's own cap, apart from the
#: gate's `sd.gate_load_max`, which is off since sd:2607 as macOS load counts disk waits (operator, sd:9094).
LOAD_FACTOR = 1.5


def load_cap() -> float:
    """The five-minute load builders start under, `LOAD_FACTOR` times the cores; NaN, unread, when no count."""
    cores = os.cpu_count()
    return LOAD_FACTOR * cores if cores else math.nan


def builder_load(answer: object) -> float | None:
    """The load a builder start reads from an `sd gate status --json` answer: the higher of the raw load1 and
    load5, or None when either is missing or not finite. Not the gate's `load_counted`: that let a builder start
    at raw load5 37 (sd:11491, ruling note #100463); the gates keep the counted load (sd:9946)."""
    load = answer.get("load") if isinstance(answer, dict) else None
    if not isinstance(load, list) or len(load) < 2:
        return None
    try:
        pair = [float(x) for x in load[:2] if isinstance(x, (int, float)) and not isinstance(x, bool)]
    except OverflowError:  # a JSON integer past the float range
        return None
    return max(pair) if len(pair) == 2 and all(map(math.isfinite, pair)) else None


def over_load(load: float, cap: float) -> str:
    """Why no builder starts under this load, `builder_load`, or "" (pack sd:6111).

    `cap` is `load_cap`; a cap of 0 or less is none.
    """
    return f"the load is {load:g}, above the cap of {cap:g}" if 0 < cap < load else ""


def hold_key(host: str) -> str:
    """The setting that holds `host`'s builds after a usage limit: `HOLD` and the host as a key segment."""
    name = re.sub(r"[^a-z0-9_]", "_", host.lower())
    return HOLD + (name if name[:1].isalpha() else f"h_{name}")


def hold_until(final: str | None, stamp: str) -> str:
    """When a hold that starts at `stamp` ends, read from the run's result line `final`: its
    `rate_limit_info.resetsAt`, epoch seconds, when that is after `stamp` and at most `HOLD_MAX_SECONDS` on;
    any other value or shape holds `HOLD_SECONDS` (pack sd:9907)."""
    start = datetime.fromisoformat(stamp)
    try:
        line = json.loads(final or "null")
    except (ValueError, RecursionError):
        line = None
    info = line.get("rate_limit_info") if isinstance(line, dict) else None
    reset = info.get("resetsAt") if isinstance(info, dict) else None
    if isinstance(reset, (int, float)) and not isinstance(reset, bool):
        try:
            at = datetime.fromtimestamp(reset, UTC)
        except (OverflowError, OSError, ValueError):
            at = None
        if at is not None and start < at <= start + timedelta(seconds=HOLD_MAX_SECONDS):
            return at.isoformat(timespec="seconds")
    return (start + timedelta(seconds=HOLD_SECONDS)).isoformat(timespec="seconds")


def rate_hold(connection, *, now: str | None = None) -> str:
    """Why this host claims nothing after a usage limit (`RATE_HELD` and its end), or "" when no hold is ahead.
    A hold that does not read holds: an unread value says nothing about the limit."""
    key = hold_key(this_host())
    try:
        until = read_settings(connection, [key]).get(key)
        if not until or datetime.fromisoformat(until) <= datetime.fromisoformat(now or clock()):
            return ""
    except (SdDbError, ValueError, TypeError) as error:
        return f"{RATE_HELD}an unknown time: {key} does not read ({error}); unset it or set an ISO time"
    return f"{RATE_HELD}{until} ({key}; unset it to build sooner)"


def room(connection, *, load: float | None, load_cap: float | None, interactive: list[dict] | None,
         hosts: Collection[str | None] | None = None) -> dict:
    """Builders that may start now: `machine`, `used` and `held` by repository, and `why` there is none.

    `load` and `load_cap` are the five-minute load and its cap from `sd gate
    status --json`, a cap of 0 or less meaning none; `interactive` is one
    `{repo, session_id}` per interactive builder, `repo` its key or None
    when its cwd names none. Either unread
    (None) is no room, never room. A headless run's own session is not counted
    twice. A repository holding an exclusive or quarantined lease of any other
    kind has no room (`held`). Only the runs of `hosts` (`lane_hosts` when
    None) count: each host's dispatcher has its own caps (pack sd:7933).
    """
    hosts = lane_hosts(connection) if hosts is None else hosts
    why = unread(load, load_cap, interactive)
    leases = connection.execute(
        "SELECT lease.repo, lease.exclusive, run.quarantine, run.session_id, run.owner, build.scope, "
        f"item.fields, json_extract(CASE WHEN json_valid(item.fields) THEN item.fields END, '$.{SLOT}') "
        "AS slot FROM runner_lease lease JOIN runner_run run ON run.id = lease.run "
        "LEFT JOIN build ON build.id = run.build LEFT JOIN item ON item.id = build.item "
        "WHERE lease.released_at IS NULL").fetchall()
    builds = [row for row in leases if row["scope"] == SCOPE and mine(row, hosts)]
    drafts = [row for row in connection.execute(
        "SELECT runner_run.session_id, runner_run.owner FROM runner_run JOIN build "
        "ON build.id = runner_run.build WHERE runner_run.released_at IS NULL AND build.scope = ?",
        (DRAFT,)).fetchall() if mine(row, hosts)]
    # A run at a lane step released its lease and holds no slot: the lane is serial on its own, so the next
    # bundle builds while it lands (sd:8277). Its session is still headless, not an interactive builder.
    marks = ", ".join("?" for _ in LANE_STEPS)
    lane = [row for row in connection.execute(
        f"SELECT runner_run.session_id, runner_run.owner FROM runner_run JOIN build "
        f"ON build.id = runner_run.build WHERE runner_run.released_at IS NULL "
        f"AND build.scope = ? AND runner_run.step IN ({marks})",
        (SCOPE, *LANE_STEPS)).fetchall() if mine(row, hosts)]
    headless = {row["session_id"] for row in [*builds, *drafts, *lane] if row["session_id"]}
    used: dict[str, int] = {}
    # Every host's builds hold a repository's slot: the hub may build a satellite's lane (sd:8991). An urgent-led
    # run builds beside the bundle and holds none (sd:9700).
    for row in leases:
        if row["scope"] == SCOPE and _holds_slot(row):
            used[row["repo"]] = used.get(row["repo"], 0) + 1
    others = [entry for entry in interactive or [] if not (entry.get("session_id") and entry["session_id"] in headless)]
    for entry in others:
        repo = _key(entry.get("repo"))
        if repo:
            used[repo] = used.get(repo, 0) + 1
    held = sorted({row["repo"] for row in leases if row["scope"] != SCOPE and (row["exclusive"] or row["quarantine"])})
    cap = machine_cap()
    machine = cap - len(builds) - len(drafts) - len(others)
    if not why and isinstance(load, (int, float)) and isinstance(load_cap, (int, float)):
        why = over_load(load, load_cap)
    why = why or rate_hold(connection)
    if not why and machine <= 0:
        why = f"{cap - machine} builders run already; the cap is {cap}"
    return {"machine": 0 if why else machine, "used": used, "held": held, "why": why}


def room_for(available: dict, repo: str, *, urgent: bool = False) -> int:
    """`room`'s answer for one repository: at most `repo_cap()` builders there, and none while it is held.

    `urgent` asks for an urgent bundle, which builds beside the repository's own under the machine cap alone (sd:9700).
    """
    if available["why"] or repo in available["held"]:
        return 0
    if urgent:
        return available["machine"]
    return max(0, min(available["machine"], repo_cap() - available["used"].get(repo, 0)))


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


def _mechanical(connection, item: int) -> bool:
    """Whether `item`'s `fields.work_kind` is `mechanical`: the one size signal an item carries."""
    return work_kind(connection, item) == "mechanical"


#: What `sd.build_model` may hold: a model alias or id the builder's `--model` takes (sd:9942).
BUILD_MODEL = r"[a-z][a-z0-9.-]{0,63}"


def build_model(environ: dict[str, str] | None = None) -> str | None:
    """This machine's `sd.build_model`, or None when unset or malformed (sd:9942)."""
    return pack.machine_value("build_model", BUILD_MODEL, environ)


def _model(connection, items: list[int]) -> str:
    """The builder's model: `sd.build_model` when set; else sonnet for an all-mechanical bundle, opus otherwise."""
    return build_model() or (SONNET if all(_mechanical(connection, item) for item in items) else OPUS)


def _machine_setting(key: str, pattern: str, default: int, environ: dict[str, str] | None) -> int:
    """This machine's `sd.<key>` as a number, `default` when unset or malformed."""
    value = pack.machine_value(key, pattern, environ)
    return int(value) if value is not None else default


def bundle_max(environ: dict[str, str] | None = None) -> int:
    """This machine's `sd.bundle_max`, 1 to 99; `BUNDLE_MAX` when unset (sd:9109)."""
    return _machine_setting("bundle_max", "[1-9][0-9]?", BUNDLE_MAX, environ)


def bundle_max_low(environ: dict[str, str] | None = None) -> int:
    """This machine's `sd.bundle_max_low`, 1 to 99; `BUNDLE_MAX_LOW` when unset (sd:11326)."""
    return _machine_setting("bundle_max_low", "[1-9][0-9]?", BUNDLE_MAX_LOW, environ)


def machine_cap(environ: dict[str, str] | None = None) -> int:
    """This machine's `sd.machine_cap`, builders at once, 1 to 16; `MACHINE_CAP` when unset (sd:9891)."""
    return _machine_setting("machine_cap", "[1-9]|1[0-6]", MACHINE_CAP, environ)


def overload_fallback(environ: dict[str, str] | None = None) -> bool:
    """Whether this machine's `sd.overload_fallback` reads 1: the hub then builds an overloaded satellite's fresh
    rows itself (sd:8991). Unset or 0, they wait for the satellite (sd:10823)."""
    return _machine_setting("overload_fallback", "[01]", 0, environ) == 1


def repo_cap(environ: dict[str, str] | None = None) -> int:
    """This machine's `sd.repo_cap`, bundles building per repository, 1 to 6; `REPO_CAP` when unset (sd:9172)."""
    return _machine_setting("repo_cap", "[1-6]", REPO_CAP, environ)


def _slots(connection, item: int) -> float:
    kind = work_kind(connection, item)
    return 0 if kind == DESIGN_KIND else 0.5 if kind == "mechanical" else 1


def budget_minutes(connection, items: list[int]) -> int:
    """A build child's budget for the bundle `items`: `BUDGET_MINUTES` per `BUNDLE_MAX` slots, never less.

    Fixed at claim from the bundle taken, not the machine's cap, so a small cap never cuts one item below
    120 minutes and a cap changed later moves no claimed bundle (sd:9109 review).
    """
    slots = sum(_slots(connection, item) for item in items)
    return max(BUDGET_MINUTES, math.ceil(BUDGET_MINUTES * slots / BUNDLE_MAX))


#: The extensionless root files an item names by name alone (review of sd:11326): a word with no `/` and no
#: extension is a file only when it is one of these.
ROOT_FILES = ("Makefile", "GNUmakefile", "Dockerfile", "Containerfile", "Jenkinsfile", "Procfile", "Gemfile",
              "Rakefile", "Vagrantfile", "Brewfile", "Justfile", "LICENSE", "CODEOWNERS", "README", "NOTICE")
#: A repository-relative file path an item's title or body names: a word with a `/` or a file extension, a
#: dotfile of five or more letters (`.gitignore`; `.py` is an extension, not a file), or a `ROOT_FILES` name;
#: never inside a URL (sd:11326).
_PATH = re.compile(r"(?<![\w/:.@-])((?:[\w.-]+/)*[\w-][\w.-]*\.[A-Za-z][A-Za-z0-9]{1,7}|(?:[\w.-]+/)+[\w.-]+"
                   r"|\.[A-Za-z][\w-]{4,}(?:\.[\w-]+)*|(?:" + "|".join(ROOT_FILES) + r"))(?![\w/])", re.ASCII)


def _shared(named: set[str], files: set[str]) -> list[str]:
    """The files of `named` that `files` names too (review of sd:11326): the same path, or a bare name such as
    `build.py` and a path ending in that name, compared exactly per path part."""
    def same(one: str, other: str) -> bool:
        return one == other or ("/" not in one and other.rsplit("/", 1)[-1] == one) or (
            "/" not in other and one.rsplit("/", 1)[-1] == other)
    return sorted(name for name in named if any(same(name, other) for other in files))


#: Dashboard state and lane code: an item naming one of these builds alone, as bundles of them failed 3-8 review
#: rounds each (sd:12662). A named path matches a pattern's trailing parts, each part by `fnmatchcase`.
STATE_CODE = ("dashboard/sd_dashboard/v2/static/*.js", "lib/sd_db/build*.py", "lib/sd_db/retention.py",
              "lib/sd_db/writing.py", "bin/sd_lane.py")


#: Database migrations: low items naming one never group into a same-file bundle (sd:12703).
MIGRATIONS = ("lib/sd_db/schema/*.sql",)
#: Members of a bundle that holds two low items naming one file (sd:12703).
SAME_FILE_MAX = 3


def state_code(named: set[str], patterns: tuple[str, ...] = STATE_CODE) -> list[str]:
    """The files of `named` that are `STATE_CODE` (sd:12662): the full path, or a bare or partial one such as
    `home.js` or `static/home.js`, matched part by part against a pattern's last parts (review of sd:12662).
    ponytail: a bare `*.js` name in any repository reads as state code; it only keeps that item alone."""
    def hit(name: str) -> bool:
        parts = name.split("/")
        return any(len(parts) <= len(pattern) and all(map(fnmatch.fnmatchcase, parts, pattern[-len(parts):]))
                   for pattern in (pattern.split("/") for pattern in patterns))
    return sorted(name for name in named if hit(name))


def named_files(connection, item: int) -> set[str]:
    """The files `item`'s title and body name, compared exactly (sd:11326): its likely files in a bundle."""
    row = connection.execute("SELECT title, body FROM item WHERE id = ?", (item,)).fetchone()
    if row is None:
        return set()
    texts, pending = [row["title"] or ""], [row["body"]]
    try:
        pending = [json.loads(row["body"])] if row["body"] else []
    except (TypeError, ValueError, RecursionError):
        pass
    while pending:  # the strings of a body's sections, however nested
        value = pending.pop()
        if isinstance(value, str):
            texts.append(value)
        elif isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
    return {path.removeprefix("./").rstrip(".") for text in texts for path in _PATH.findall(text)} - {""}


def area_rounds(connection, *, now: datetime | None = None) -> dict[str, float]:
    """Per area, the blocking build rounds per item over the last `RISK_DAYS` (sd:11326), from the build runs of
    that window: each run's blocking rounds (`reads._run_rounds`) count for every item of its bundle."""
    since = ((now or datetime.now(UTC)) - timedelta(days=RISK_DAYS)).isoformat(timespec="seconds")
    from .runner import ALONE  # noqa: PLC0415 -- as `reads.review_costs` reads it

    # Per lead, each member's area with the last run it is in: a member a subset Retry cancelled on its own
    # (`ALONE`) is in the released runs up to its `run_count` and no later one, as `reads.review_costs` reads it
    # (review of sd:11326).
    members: dict[int, list[tuple[str, int | None]]] = {}
    for row in connection.execute("SELECT COALESCE(build.parent, build.id) AS lead, build.parent, "
                                  "build.result, build.run_count, item.fields "
                                  "FROM build JOIN item ON item.id = build.item WHERE build.scope = ?",
                                  (SCOPE,)):
        area = item_area(row)
        if area is not None:
            alone = row["parent"] is not None and (row["result"] or "").startswith(ALONE)
            members.setdefault(row["lead"], []).append((area, (row["run_count"] or 0) if alone else None))
    blocking: dict[str, int] = {}
    items: dict[str, int] = {}
    seen: set[tuple[int, int]] = set()
    prev = None
    for run in connection.execute("SELECT id, build, run, review_round, session_id, step, created_at, "
                                  "released_at FROM runner_run "
                                  "WHERE build IN (SELECT id FROM build WHERE scope = ?) "
                                  "ORDER BY build, run", (SCOPE,)):
        rounds, _ = reads._run_rounds(run, prev)  # noqa: SLF001 -- one count of a run's rounds
        prev = run
        if (run["created_at"] or "") < since:
            continue
        for index, (area, last_run) in enumerate(members.get(run["build"], ())):
            if last_run is not None and (run["released_at"] is None or run["run"] > last_run):
                continue
            blocking[area] = blocking.get(area, 0) + rounds
            if (run["build"], index) not in seen:
                seen.add((run["build"], index))
                items[area] = items.get(area, 0) + 1
    return {area: blocking.get(area, 0) / items[area] for area in items}


#: The `fields.risk` value of an item that adds a new mechanism (a command, flag, config key, state store, gate,
#: check, file kind or document type): it builds alone and carries a failure table before review round 1
#: (sd:11508); three such members of shared bundles drew most of their blockers from missing table rows.
MECHANISM = "mechanism"


def _fields(connection, item: int) -> dict:
    row = connection.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()
    try:
        fields = json.loads(row["fields"] or "{}") if row else {}
    except (TypeError, ValueError, RecursionError):
        fields = {}
    return fields if isinstance(fields, dict) else {}


def mechanism(connection, item: int) -> bool:
    """Whether `item` is marked `fields.risk` `mechanism`: it adds a new mechanism (sd:11508)."""
    return _fields(connection, item).get("risk") == MECHANISM


def risk(connection, item: int, history: dict[str, float]) -> tuple[bool, str]:
    """Whether `item` reads low risk for a big bundle, and why (sd:11326), `history` from `area_rounds`.

    `fields.risk` `low` or `normal` decides; else an item that names a `docs/work/` design (it moves state in
    steps, so it carries a failure table) is normal, and an item is low only when its area has build history in
    the window at no more than `RISK_ROUNDS` blocking rounds per item: an area with none is no evidence.
    """
    row = connection.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()
    try:
        fields = json.loads(row["fields"] or "{}") if row else {}
    except (TypeError, ValueError, RecursionError):
        fields = {}
    marked = fields.get("risk") if isinstance(fields, dict) else None
    if marked in ("low", "normal", MECHANISM):
        return marked == "low", f"marked risk={marked}"
    if any(path.startswith("docs/work/") for path in named_files(connection, item)):
        return False, "it names a docs/work design: a change that moves state in steps"
    area = item_area(row) if row else None
    if area is None:
        return False, "it has no area, so no review history"
    if area not in history:
        return False, f"area {area} has no build in the last {RISK_DAYS} days"
    rounds = history[area]
    if rounds > RISK_ROUNDS:
        return False, f"area {area} averaged {rounds:.2f} blocking rounds per item over {RISK_DAYS} days"
    return True, f"area {area} averaged {rounds:.2f} blocking rounds per item over {RISK_DAYS} days"


def bundle_plan(connection, items: list[int], riders: Collection[int] = ()) -> list[tuple[int, bool, str]]:
    """Which of `items`, in order, one bundle takes, and why: `(item, joined, why)` up to and with the first item
    left out (sd:11326). The bundle takes `bundle_max` slots, a mechanical item half of one (sd:8992), and
    `bundle_max_low` while every member reads low risk (`risk`). Low items whose named files (`named_files`)
    overlap group into one bundle of at most `SAME_FILE_MAX` members; a low item's overlap past that, on a
    `MIGRATIONS` file, or with a normal member's files, stops it (sd:12703, sd:12799). An item naming `STATE_CODE`
    builds alone (sd:12662). `riders`, the design rides that join it whatever its size, take no slot but
    are members all the same: one that reads normal keeps the bundle at `bundle_max` (review of sd:11326).

    The first item always joins, whatever the caps, the riders and the files say: a plan that took none left
    the claim a design-only bundle, its ride leading (class pass of sd:11326). A ride is the design of code in
    the bundle, so its files stop no code item: only code items' files overlap."""
    normal, low_cap = bundle_max(), max(bundle_max(), bundle_max_low())
    history = area_rounds(connection) if low_cap > normal else {}
    spent, all_low = 0.0, True
    plan: list[tuple[int, bool, str]] = []
    files: set[str] = set()
    normal_files: set[str] = set()  # a normal member's files: no low item shares them (sd:12799)
    capped = ""  # why a member keeps the bundle at `bundle_max`
    grouped: list[str] = []  # the files two low members share: the bundle stays at `SAME_FILE_MAX` (sd:12703)
    alone = ""  # why the bundle's first item takes no other: it is state code (sd:12662)
    for ride in riders:
        low, why = risk(connection, ride, history) if low_cap > normal else (False, "")
        if not low and all_low and why:
            capped = f"design ride sd:{ride} reads normal risk, {why}"
        all_low = all_low and low
    # A mechanism member that leads: nothing joins it (sd:11508). Its own name: `alone` is the state-code reason.
    mechanism_lead: int | None = None
    for item in items:
        if plan and (mechanism_lead or mechanism(connection, item)):
            why = (f"sd:{mechanism_lead} adds a new mechanism, so it builds alone" if mechanism_lead
                   else "it adds a new mechanism, so it builds alone")
            plan.append((item, False, why))
            return plan
        mechanism_lead = item if mechanism(connection, item) else None
        low, why = risk(connection, item, history) if low_cap > normal else (False, "")
        named = named_files(connection, item)
        shared = _shared(named, files)
        own = state_code(named)
        if plan and (alone or own):
            plan.append((item, False, alone or f"it names {', '.join(own[:3])}, state code that builds alone"))
            return plan
        if own:
            alone = f"sd:{item} names {', '.join(own[:3])}, state code that builds alone"
        if plan and low and (overlap := _shared(named, normal_files)):
            plan.append((item, False, f"it names {', '.join(overlap[:3])}, which normal-risk work in the "
                         "bundle changes"))
            return plan
        if plan and low and shared and (len(plan) >= SAME_FILE_MAX or state_code(set(shared), MIGRATIONS)):
            plan.append((item, False, f"it names {', '.join(shared[:3])}, already in the bundle"
                         + ("" if len(plan) < SAME_FILE_MAX else f" of {len(plan)}")))
            return plan
        if plan and grouped and len(plan) >= SAME_FILE_MAX:
            plan.append((item, False, f"the bundle groups {', '.join(grouped[:3])} and is full at {SAME_FILE_MAX}"))
            return plan
        if low and shared and not grouped:
            grouped = shared
        cap = low_cap if all_low and low else normal
        spent += _slots(connection, item)
        if plan and spent > cap:
            because = why if not low else capped
            plan.append((item, False, f"the bundle is full at {cap:g} slots" + (f": {because}" if because else "")))
            return plan
        if not low and all_low and why:
            capped = f"sd:{item} reads normal risk, {why}"
        files |= named
        if not low:
            normal_files |= named
        all_low = all_low and low
        plan.append((item, True, f"{'low' if low else 'normal'} risk" + (f": {why}" if why else "")))
    return plan


def bundled(connection, items: list[int], riders: Collection[int] = ()) -> int:
    """How many of `items`, in order, one bundle with the design rides `riders` takes (`bundle_plan`); the
    claim, auto-pickup and the Build dialog split bundles by it."""
    return sum(joined for _, joined, _ in bundle_plan(connection, items, riders))


def branch(lead: int) -> str:
    return f"build/sd-{lead}"


def worktree(repo: str, lead: int, *, root: Path | None = None) -> Path:
    return (root or Path.home() / "worktrees") / f"{Path(repo).name}-build-{lead}"


class _Moved(Exception):
    """A member's item moved after the press; the claim's writes roll back."""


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


_RECHECK = (f"EXISTS (SELECT 1 FROM item WHERE item.id = build.item AND item.status = 'ready' "
            f"AND item.kind IN ({', '.join(repr(kind) for kind in RUNNABLE_KINDS)})) "
            f"AND NOT EXISTS (SELECT 1 FROM build other WHERE other.item = build.item "
            f"AND other.id != build.id AND other.status IN {OWNING}) "
            f"AND NOT EXISTS ({_holding('build.item')})")


def claim(connection, *, owner: str, load: float | None, load_cap: float | None, interactive: list[dict] | None,
          root: Path | None = None, hosts: Collection[str | None] | None = None) -> dict | None:
    """Claim one bundle under one `BEGIN IMMEDIATE`; None when nothing may start now.

    The repository with room whose best queued build ranks first (priority,
    then queue time) gives up to `BUNDLE_MAX` of its queued builds. A member
    whose item moved after the press fails the re-check: the claim's writes
    roll back, that member ends `blocked` with the reason, and nothing else
    changes, so the next claim takes the rest.

    Each member's `item.branch` becomes the run's branch, so a design-only
    build is not left with an empty one (pack sd:6756).

    A claim takes only the rows whose repository's lane runs on one of
    `hosts` (`lane_hosts` when None), and skips the rest, unblocked, for
    their lane host's dispatcher; the run's owner names that host
    (`run_owner`, pack sd:7933). A queued build of its own whose repository
    `queue` would now refuse (unmanaged, no remote: `_repo_refusal`) ends
    `blocked` with that reason before the bundle is picked, its item left as
    it is, and the same claim goes on to the next repository (pack sd:6103).
    """
    hosts = lane_hosts(connection) if hosts is None else hosts
    with transaction(connection):
        if restoration_pending(connection):
            raise BuildRefused(RESTORING)
        _requeue_beat_blocked(connection, hosts)
        queued = connection.execute(
            "SELECT build.id, build.item, build.parent, build.run_count, item.repo, "
            f"item.priority, item.fields, {LEAD_FIELDS}, repo.lane_host "
            "FROM build JOIN item ON item.id = build.item "
            "LEFT JOIN repo ON repo.path = item.repo "
            "WHERE build.status = 'queued' AND build.scope = ? AND item.repo IS NOT NULL "
            "ORDER BY item.priority IS NULL, item.priority, build.queued_at, build.id", (SCOPE,)).fetchall()
        lanes = {row["id"]: _route(connection, row["lane_host"], _lead(row)) for row in queued}
        if None in hosts and overload_fallback():
            # A satellite over its load cap claims nothing: with `sd.overload_fallback` set to 1, the hub builds its
            # fresh rows of a repository checked out here, under the hub's caps (sd:8991); unset, they wait for the
            # satellite (sd:10823). A retry stays on its lane: its work is in that lane's worktree.
            over = {host for host in set(lanes.values()) - set(hosts) if host and overloaded(connection, host)}
            lanes = {row["id"]: None if (lanes[row["id"]] in over and _lead(row) is None
                                         and _checked_out(row["repo"])) else lanes[row["id"]]
                     for row in queued}
        if None in hosts:
            # The hub blocks another host's row once that host's dispatcher went quiet: a lane moved after the
            # press, or a dispatcher that died after it, would leave the item locked with no word. A fresh beat
            # that names a `why` leaves the row queued, as that reason may last one tick (review round 5), until
            # `STUCK_TICKS` beats in a row name one (sd:8081). Only once every row is routed (sd:8991).
            for row in queued:
                away = lanes[row["id"]]
                gone = (dispatcher_gone(connection, away) or dispatcher_stuck(connection, away)
                        if away is not None and away not in hosts else None)
                if gone:
                    _refuse(connection, row, f"item {row['item']}'s lane runs on {away}, and {gone}")
        available = room(connection, load=load, load_cap=load_cap, interactive=interactive, hosts=hosts)
        if available["why"]:
            return None
        # A bundle drop's new lead has no run, so it routes by the lane as it reads now; its kept work is in a
        # worktree on the host that ran the ended run. A lane moved since would build it there fresh (round 16).
        for row in queued:
            kept = _kept_host(connection, row)
            if kept is not None and lanes[row["id"]] in hosts and lanes[row["id"]] != lane_of(connection, kept[1]):
                _refuse(connection, row, f"its kept work is in a worktree on {kept[1] or 'the hub'}, which ran build "
                                         f"run {kept[0]}, but its lane moved; drop or Build its items again there")
        # A bundle a usage limit queued again resumes its worktree and session (below), which stay on the host
        # that ran it: a lane moved since would claim it where neither is, so the whole bundle blocks, saying
        # where its work is (review of build/sd-1557).
        for row in queued:
            lead = _lead(row)
            last = connection.execute("SELECT id, owner, step, outcome FROM runner_run WHERE build = ? "
                                      "ORDER BY run DESC LIMIT 1", (lead,)).fetchone() if lead else None
            if (last is not None and last["outcome"] == RATE_LIMITED and last["step"] not in LANE_STEPS
                    and lanes[row["id"]] in hosts and lanes[row["id"]] != lane_of(connection, run_host(last["owner"]))):
                ran_on = run_host(last["owner"]) or "the hub"
                _refuse(connection, row, f"build run {last['id']} hit the usage limit on {ran_on}, whose worktree "
                                         f"and session it resumes, but its lane moved; move its lane back to "
                                         f"{ran_on} and Retry it, or Build its items again here")
        # A paused repository's builds stay queued, unclaimed, until Resume (sd:11820).
        halted = paused_repos(connection)["paused"]
        queued = [row for row in queued if lanes[row["id"]] in hosts and not _refused_repo(connection, row)
                  and not is_paused(halted, row["repo"])]
        # A bundle's work is on its lead's branch in the repository of the run that made it, not wherever its item
        # reads now: a lead moved since would build fresh there, and a member moved since would still be briefed and
        # delivered from the old one (round 20). The lead blocks; the member leaves the bundle (`ALONE`). Its commits
        # stay on the lead's branch: once the lead ran, it is left out of that run as a subset Retry leaves one
        # (`LEFT_OUT`), so the next run's split check holds the branch; a drop's kept lead that never ran blocks
        # below, and Build takes its items fresh (round 21).
        for row in queued:
            home = _work_repo(connection, row)
            if home is None or paths.same(home, row["repo"]):
                continue
            if row["parent"] is None:
                _refuse(connection, row, f"its work is on branch {branch(row['id'])} in {home}, but its item moved "
                                         f"to {row['repo']}; move it back, or Build it again there")
                continue
            reason = (f"{ALONE}build: its item moved to {row['repo']}, away from its bundle's work in {home}; "
                      f"Build it again there")
            reason += left_mark(connection, row["parent"])
            connection.execute("UPDATE build SET status = 'cancelled', ended = ?, result = ? "
                               "WHERE id = ? AND status = 'queued'", (clock(), reason, row["id"]))
            add_note(connection, row["item"], "comment", f"Build {row['id']} left its bundle: {reason}")
        # A member that left a bundle with work after it queued (moved above, cancelled, refused at a claim) leaves
        # its commits on the lead's branch, which the lane would ship with the lead's: the lead blocks (round 21).
        # A done item's commits may stay: the merge closes nothing open; one left out (`LEFT_OUT`) the split check
        # reads at the run's start. A queued member is checked here against the work's repository too, as its item
        # reads now: one whose item lost its repository (round 22), or moved to one whose lane runs on another host
        # (round 23), is not in `queued`, so no check above saw it. It blocks, and counts as left.
        for row in queued:
            home = _work_repo(connection, row) if row["parent"] is None else None
            if home is None:
                continue
            found = _strays(connection, row["id"], home, ("queued",))
            for one in found:
                if one["status"] == "queued":
                    _refuse(connection, one, f"item {one['item']} has no repository; set one, then Build it again"
                            if one["repo"] is None else f"its item moved to {one['repo']}, away from its bundle's "
                            f"work in {home}; Build it again there")
            strays = [one["item"] for one in found]
            if strays:
                _refuse(connection, row, left_with_commits(strays, branch(row["id"])))
        queued = [row for row in queued if connection.execute(
            "SELECT status FROM build WHERE id = ?", (row["id"],)).fetchone()[0] == "queued"]
        # A member whose lead is not in this claim's group (moved to planning, refused, or the member moved to another
        # repository) would lead its own fresh branch, past the lead's branch, which holds the bundle's work, a bundle
        # drop's cherry-picks alone (rounds 15 and 19).
        leads = {row["id"]: row["repo"] for row in queued}
        for row in queued:
            if row["parent"] is not None and leads.get(row["parent"]) != row["repo"]:
                _refuse(connection, row, f"its lead, build {row['parent']}, is no longer queued in "
                                         f"{row['repo']}, and its branch {branch(row['parent'])} holds the "
                                         f"bundle's work")
        queued = [row for row in queued if row["parent"] is None or leads.get(row["parent"]) == row["repo"]]
        # A ride whose design was written for another repository, its item moved since, joins no bundle: it
        # would close with that repository's design (review of sd:10096). Build runs its design again here.
        for row in queued:
            if _rides(connection, row) and draft_design(connection, row["item"]) is None:
                _refuse(connection, row, f"item {row['item']} has no design written for {row['repo']}; "
                                         f"Build it again to run its design there")
        queued = [row for row in queued if connection.execute(
            "SELECT status FROM build WHERE id = ?", (row["id"],)).fetchone()[0] == "queued"]
        # A fresh item that touches what a bundle in the lane changes waits for that merge (sd:11408).
        passing: dict[str, tuple[int, Any]] = {}
        held_back = lane_holds(connection, [row for row in queued if row["parent"] is None and not row["run_count"]
                                            and not _rides(connection, row)], passing)
        for row in queued:
            if row["id"] in held_back:
                note_once(connection, row["item"], held_back[row["id"]])
        queued = [row for row in queued if row["id"] not in held_back]
        # A fresh design row rides a code bundle and never leads one (sd:10096); one that ran leads its Retry.
        best = next((row for row in queued if room_for(available, row["repo"], urgent=_leads_beside(row)) > 0
                     and not _rides(connection, row)), None)
        if best is None:
            return None
        repo, past = best["repo"], None
        others = [row for row in queued if row["repo"] == repo and row["id"] != best["id"]]
        if best["parent"] is None and not best["run_count"]:
            # A fresh urgent lead takes its own area's later items; an ordinary one leaves them and urgent items to
            # their own (sd:9700), split as pickup split them (`bundle_of`, review of sd:11327).
            # A ride never leads and takes no slot, so it joins either, or an urgent one waited on an urgent lead forever
            # (review of sd:10096).
            slot = bundle_of(connection, [row for row in queued if row["repo"] == repo and row["parent"] is None
                                      and not row["run_count"] and not _rides(connection, row)],
                             _riding(connection, repo))
            others = [row for row in others if _rides(connection, row) or (
                row["id"] in slot and slot[row["id"]] == slot[best["id"]])]
            # The ordinary bundle a P1 leads past a lane hold takes only its own rides (sd:13585).
            past = passing[repo][1] if repo in passing and slot[best["id"]] is None else None
        bundle, plan = _bundle(connection, [best, *others], past)
        # A dependency reopened since the press holds the build: dispatch's start reads it too (pack sd:9570).
        # So does a design member whose ruling was taken back since its Retry: a bundle that ran before claims
        # whole (`_bundle`), so it holds as one a dependency holds (class pass of sd:10096).
        # A design that rides this bundle holds none of its members (review of sd:10096).
        # Fresh or retried: a retried design row is no ride, and it is aboard all the same (class pass).
        # A paused design is aboard but no ride: a member that waits on it waits (`riders`, sd:11231).
        riding = riders(connection, [row["item"] for row in bundle])
        waiting = [(row, why) for row in bundle if (why := paused(connection, row["item"], riding=riding)
                                                    or design_waits(connection, row["item"]))]
        # Ran before means work to resume: a run, a drop's kept work, or members on the lead's branch. A drop's
        # solo row counts a run with no run row (`drop_writes`); held as a retry it would park with nothing for
        # Retry to resume, so it holds as a fresh build does (review of build/sd-1306).
        resumable = (queue_state(connection, bundle[0]["id"])["run"] is not None
                     or _kept_host(connection, bundle[0]) is not None)
        retried = bool(waiting) and (resumable or any(row["parent"] is not None for row in bundle))
        held = "; ".join(f"item {row['item']} {why}" for row, why in waiting)
        stamp = clock()
        if retried:
            # A member the waiting ones need leaves the bundle, as a subset Retry leaves one out (`LEFT_OUT`):
            # held with them it could never build, and its Build would retry this bundle (review of sd:9570).
            # It leaves before any row is refused, so one that waits itself leaves too (review of build/sd-1306).
            # A drop's kept lead that never ran leaves its member too: its Retry resumes the split branch once the
            # member is done (review of build/sd-1306).
            needed = _needed(connection, [row["item"] for row, _ in waiting], riding=riding)
            # A kept lead's marker names the kept run, which `left_out` reads as run 0. Unlike a member that leaves
            # before the claim (round 21), this one may be marked done by hand, and the lead then resumes the
            # split branch: only the marker makes its first run check that branch (review of build/sd-1306).
            mark = left_mark(connection, bundle[0]["id"]) or (
                f": {LEFT_OUT}{kept[0]}" if (kept := _kept_host(connection, bundle[0])) else ": its lead waits on it")
            for row in bundle[1:]:
                if row["item"] in needed and resumable and connection.execute(
                        "UPDATE build SET status = 'cancelled', ended = ?, result = ? "
                        "WHERE id = ? AND status = 'queued'",
                        (stamp, f"{ALONE}build{mark}", row["id"])).rowcount:
                    add_note(connection, row["item"], "comment",
                             f"Build {row['id']} left its bundle: its lead waits on it ({held}); "
                             f"Build it to build it on its own")
        for row, why in waiting:
            if not _alone(connection, row["id"]):
                _refuse(connection, row, f"item {row['item']} {why}")
        if retried:
            # A bundle that ran before holds whole: a member left queued would lead a new branch and worktree, and
            # Retry would lose the checkout it resumes (review of sd:9570).
            for row in [row for row in bundle if not _alone(connection, row["id"])]:
                _refuse(connection, row, f"its bundle waits: {held}")
                # Parked, as a blocked run parks its items: auto-pickup takes unparked items only, so no member is
                # built alone on a new branch; Retry unparks them onto this one (review of sd:9570).
                park(connection, row["item"], ("ready",), stamp, WAIT_PARKED.format(lead=bundle[0]["id"], held=held))
        if waiting:
            return None
        lead = bundle[0]["id"]
        ids = [row["id"] for row in bundle]
        marks = ", ".join("?" for _ in ids)
        try:
            with transaction(connection):
                stamp = clock()
                taken = connection.execute(
                    f"UPDATE build SET status = 'running', started = ?, ended = NULL, "
                    f"parent = CASE WHEN id = ? THEN NULL ELSE ? END "
                    f"WHERE id IN ({marks}) AND status = 'queued' AND scope = ? AND {_RECHECK}",
                    (stamp, lead, lead, *ids, SCOPE)).rowcount
                if taken != len(ids):
                    raise _Moved
                connection.execute("UPDATE build SET budget_minutes = ? WHERE id = ?",
                                   (budget_minutes(connection, [row["item"] for row in bundle]), lead))
                # A bundle a usage limit queued again resumes as a loss retry does: its step, session and round
                # (advisory of pack sd:9907, sd:9973). Any other claim starts fresh.
                last = connection.execute("SELECT step, session_id, review_round, outcome FROM runner_run "
                                          "WHERE build = ? ORDER BY run DESC LIMIT 1", (lead,)).fetchone()
                limited = last is not None and last["outcome"] == RATE_LIMITED and last["step"] not in LANE_STEPS
                # A limit in a fix resumes that fix, not the review after it: a review there would charge its
                # blockers another round (review of build/sd-1557).
                step = (last["step"] if last["step"] == "fixing" else RESUME.get(last["step"] or "claimed",
                        last["step"] or "claimed")) if limited else "claimed"
                ident = _open_run(connection, lead, repo=repo, owner=run_owner(owner, lanes[lead]),
                                  step=step,
                                  model=_model(connection, [row["item"] for row in bundle]),
                                  work=worktree(repo, lead, root=root), stamp=stamp,
                                  session_id=last["session_id"] if limited else None,
                                  review_round=last["review_round"] if limited else None)
                for row in bundle:
                    transition(connection, row["item"], "in_progress", who="build",
                               reason=f"build run {ident} claimed build {row['id']}")
                    set_item_fields(connection, row["item"], branch=branch(lead))
                # Why each item joined the bundle or stopped it, for the operator (sd:11326).
                for item, joined, why in plan:
                    add_note(connection, item, "comment",
                             f"Bundle of build {lead}: {'joined' if joined else 'left out'}, {why}")
                # The slot this claim took, kept on the lead for `room` (`SLOT`): an urgent edit later moves no run.
                connection.execute(f"UPDATE item SET fields = json_set(COALESCE(fields, '{{}}'), '$.{SLOT}', ?) "
                                   "WHERE id = ? AND json_valid(COALESCE(fields, '{}'))",
                                   ("beside" if _leads_beside(best) else "bundle", bundle[0]["item"]))
        except _Moved:
            moved = connection.execute(
                f"SELECT build.id, build.item, item.status FROM build JOIN item ON item.id = build.item "
                f"WHERE build.id IN ({marks}) AND NOT ({_RECHECK})", ids).fetchall()
            for row in moved:
                _refuse(connection, row, _held(connection, row["item"])
                        or f"item {row['item']} moved to {row['status']} after the press")
            return None
        return run(connection, ident)


def changed_paths(repo: str, branch: str, base: str = "main") -> set[str] | None:
    """The paths `branch` changes against `origin/<base>` in `repo`, a stored key such as `~/repos/x`, or None
    when git cannot say. It runs inside the claim's write transaction, so its timeout is short."""
    try:
        # --no-renames: a rename lists its old path too, which an item may still name (review of sd:11408).
        done = subprocess.run(["git", "-C", str(paths.expand(repo)), "diff", "--name-only", "--no-renames", "-z",
                               f"origin/{base}...{branch}", "--"], env=paths.git_env(),
                              capture_output=True, timeout=10, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError, paths.PathRefused):
        return None
    if done.returncode != 0:
        return None
    return {path for path in done.stdout.decode("utf-8", "surrogateescape").split("\0") if path}


def names_path(text: str, path: str) -> bool:
    """Whether `text` names `path` whole: `bin/a.py`, `./bin/a.py` and `bin/a.py:12` do; `bin/a.pyc` and
    `x/bin/a.py` do not."""
    return re.search(rf"(?:(?<![\w./-])|(?<=(?<![\w.])\./)){re.escape(path)}(?![\w/-]|\.\w)", text) is not None


#: A body's `Files:` or `Check:` section, to its paragraph's end or the next `Label:` sentence: the only text
#: `lane_holds` reads a path from. Prose elsewhere cites history or an example, and a hold by it kept a P1
#: hotfix waiting four days (sd:13585, operator ruling note #124959).
#: A section ends at a blank line, a heading, or a `Label:` -- up to three words, bold or not -- that starts a
#: line or follows a sentence's end; a bullet does not end it, so `- Makefile: x` stays a cited line.
LABEL = r"\**[A-Z][\w-]*(?:[ \t][\w-]+){0,2}\**:\**(?=\s|\Z)"
CITED = re.compile(rf"(?<![\w-])(?:Files|Check):(.*?)(?=\n[ \t]*\n|\n[ \t]*#|\n[ \t]*{LABEL}"
                   rf"|(?<=[.;!?])[ \t]+{LABEL}|\Z)", re.S)


def cited_text(body: str) -> str:
    """The text of `body`'s `Files:` and `Check:` sections (`CITED`), one per line; "" when it has none."""
    return "\n".join(match.group(1) for match in CITED.finditer(body or ""))


#: Pending entries a repository's lane may hold before its fresh builds wait (sd:13237): a build that starts
#: behind a longer queue goes stale there before its turn.
LANE_PENDING_CAP = 6


def crowded_lane(connection, repo: str) -> str:
    """Why `repo`'s fresh builds wait for its lane to drain, or "": its lane holds more than `LANE_PENDING_CAP`
    pending entries (sd:13237). A repository whose remote names no GitHub repository has no lane.

    The reason names no count, so `note_once` writes it once, not once a tick as the count moves.
    """
    from .protection import github_slug  # noqa: PLC0415 -- protection imports more than a claim needs

    probe = paths.keys(repo)  # the row is stored by its `~/` key; a caller may pass the expanded path
    row = connection.execute(f"SELECT remote FROM repo WHERE path IN ({paths.placeholders(probe)})", probe).fetchone()
    slug = github_slug(row["remote"] if row else None)
    if slug is None:
        return ""
    repository = "/".join(slug).lower()
    prefix = f"{reads.LANE_KEYS[0]}{repository}:"
    pending = 0
    for (body,) in connection.execute(
            "SELECT body FROM state WHERE id IN (SELECT MAX(id) FROM state WHERE kind = 'checkpoint' "
            "AND key >= ? AND key < ? GROUP BY key)", (prefix, prefix[:-1] + ";")):
        try:
            entry = json.loads(body)
        except (TypeError, ValueError):
            continue
        pending += isinstance(entry, dict) and entry.get("status") == "pending"
    if pending <= LANE_PENDING_CAP:
        return ""
    return (f"Build waits: the lane of {repository} has more than {LANE_PENDING_CAP} pending entries; it starts "
            f"once the lane drains to {LANE_PENDING_CAP} (sd:13237)")


def lane_holds(connection, rows: list, passing: dict | None = None) -> dict[int, str]:
    """Which fresh queued `rows` wait for a bundle of their repository in the lane, each with why (sd:11408).

    A bundle in the lane frees the repository's slot (sd:8277), so the next bundle branches from a main
    without it and conflicts at prepare when both touch one file. A row waits when its item's body's `Files:`
    or `Check:` section (`cited_text`, sd:13585) names a path that bundle's branch changes (`git diff
    --name-only origin/<base>...<branch>`, the row's `policy.base` or main, sd:12894), or its area is a member's. A branch git cannot read holds nothing: a merged and deleted branch reads so too, and a
    wrong hold stalls the repository, where a missed one costs one conflict rebuild.

    An urgent item never waits (sd:9700); the first P1 or hotfix item a hold meets passes with its area
    (`passed`, sd:13585). A non-urgent row also waits while its repository's lane holds more than `LANE_PENDING_CAP` pending
    entries (`crowded_lane`, sd:13237).

    Only a run at `enqueued` holds: an unmanaged repository's draft pull request sits there too
    (`DRAFT_PULL` in `detail`) but never lands in our main, and a run at `checking` or `cleaning` has merged.
    A pending or running lane entry of the repository holds by itself (`_lane_branches`): after `sd-ship lane
    retry` or a hand enqueue no enqueued run covers it (lane review of build/sd-3388).

    Another item's open pull request that is not moving through the lane holds every row of its repository
    (`open_pulls`, sd:12895): it is the repository's open bundle though no run is live, as a hand merge waits.
    """
    from .draft import item_text  # noqa: PLC0415 -- draft imports this module
    held: dict[int, str] = {}
    lanes: dict[str, list] = {}
    pulls: dict[str, list[tuple[int, str]]] = {}
    entries = None
    crowds: dict[str, str] = {}
    firsts: dict[int, Any] = {}
    for row in rows:
        if "lead_fields" in row.keys() and _leads_beside(row):
            continue  # an urgent item never waits, the machine cap aside (sd:9700)
        item = connection.execute("SELECT priority, fields FROM item WHERE id = ?", (row["item"],)).fetchone()
        if item is not None and (item["priority"] == 1 or item_hotfix(item)):
            firsts[row["id"]] = item  # passes below, as `passed` says (sd:13585)
        repo = row["repo"]
        if repo not in crowds:
            crowds[repo] = crowded_lane(connection, repo)
        if crowds[repo]:
            held[row["id"]] = crowds[repo]
            continue
        if repo not in pulls:
            entries = reads.lane_entries_by_item(connection) if entries is None else entries
            pulls[repo] = open_pulls(connection, repo, entries)
        try:
            own = _pull_url(connection, row["item"])
        except SdDbError:
            own = None
        # The row's own pull request, linked on it or on another item, is its branch, not another bundle. A
        # design draft run is read-only and opens no bundle pull request, so none holds it (lead review of
        # build/sd-3388); a written design rides a code bundle, which waits itself.
        pull = None if work_kind(connection, row["item"]) == DESIGN_KIND else next(
            ((item, url) for item, url in pulls[repo] if item != row["item"] and url != own), None)
        if pull is not None:
            held[row["id"]] = (f"Build waits on open pull request {pull[1]} of sd:{pull[0]}: one open bundle "
                               f"branch per repository; it builds after that one merges or closes (sd:12895)")
            continue
        if repo not in lanes:
            lanes[repo] = []
            from .repos import declarations  # noqa: PLC0415 -- lazy, as `item_text` above
            base = writes.policy_base(declarations(connection, repo)) or "main"
            for run_row in connection.execute(
                    "SELECT runner_run.build, runner_run.branch FROM runner_run JOIN build "
                    "ON build.id = runner_run.build WHERE runner_run.released_at IS NULL "
                    "AND runner_run.outcome IS NULL AND runner_run.step = 'enqueued' "
                    "AND substr(COALESCE(runner_run.detail, ''), 1, ?) != ? "
                    "AND build.scope = ? AND runner_run.repo = ? ORDER BY runner_run.created_at",
                    (len(DRAFT_PULL), DRAFT_PULL, SCOPE, repo)).fetchall():
                areas = {(member["id"], area) for member in connection.execute(
                    "SELECT item.id, item.fields FROM build JOIN item ON item.id = build.item "
                    "WHERE (build.id = ? OR build.parent = ?) AND build.status != 'cancelled'",
                    (run_row["build"], run_row["build"])) if (area := item_area(member))}
                lanes[repo].append((run_row["branch"], changed_paths(repo, run_row["branch"], base) or set(), areas,
                                    ""))
            entries = reads.lane_entries_by_item(connection) if entries is None else entries
            listed = {b for b, _c, _a, _h in lanes[repo]}
            for branch_name, head, members in _lane_branches(connection, repo, entries, listed):
                areas = {(member["id"], area) for member in connection.execute(
                    f"SELECT id, fields FROM item WHERE id IN ({', '.join('?' for _ in members)})", members)
                    if (area := item_area(member))}
                # Its queued head, not the bare branch: a forwarded entry may exist only as origin/<branch>
                # here. A head git cannot read holds every row: `None`, unanswerable (lead review of sd-3388).
                # Each member is listed with no area, so its own entry never holds it.
                lanes[repo].append((branch_name, changed_paths(repo, head, base) if head else None,
                                    areas | {(member, "") for member in members}, head or "none recorded"))
        if not lanes[repo]:
            continue
        text = cited_text(item_text(connection, row["item"])[1])  # never the title or prose (sd:13585)
        area = item_area(row)
        for branch_name, changed, areas, head in lanes[repo]:
            if changed is None:
                if all(m != row["item"] for m, _a in areas):  # its own entry's item is not held by it
                    held[row["id"]] = (f"Build waits on bundle {branch_name} in the lane: git cannot read its "
                                       f"queued head {head[:12]}, so what it changes is unknown; it joins the "
                                       f"next bundle after that merges (sd:11408)")
                    break
                continue
            named = sorted(path for path in changed if names_path(text, path))
            # An item's own skipped build in that bundle holds nothing (review of sd:11408).
            if named or (area is not None and any(a == area and m != row["item"] for m, a in areas)):
                why = f"it names {named[0]}, which that branch changes" if named else f"it shares area {area}"
                held[row["id"]] = (f"Build waits on bundle {branch_name} in the lane: {why}; it joins the next "
                                   f"bundle after that merges (sd:11408)")
                break
    leads = passed(connection, rows, held, firsts)
    if passing is not None:
        passing.update(leads)  # the claim asks it of each ride, which is no row here (`takes_ride`)
    return held


def takes_ride(connection, lead, bundle: list, ride) -> bool:
    """Whether the bundle of code rows `bundle`, led past a lane hold by the P1 item row `lead`, takes the fresh
    design row `ride`: one of the P1's area, or one the bundle waits on (`_needed`), as a mechanism lead takes
    its rides (`_bundle`). Every other ride joins the next bundle (last review of build/sd-3574). `bundle` is
    the code rows the plan took, never one it left out, whose design would ride without it (ruling round)."""
    return kin(lead, ride) or ride["item"] in _needed(connection, [row["item"] for row in bundle])


def passed(connection, rows: list, held: dict[int, str], firsts: dict) -> dict[str, tuple[int, Any]]:
    """`held` with each repository's first held P1 or hotfix row (`firsts`, its item row by row id) let pass,
    and every other unheld row of that repository waiting unless it is of the passed item's area: the passed
    row leads an ordinary bundle, which takes only a P1's own area (sd:9700, review of build/sd-3574). A
    repository where no hold met a P1 is left as it was. An urgent row builds beside, apart, so it never waits;
    a design row joins no code bundle here (a ride is the claim's, `takes_ride`), so none waits either; a held
    P1 of the passed area passes with it. Returns each such repository's passed item, id and row."""
    leads: dict[str, tuple[int, Any]] = {}
    for row in rows:
        if row["id"] in firsts and row["id"] in held and row["repo"] not in leads:
            leads[row["repo"]] = (row["item"], firsts[row["id"]])
            del held[row["id"]]
    for row in rows:
        found = leads.get(row["repo"])
        if found is None or row["item"] == found[0] or ("lead_fields" in row.keys() and _leads_beside(row)):
            continue
        if row["id"] in held:
            if row["id"] in firsts and kin(found[1], firsts[row["id"]]):
                del held[row["id"]]
            continue
        item = connection.execute("SELECT fields FROM item WHERE id = ?", (row["item"],)).fetchone()
        if (item is None or not kin(found[1], item)) and work_kind(connection, row["item"]) != DESIGN_KIND:
            held[row["id"]] = (f"Build waits: P1 sd:{found[0]} builds past the lane hold and takes only its own "
                               f"area's items; it joins the next bundle (sd:13585)")
    return leads


def _lane_branches(connection, repo: str, lanes: dict, listed: set) -> list[tuple[str, str, list[int]]]:
    """Each branch of `repo` a pending or running lane entry carries, not in `listed`, with its newest entry's
    queued head (`expected_head`, "" when it names no commit id) and the items it delivers, in enqueue order.
    The entry names the repository by its GitHub `owner/name`; a repository with no GitHub remote has no lane
    entry to read. `lanes`, `reads.lane_entries_by_item` read once."""
    probe = paths.keys(repo)
    home = connection.execute(f"SELECT remote FROM repo WHERE path IN ({paths.placeholders(probe)})",
                              probe).fetchone()
    name = github_repository(home["remote"]).lower() if home is not None else ""
    if not name:
        return []
    found: dict[str, tuple[int, dict]] = {}
    for entries in lanes.values():
        for key, first, entry in entries:
            found.setdefault(key, (first, entry))
    branches: dict[str, tuple[str, list[int]]] = {}
    for _first, entry in sorted(found.values(), key=lambda each: each[0]):
        branch_name = entry.get("branch")
        if (entry.get("status") in ("pending", "running") and isinstance(branch_name, str) and branch_name
                and str(entry.get("repository") or "").lower() == name and branch_name not in listed):
            head = entry.get("expected_head")
            head = head if isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head) else ""
            members = branches.get(branch_name, ("", []))[1]
            members.extend(item for item in reads.lane_delivered(entry) if item is not None and item not in members)
            branches[branch_name] = (head, members)
    return [(branch_name, head, members) for branch_name, (head, members) in branches.items()]


def open_pulls(connection, repo: str, lanes: dict) -> list[tuple[int, str]]:
    """Each open item of `repo` whose newest ship receipt names a pull request not yet merged or closed, with its
    url, oldest item first (sd:12895). `lanes`, `reads.lane_entries_by_item` read once.

    The receipt `sd-ship prepare` writes is the bundle's identity: a contribution `pull_url` also tracks a
    coworker's pull request linked to a review task, which is no bundle of ours (lane review of build/sd-3388),
    and a shipped pull request the contribution sync has yet to link is one. The newest receipt per item counts,
    as `contributions.link_shipped` reads it; one at `merged` holds nothing. Its `pull_request` names the pull
    request, else its `opened_pull_request`: a first prepare whose review request failed saves only that. The pull request's state is the
    observer's, else the item's lane notes; an unread one counts as open (`_url_waits`). An item whose newest
    standing lane entry is pending or running is in the lane: `lane_holds` holds by that entry's branch instead.

    Only a pull request proved this repository's counts (review of build/sd-3388): the repository is managed
    (an unmanaged one's builds end in drafts its owners merge, pack sd:7868), the item's repository is matched
    by `paths.keys`, and the receipt and its pull request name the repository's own GitHub remote; a receipt
    that does not read names no repository, so it holds nothing here."""
    from .contributions import PULL, _url  # noqa: PLC0415 -- contributions imports this module
    probe = paths.keys(repo)
    marks = paths.placeholders(probe)
    home = connection.execute(f"SELECT managed, remote FROM repo WHERE path IN ({marks})", probe).fetchone()
    name = github_repository(home["remote"]).lower() if home is not None and home["managed"] else ""
    if not name:
        return []
    newest: dict[int, tuple[int, dict]] = {}
    for row in connection.execute(
            "SELECT id, body FROM state WHERE id IN (SELECT MAX(id) FROM state WHERE kind = 'checkpoint' "
            "AND key >= 'ship:' AND key < 'ship;' GROUP BY key) AND json_valid(body) "
            "AND lower(json_extract(body, '$.repository')) = ?", (name,)):
        try:
            receipt = json.loads(row["body"])
        except (TypeError, ValueError):
            continue
        item = receipt.get("item") if isinstance(receipt, dict) and receipt.get("protocol") == 1 else None
        if type(item) is int and (item not in newest or row["id"] > newest[item][0]):
            newest[item] = (row["id"], receipt)
    open_items = {row["id"] for row in connection.execute(
        f"SELECT id FROM item WHERE repo IN ({marks}) AND status NOT IN ('done', 'cancelled')", probe)}
    found = []
    for item in sorted(newest.keys() & open_items):
        receipt = newest[item][1]
        if receipt.get("phase") == "merged":
            continue
        standing = [entry for _key, _first, entry in lanes.get(item, []) if entry.get("status") != "cancelled"]
        if standing and standing[-1].get("status") in ("pending", "running"):
            continue
        # A first prepare whose review request failed recorded its open pull request apart (bin/sd-ship).
        pull = receipt.get("pull_request") or receipt.get("opened_pull_request")
        try:
            url = _url(pull.get("url") if isinstance(pull, dict) else None)
        except SdDbError:
            continue
        match = PULL.fullmatch(url)
        if match is None or f"{match[1]}/{match[2]}" != name:
            continue
        if _url_waits(connection, item, url):
            found.append((item, url))
    return found


def note_once(connection, item: int, body: str) -> None:
    """`body` as a comment on `item` unless it already carries that exact one: a claim runs every tick."""
    if connection.execute("SELECT 1 FROM note WHERE item = ? AND kind = 'comment' AND body = ? LIMIT 1",
                          (item, body)).fetchone() is None:
        add_note(connection, item, "comment", body)


def queued_fresh(connection, repo: str) -> list[dict]:
    """`repo`'s queued fresh builds (no parent, never run), as `{id, title, priority, fields}` in queue order: the
    rows a claim bundles with a new press, for the Build dialog's plan (pack sd:9484)."""
    return [dict(row) for row in connection.execute(
        "SELECT item.id, item.title, item.priority, item.fields FROM build JOIN item ON item.id = build.item "
        "WHERE build.status = 'queued' AND build.scope = ? AND build.parent IS NULL "
        "AND build.run_count = 0 AND item.repo = ? ORDER BY build.queued_at, build.id",
        (SCOPE, repo))]


def _bundle(connection, rows: list, past=None) -> tuple[list, list[tuple[int, bool, str]]]:
    """The queued rows of one repository a claim takes, best first, and the plan that sized it (`bundle_plan`).

    A bundle that ran before claims alone, its old lead first, so its run
    gets the lead's branch and worktree back (pack sd:6020), with no plan;
    fresh rows bundle with fresh rows only, as many as `bundled` takes. `past`, the P1 item row that leads a
    fresh bundle past a lane hold, limits its rides (`takes_ride`).
    """
    best = rows[0]
    group = best["parent"] or (best["id"] if best["run_count"] else None)
    if group is None:
        # A design whose question reopened since its press waits for the ruling (sd:10096).
        fresh = [row for row in rows if row["parent"] is None and not row["run_count"] and not (
            _rides(connection, row) and design_waits(connection, row["item"]))]
        # A paused design is no ride (`riders`): it stays queued, out of the bundle, until Unpark (sd:11231).
        ride = riders(connection, [row["item"] for row in fresh if _rides(connection, row)])
        fresh = [row for row in fresh if not _rides(connection, row) or row["item"] in ride]
        # A ride takes no slot, so the cap counts code rows only and every ride joins: one cut past the
        # cap lost a later ride its code item waits on (review of sd:10096).
        code = [row for row in fresh if not _rides(connection, row)]
        plan = bundle_plan(connection, [row["item"] for row in code],
                           [row["item"] for row in fresh if _rides(connection, row)])
        taken = {row["id"] for row in code[:sum(joined for _, joined, _ in plan)]}
        rides = {row["item"] for row in fresh if _rides(connection, row)}
        if code and mechanism(connection, code[0]["item"]):
            # A mechanism lead builds alone (sd:11508): only the designs it waits on join it, directly or through
            # other open items, as every dependency reader follows them (`_needed`): a design of its design too.
            rides &= _needed(connection, [code[0]["item"]])
        if past is not None:  # led past a lane hold by the P1 item row `past`: only its own rides (sd:13585)
            joined = [row for row in code if row["id"] in taken]
            rides = {row["item"] for row in fresh if row["item"] in rides
                     and takes_ride(connection, past, joined, row)}
        return [row for row in fresh if row["id"] in taken or row["item"] in rides], plan
    return sorted((row for row in rows if group in (row["id"], row["parent"])),
                  key=lambda row: row["id"] != group), []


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


def _refuse(connection, row, reason: str) -> None:
    """End one queued build `blocked` with why the claim did not take it; its item stays as it is. A row no longer
    queued, such as one this claim refused already, writes no second note (pack sd:9862)."""
    reason += "; not built"
    if connection.execute("UPDATE build SET status = 'blocked', ended = ?, result = ? "
                          "WHERE id = ? AND status = 'queued'", (clock(), reason, row["id"])).rowcount:
        add_note(connection, row["item"], "comment", f"Build {row['id']} blocked: {reason}")


#: The result `_refuse` writes on a build the hub blocked on another host's quiet dispatcher.
_BEAT_RESULT = "%'s lane runs on %, and %"
#: An item's newest build that stands (a newer one that ended before it ran owns nothing, as `_current` reads:
#: review round 5 of sd:9775), blocked with `_BEAT_RESULT`, no other build owning the item; binds SCOPE,
#: _BEAT_RESULT.
_BEAT_BLOCKED = (f"build.scope = ? AND build.status = 'blocked' AND build.result LIKE ? "
                 f"AND NOT EXISTS (SELECT 1 FROM build newer WHERE newer.item = build.item "
                 f"AND newer.scope = build.scope AND newer.id > build.id "
                 f"AND NOT (newer.status IN {AGAIN} AND newer.run_count = 0)) "
                 f"AND NOT EXISTS (SELECT 1 FROM build other WHERE other.item = build.item "
                 f"AND other.status IN {OWNING})")


def _ran_on(connection, lead: int) -> str | None:
    """`lane_of` the host whose dispatcher ran the run that holds build `lead`'s work and worktree (`_holder`);
    None for the hub's, or when it never ran."""
    ran = _holder(connection, lead)
    return lane_of(connection, run_host(ran["owner"])) if ran else None


def _stranded(connection, row) -> bool:
    """Whether the blocked build `row` keeps a worktree on a host other than the one its lane routes to now: its
    lead's last run's, or a bundle drop's kept lead's ended run's (`_kept_host`), whatever host the block names, so
    no host requeues it (review round 3 of sd:9775), and pickup builds its item fresh rather than wait on it
    (round 4 of sd:9774). A lane moved to the hub counts too: the hub holds no satellite's worktree (pack sd:9964).
    A fresh row, or a lead with no run row and no kept work, ran nowhere: not stranded."""
    lead = _lead(row)
    if lead is None:
        return False
    if connection.execute("SELECT 1 FROM runner_run WHERE build = ?", (lead,)).fetchone() is not None:
        held = _ran_on(connection, lead)
    else:
        lead_row = connection.execute("SELECT id, item, parent FROM build WHERE id = ?", (lead,)).fetchone()
        kept = _kept_host(connection, lead_row) if lead_row is not None else None
        if kept is None:
            return False
        held = lane_of(connection, kept[1])
    return (held != _route(connection, row["lane_host"], lead)
            and not _home(connection, lane_of(connection, row["lane_host"]), lead))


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


def _recoverable(connection) -> list:
    """The builds blocked on a quiet beat that recovery may queue again once a beat is back, a build that ran first:
    the one reader recovery and pickup's wait share, so pickup never waits on a row recovery leaves (class pass,
    review round 7). Its item `ready` and not parked: a park is the operator's pause, as a cancel of a newer press
    leaves it; not `_stranded`. A member of a bundle that ran only with its lead: alone, the claim would make it a
    lead on a new branch."""
    rows = connection.execute(
        f"SELECT build.id, build.item, build.parent, build.run_count, build.result, "
        f"repo.lane_host FROM build "
        f"JOIN item ON item.id = build.item LEFT JOIN repo ON repo.path = item.repo "
        f"WHERE {_BEAT_BLOCKED} AND item.status = 'ready' "
        f"ORDER BY build.run_count > 0 DESC, build.id DESC", (SCOPE, _BEAT_RESULT)).fetchall()
    # No row here is an item marked design since: the edit refuses one while its build is blocked on a beat
    # (`workflow._work_kind`), so no filter drops a bundle out of recovery and pickup's wait (round 3, build/sd-2922).
    rows = [row for row in rows if not _stranded(connection, row)
            and ((lead := _lead(row)) is None or _in_work_repo(connection, lead, "blocked"))]
    # A bundle that ran queues again whole or not at all: each blocked member the claim takes with its lead, its
    # lead first. A member left out by any filter above (parked, its item owned by another build, not ready) keeps
    # its commits on the lead's branch, so the claim would refuse the lead and replace the beat result, and no
    # later tick could recover it (class pass, review round 23). A member whose item is done leaves, as in `retry`.
    # A member that left after the block (cancelled when its item went to planning) is a stray the claim refuses
    # the lead for, as it reads `_strays` (pack sd:9865).
    ids = {row["id"] for row in rows}
    leads: set[int] = {lead for row in rows if (lead := _lead(row)) is not None}
    whole = {lead for lead in leads
             if lead in ids and all(member["id"] in ids for member in _members(connection, lead, "blocked")
                                    if not _done(reads.items_by_ids(connection, [member["item"]]), member["item"]))
             and ((home := _work_repo(connection, {"id": lead, "parent": None})) is None
                  or not _strays(connection, lead, home, ("blocked",)))}
    return [row for row in rows if (lead := _lead(row)) is None or lead in whole]


def _requeue_beat_blocked(connection, hosts: Collection[str | None]) -> None:
    """Put back to queued each build the hub's claim blocked on another host's quiet dispatcher, once that host's
    beat is fresh and not stuck again (pack sd:8745): a slow-DB stretch blocked them for good before.

    Only the item's newest build, its item still `ready`, no other build
    owning it, and its lane (`_route`) on the host holding its worktree, or
    any host for one that never ran (`_stranded`, pack sd:9964): an item moved on, or a build
    requeued by hand since, stays as it is. A satellite takes its own on its
    first tick back, before its pickup reads, so a hub outage that left its
    beat stale requeues its bundles as they were (sd:9775).
    """
    for row in _recoverable(connection):
        away = _route(connection, row["lane_host"], _lead(row))
        # Not stranded, a retry's lane is on the host it ran on, which holds its worktree: that host owns the block
        # whatever host it names, as one blocked while its lane was away (review round 5 of sd:9775).
        names = away is not None and (_lead(row) is not None
                                      or row["result"].startswith(f"item {row['item']}'s lane runs on {away}, "))
        # This host ticks, so its beat is back: a satellite takes the rows its own quiet beat blocked (sd:9775), not
        # one another satellite ran, whose worktree is there (review of sd:9775); a lane moved to this host takes
        # one that never ran, with no worktree to keep (review round 2).
        if away in hosts and (names or None in hosts or _lead(row) is None):
            why = f"the {HEARTBEAT}@{away} beat is fresh" if names else "its lane runs on this host now"
        elif (away is None or None not in hosts or not names
              or dispatcher_gone(connection, away) or dispatcher_stuck(connection, away)):
            continue
        else:
            why = f"the {HEARTBEAT}@{away} beat is fresh"
        # The rows were read before any write: two blocked builds of one item that never ran both pass the read,
        # so the write itself queues one per item, a build that ran first (review round 6 of sd:9775).
        if connection.execute(f"UPDATE build SET status = 'queued', ended = NULL, result = NULL "
                              f"WHERE id = ? AND status = 'blocked' AND NOT EXISTS (SELECT 1 FROM build other "
                              f"WHERE other.item = ? AND other.status IN {OWNING})",
                              (row["id"], row["item"])).rowcount:
            add_note(connection, row["item"], "comment", f"Build {row['id']} queued again: {why}")


def _refused_repo(connection, row) -> bool:
    """End a queued build whose repository turned ineligible after the press (`_repo_refusal`); True if it did."""
    refused = _repo_refusal(connection.execute(_REPO, (row["item"],)).fetchone(), connection)
    if refused:
        _refuse(connection, row, f"{refused} after the press")
    return refused is not None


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
    run's wait and the `ASKED` block read: a resolved one waits on no one."""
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


def enqueuing(connection, ident: str) -> bool:
    """The `enqueuing` step: one compare-and-set from `reviewing`, or from `enqueuing` on a resumed run, that a
    requested cancel fails. With the cancel's own step check it makes one winner: cancel or enqueue, never both."""
    with transaction(connection):
        return connection.execute(
            "UPDATE runner_run SET step = 'enqueuing', heartbeat_at = ?, updated_at = ? WHERE id = ? "
            "AND step IN ('reviewing', 'enqueuing') AND outcome IS NULL AND released_at IS NULL "
            "AND cancel_requested IS NULL", (clock(), clock(), ident)).rowcount == 1


def enqueued(connection, ident: str, delivered: Collection[int] | None = None, *, held_by: str = "the lane",
             uncited: bool = False) -> bool:
    """The `enqueued` step: the lease released and the members `done`, the items left `in_progress` for the lane.

    `delivered` is the items the lane entry delivers; the merge leaves a
    member outside it open, and the run holds it no longer (`_holding`).
    One the builder skipped with an open question ends `blocked` with its
    item. Any other ends `cancelled`, and its item returns to `ready`,
    unparked, with the note `skip_note` writes and no followup (sd:11248,
    the operator's ruling over sd:8960's `planning`). Not `done`: each
    reader of a lane-step run's `done` members takes them as delivered.
    None delivers every member. The run stays open,
    `released_at` and `outcome` null, until step 7 ends it; `reap` skips it
    meanwhile. One compare-and-set on the run, open and not yet at a lane
    step; False, with no row changed, for a late supervisor whose run was
    reaped or retried, or one already enqueued. `held_by` names what holds
    the branch now: the lane, or an unmanaged repository's draft pull request.
    `uncited`: a branch commit cites no member, so it may hold a skipped
    member's unfinished work, which waits where `held_by` names; each
    skipped member then ends `blocked`, not back at `ready` for a pickup
    to rebuild beside it (review of sd:11248).
    """
    marks = ", ".join("?" for _ in LANE_STEPS)
    with transaction(connection):
        stamp = clock()
        # A cancel asked first wins: the run never reaches `enqueued`, which
        # the reap skips, and the reap ends it cancelled.
        if connection.execute(
                f"UPDATE runner_run SET step = 'enqueued', updated_at = ? WHERE id = ? AND released_at IS NULL "
                f"AND outcome IS NULL AND cancel_requested IS NULL AND (step IS NULL OR step NOT IN ({marks}))",
                (stamp, ident, *LANE_STEPS)).rowcount != 1:
            return False
        run = connection.execute("SELECT build, run, final FROM runner_run WHERE id = ?", (ident,)).fetchone()
        lead = run["build"]
        since = asked_since(connection, lead, run["run"])
        connection.execute("UPDATE runner_lease SET released_at = ? WHERE run = ? AND released_at IS NULL", (stamp, ident))
        members = _members(connection, lead)
        skipped = [member for member in members if delivered is not None and member["item"] not in delivered]
        for member in members:
            if member not in skipped:
                connection.execute("UPDATE build SET status = 'done', ended = ?, result = ? WHERE id = ?",
                                   (stamp, f"build run {ident} enqueued in {held_by}", member["id"]))
        for member in skipped:
            missing = f"build run {ident} enqueued no commit with a `Closes: sd:{member['item']}` trailer"
            if waits_on_operator(connection, member["item"], since):
                _block(connection, [member], f"{missing}, so the merge leaves this item open", stamp)
            elif uncited:
                _block(connection, [member], f"{missing}, and a commit that cites no item may hold its work, "
                                             f"which waits in {held_by}; rule on it once that lands", stamp)
            else:
                _skip(connection, member, ident, run["final"], stamp)
        return True


#: How the result of a member its run skipped starts (`_skip`): Retry reads it as gone from the bundle (sd:11248).


def skip_note(ident: str, final: str | None, item: int) -> str:
    """Why run `ident` skipped `item` (sd:11248): no commit cites it, and the builder's own reason, the last line
    of its report (`runner_run.final`) that names `sd:<item>` exactly, when one does."""
    try:
        report = json.loads(final or "null")
    except ValueError:
        report = None
    text = report.get("result") if isinstance(report, dict) else None
    named = re.compile(rf"(?<![\w:])sd:{item}(?!\d)")
    lines = [" ".join(line.split()) for line in text.splitlines() if named.search(line)] if isinstance(text, str) else []
    said = f"; the builder: {lines[-1][:300]}" if lines else "; the builder's report names no reason"
    return f"{SKIPPED}{ident}: no commit carries its `Closes: sd:{item}` trailer{said}"


def _skip(connection, member: dict, ident: str, final: str | None, stamp: str) -> None:
    """End a member run `ident` skipped (sd:11248): its build `cancelled`, its item back at `ready`, unparked,
    the reason in the move's note; no block and no followup, so it shares none of the run's blockers. `_move`, as
    `_block` moves: an item the operator closed meanwhile stays closed (lead review)."""
    note = skip_note(ident, final, member["item"])
    connection.execute("UPDATE build SET status = 'cancelled', ended = ?, result = ? WHERE id = ?",
                       (stamp, f"{ALONE}build: {note}", member["id"]))
    _move(connection, member["item"], "ready", note)


def register(connection, ident: str, *, pid: int, pgid: int, start: str | None) -> bool:
    """A supervisor takes its run: one compare-and-set on an open run no supervisor holds; False for a second one."""
    with transaction(connection):
        return connection.execute(
            "UPDATE runner_run SET supervisor_pid = ?, supervisor_pgid = ?, supervisor_start = ?, heartbeat_at = ?, "
            "updated_at = ? WHERE id = ? AND supervisor_pid IS NULL AND released_at IS NULL AND outcome IS NULL",
            (pid, pgid, start, clock(), clock(), ident)).rowcount == 1


def end(connection, ident: str, outcome: str, detail: str, *, question: str | None = None,
        skipped: Collection[int] = ()) -> dict | None:
    """The supervisor ends its own run, its groups confirmed gone; `_settle`'s answer, or None once the run moved.

    One compare-and-set from an open outcome, then `_settle` in the same
    transaction: `cancelled` ends the bundle and moves its items to ready, parked,
    a `LOSSES` outcome retries once at the `RESUME` step, `blocked` blocks
    the bundle with `detail` (held until a reap reads the supervisor gone),
    `RATE_LIMITED` queues it again and holds its host, and `done` releases
    it. `question` adds a question note on each item. `skipped` names
    the members no commit cites while another's does: a block leaves them
    out (`_settle`, sd:11248).
    """
    if outcome not in ("cancelled", "blocked", "done", RATE_LIMITED, *LOSSES):
        raise BuildRefused(f"no supervisor outcome {outcome!r}")
    with transaction(connection):
        if connection.execute("UPDATE runner_run SET outcome = ?, detail = ?, updated_at = ? WHERE id = ? "
                              "AND outcome IS NULL AND released_at IS NULL",
                              (outcome, detail, clock(), ident)).rowcount != 1:
            return None
        row = dict(connection.execute("SELECT * FROM runner_run WHERE id = ?", (ident,)).fetchone())
        if question:
            for member in _members(connection, row["build"], "done" if row["step"] in LANE_STEPS else "running"):
                add_note(connection, member["item"], "question", question)
        if outcome == "done":
            stamp = clock()
            connection.execute("UPDATE runner_run SET released_at = ?, updated_at = ? WHERE id = ?",
                               (stamp, stamp, ident))
            connection.execute("UPDATE runner_lease SET released_at = ? WHERE run = ? AND released_at IS NULL",
                               (stamp, ident))
            _cancel_unwanted(connection, row["build"], ident, stamp)
            return {"run": ident, "outcome": "done", "retry": None, "blocked": None}
        return _settle(connection, row, block=detail if outcome == "blocked" else None, skipped=skipped)


def merged(connection, read: dict) -> bool:
    """The tick moves an `enqueued` run whose lane entry merged to `cleaning`, or to `checking` when auto-pickup
    queued it (`picked`) on the hub's lane, with a fresh beat and no supervisor. `checking` runs the hub's
    refresh and dashboard health; a satellite's run cleans, as a failed check there would turn auto-pickup off
    for every host (review of sd:8393).

    The compare-and-set matches the row read, at `enqueued` and open; the
    process columns of the supervisor that enqueued it are cleared, so the
    tick spawns a fresh one and the reap judges it as any step.
    """
    with transaction(connection):
        check = run_host(read["owner"]) is None and picked(connection, read["build"])
        return _after_merge(connection, read, "checking" if check else "cleaning")


def _after_merge(connection, read: dict, step: str) -> bool:
    stamp = clock()
    return connection.execute(
        f"UPDATE runner_run SET step = ?, heartbeat_at = ?, supervisor_pid = NULL, "
        f"supervisor_pgid = NULL, supervisor_start = NULL, builder_pgid = NULL, builder_start = NULL, "
        f"updated_at = ? WHERE id = ? AND step = 'enqueued' AND {_SAME}",
        (step, stamp, stamp, read["id"], *(read[name] for name in REAP_READS))).rowcount == 1


def draft_pull(read: dict) -> str | None:
    """The draft pull request an open `enqueued` run of an unmanaged repository waits on, or None (lane runs)."""
    detail = read.get("detail") or ""
    if read.get("step") != "enqueued" or read.get("outcome") is not None or not detail.startswith(DRAFT_PULL):
        return None
    return detail[len(DRAFT_PULL):].strip() or None


def pull_merged(connection, read: dict, url: str) -> bool:
    """The owners merged an unmanaged repository's draft pull request: the run goes to `cleaning`, never `checking`
    (nothing of ours deploys), and each delivered task still `in_progress` moves to `done`, in one transaction.

    The same compare-and-set as `merged`; False, with nothing written, when the run moved. A member the operator
    moved on stays as it is, and one that is no task gets a note: only a task closes by status.
    """
    with transaction(connection):
        if not _after_merge(connection, read, "cleaning"):
            return False
        for member in _members(connection, read["build"], "done"):
            row = connection.execute("SELECT kind, status, fields FROM item WHERE id = ?",
                                     (member["item"],)).fetchone()
            # One parked by hand while it ran is still in_progress under its park; done ends the park (sd:11275).
            if row is None or writes.status_under_park(row) != "in_progress":
                continue
            if row["kind"] != "task":
                add_note(connection, member["item"], "action",
                         f"Build run {read['id']}: {url} merged; close this {row['kind']} item by hand")
                continue
            transition(connection, member["item"], "done", who="build",
                       reason=f"build run {read['id']}: its draft pull request {url} merged")
        return True


def lane_failed(connection, read: dict, reason: str, *, entry: str | None = None) -> bool:
    """The tick ends an `enqueued` run whose lane entry failed or was skipped: `lane_failed`, released, in one write.

    The worktree stays for Retry; the lane's own note names the step.
    A failure that is only prepare's merge of origin/main conflicting queues the bundle again (`_rebuild`), and hands
    the lane entry the watch read, `entry` by id, back to the builder (pack sd:8601).
    """
    with transaction(connection):
        stamp = clock()
        if connection.execute(
                f"UPDATE runner_run SET outcome = 'lane_failed', detail = ?, released_at = ?, updated_at = ? "
                f"WHERE id = ? AND step = 'enqueued' AND {_SAME}",
                (reason, stamp, stamp, read["id"], *(read[name] for name in REAP_READS))).rowcount != 1:
            return False
        connection.execute("UPDATE runner_lease SET released_at = ? WHERE run = ? AND released_at IS NULL",
                           (stamp, read["id"]))
        _cancel_unwanted(connection, read["build"], read["id"], stamp)
        if conflict := CONFLICT.search(reason):
            _rebuild(connection, read, reason, stamp, conflict.group(1), entry)
        return True


def _rebuild(connection, read: dict, reason: str, stamp: str, base: str, entry: str | None = None) -> None:
    """Queue a bundle whose lane entry conflicted with main again under its lead, as Send to builder does, so the
    next builder merges main into the same branch (pack sd:6940). Each member still `in_progress` goes back to
    `ready`; one the operator moved stays out. A lead moved or left out of delivery, or past `CONFLICT_REBUILDS`
    on the lead's item, queues nothing: the run stays `lane_failed` for the operator.

    The branch's newest lane entry, the one the watch read (`entry`), is handed back to the builder as Fix hands
    it, so `lane retry` refuses it while the builder holds the worktree (pack sd:8601). One not read, another
    entry since, or none: no rebuild, and a note on the lead's item says why."""
    members, behind = _sendable(connection, read)
    if not members:
        return
    if away := _split_away(connection, read):
        add_note(connection, members[0]["item"], "comment",
                 f"Build run {read['id']}: no rebuild after the lane's merge of {base} conflicted, since "
                 + left_with_commits([member["item"] for member in away], read["branch"]))
        return
    done = connection.execute("SELECT COUNT(*) FROM note WHERE item = ? AND body LIKE ?",
                              (members[0]["item"], REBUILD + "%")).fetchone()[0]
    if done >= CONFLICT_REBUILDS:
        return
    if waiting := _waiting(connection, members, behind):
        add_note(connection, members[0]["item"], "comment",
                 f"Build run {read['id']}: no rebuild after the lane's merge of {base} conflicted, since {waiting}. "
                 "Fix it on Queue once that is done.")
        return
    finding = (f"{REBUILD}{base} conflicted. Merge {base} into {read['branch']}, resolve each conflict, run the tests the "
               f"conflict touched, and commit the merge; the lane said: {reason}"[:2000])
    try:
        key, found = _lane_entry(connection, read["branch"], entry, actor="the rebuild")
        if entry is not None and found.get("id") != entry:
            raise BuildRefused(f"branch {read['branch']}'s newest lane entry is {found.get('id')}, not {entry}")
    except BuildRefused as refusal:
        add_note(connection, members[0]["item"], "comment",
                 f"Build run {read['id']}: no rebuild after the lane's merge of {base} conflicted, since the lane "
                 f"entry was not handed back: {refusal}. Retry or Fix it on Queue.")
        return
    _hand_back(connection, key, found, read["id"], who="build", by="a conflict rebuild", stamp=stamp)
    _leave(connection, behind, who="build", run=read["id"], parked=True,
           note=f"left the rebuild of build run {read['id']}: it waits on an item of its bundle")
    _send_back(connection, members, finding, stamp, who="build",
               why=f"build run {read['id']}: the lane's merge of {base} conflicted", result=reason,
               said=f"rebuild {done + 1} of {CONFLICT_REBUILDS} after the lane's merge of {base} conflicted")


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
            if entry.get("status") in reads.LANE_LIVE and ran is not None and ran["build"] == lead:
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


def _free(connection, ahead: list[dict], *, who: str, run: str, lead: int) -> list[int]:
    """`ahead` leaves its bundle unparked (`_leave`); the items of it free to build now, each that waits on nothing.
    One that waits stays ready, so auto-pickup or a Build takes it once its own dependency is done.

    Refused, before any write, while a pause holds one of them (`held`: a park by hand, an opening day): it would
    leave cancelled and queue nothing, and Unpark brings no member back, so a design parked after its bundle ran
    was dropped from it for good (sd:11402). Refused, it stays in the bundle; Unpark, then Retry builds it.
    A run's park is lifted first, as `_leave` lifts it, so only a pause it does not lift refuses (sd:11275); a
    refusal rolls the lift back with the caller's transaction."""
    for member in ahead:
        unpark(connection, member["item"])
    holding = "; ".join(f"sd:{member['item']} ({why})" for member in ahead if (why := held(
        connection, connection.execute("SELECT * FROM item WHERE id = ?", (member["item"],)).fetchone())))
    if holding:
        # A park's reason names Unpark; a date holds until it opens, which Unpark does not clear (sd:11910).
        raise BuildRefused(f"its lead sd:{lead} waits on {holding}; Retry once that ends")
    _leave(connection, ahead, who=who, run=run, parked=False,
           note=f"left its bundle: its lead sd:{lead} waits on it; it builds on its own")
    return [member["item"] for member in ahead if not paused(connection, member["item"])]


def _sendable(connection, read: dict) -> tuple[list[dict], list[dict]]:
    """The members a send-back of `read`'s bundle queues again (`_sent_back`), less `behind` (`_inside`), and
    `behind`: Fix, its check and a conflict rebuild read the same split."""
    members = _sent_back(connection, read)
    behind = _inside(connection, members[0]["item"], members)[1] if members else []
    return [member for member in members if member not in behind], behind


def _waiting(connection, members: list[dict], behind: Collection[dict] = ()) -> str:
    """What a send-back's members wait on, as Retry's `_item` reads it, or "": dispatch would block and park a
    bundle sent back while a dependency is open (review of pack sd:9570). `behind`, the members the send-back
    leaves out (`_sendable`): a pause it cannot lift on one of them (`held`: a park by hand, an opening day)
    holds the send-back too, as `_free` refuses one, since it would leave cancelled under that pause and Unpark
    brings no member back (sd:11402, sd:11275)."""
    riding = riders(connection, [member["item"] for member in members])
    return "; ".join([
        *(f"item {member['item']} {why}" for member in members
          if (why := paused(connection, member["item"], riding=riding))),
        *(f"item {member['item']} {why}" for member in behind if (why := held(
            connection, connection.execute("SELECT * FROM item WHERE id = ?", (member["item"],)).fetchone())))])


def _sent_back(connection, read: dict) -> list[dict]:
    """The members of `read`'s bundle a send-back queues again: each `done` one whose item is still `in_progress`,
    the lead first; none without the lead, since the claim would then pick a child's branch and worktree.
    A member whose item a newer build owns (`_current`) is that build's: its `in_progress` is not this bundle's,
    so Fix, a conflict rebuild and the Build path's split never move or park it (review of build/sd-1306)."""
    lead = read["build"]
    lane = reads.lane_entries_by_item(connection)
    members = [member for member in _send_back_candidates(connection, read)
               if not held_elsewhere(connection, member["item"], read["branch"], lane)]
    return members if members and members[0]["id"] == lead else []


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


def _split_away(connection, read: dict) -> list[dict]:
    """The members of `read`'s bundle a hand split moved to a lane entry of their own (`left_bundle`): their
    commits stay on the bundle's branch, so Fix and a conflict rebuild refuse the bundle (lead review round 3 of
    sd:12374). One whose own entry merged counts, its item done or not, as `split_left` counts it: else Fix
    resent the lead on the branch that still holds its commits (lane review at d19efe89)."""
    lane = reads.lane_entries_by_item(connection)
    return [member for member in _members(connection, read["build"], "done")
            if _current(connection, member) and left_bundle(connection, member["item"], read["branch"], lane)]


def left_with_commits(items: list[int], at: str) -> str:
    """Why a bundle cannot go on on branch `at`: `items` left it, and the branch holds their commits, so a run there
    would ship them again. The claim's guard (`_strays`) and a send-back of a hand-split bundle say it alike."""
    names = ", ".join(f"sd:{item}" for item in items)
    return (f"{names} left the bundle after it queued, and branch {at} holds its commits; Build the other items "
            "again to build them fresh on a new branch")


def rides_elsewhere(connection, item: int, branch: str | None, lane: dict | None = None) -> bool:
    """Whether a live lane entry on a branch other than `branch` delivers `item`: a hand split moved it to that
    entry, so a send-back of `branch`'s bundle would build it twice (sd:12374). `branch` None: any live entry."""
    entries = reads.item_lane_entries(connection, item) if lane is None else lane.get(item, [])
    return any(entry.get("status") in reads.LANE_LIVE and isinstance(entry.get("branch"), str)
               and entry["branch"] != branch for _key, _first, entry in entries)


def held_elsewhere(connection, item: int, branch: str, lane: dict | None = None) -> bool:
    """Whether a lane entry on a branch other than `branch` holds `item`'s work (lead review of sd:12374): only the
    item's newest uncancelled entry decides, in the lane's own order (`reads.item_lane_entries`, oldest first by the
    hub's first row). On `branch` itself it is the bundle's, and nothing elsewhere holds: an older entry on another
    branch ended before it. Elsewhere it holds while live, failed or skipped, waiting on its Retry or Fix. An
    entry whose branch does not read counts as elsewhere (fails closed)."""
    return _newest_elsewhere(connection, item, branch, lane).get("status") in LANE_HOLDS


def left_bundle(connection, item: int, branch: str, lane: dict | None = None) -> bool:
    """Whether `item` left the bundle on `branch` for a lane entry of its own: one that holds its work
    (`held_elsewhere`), or one that merged it (lead review round 4 of sd:12374)."""
    return _newest_elsewhere(connection, item, branch, lane).get("status") in (*LANE_HOLDS, "merged")


def split_left(connection, item: int, selected: Collection[int] = (), lane: dict | None = None) -> str | None:
    """The branch of `item`'s lane-failed bundle when another member left it for a lane entry of its own
    (`left_bundle`) and `item` rides no live entry elsewhere, else None. Fix refuses that bundle
    (`left_with_commits`), and every Build takes `item` fresh on a new branch (`queue_again`, `_item`, the Tasks
    row): the one rule, so the step Fix names is the one each Build takes (lead review round 5 of sd:12374).
    `lane`, `reads.lane_entries_by_item` read once by the caller; None reads it here, once for every member."""
    row = _retry_row(connection, item, selected)
    if row is None or _alone(connection, row["id"]):  # a lead a drop parked too (sd:13170)
        return None
    lead = row["parent"] or row["id"]
    run = queue_state(connection, lead)["run"] or {}
    if run.get("outcome") != "lane_failed" or not isinstance(run.get("branch"), str):
        return None
    lane = reads.lane_entries_by_item(connection) if lane is None else lane
    if rides_elsewhere(connection, item, run["branch"], lane):
        return None
    left = any(left_bundle(connection, member["item"], run["branch"], lane)
               for member in _members(connection, lead, "done") if member["item"] != item)
    return run["branch"] if left else None


def _split_holds(connection, item: int, branch: str, lane: dict | None = None) -> bool:
    """Whether a split-left item's own work is held, so no Build takes it fresh: its open pull request, a live lane
    entry on any branch, the old bundle's included (a lane Retry), or its own entry elsewhere that failed and waits
    on Retry or Fix. The old bundle's failed entry is the split's and holds nothing (lead review of sd:12374).
    `lane`, `reads.lane_entries_by_item` read once by the caller, or None to read it here."""
    lane = reads.lane_entries_by_item(connection) if lane is None else lane
    return bool(rides_elsewhere(connection, item, None, lane) or held_elsewhere(connection, item, branch, lane)
                or _pull_waits(connection, item))


def _newest_elsewhere(connection, item: int, branch: str, lane: dict | None = None) -> dict:
    """`item`'s newest uncancelled lane entry when that entry is on a branch other than `branch`, else {}.
    `lane`, `reads.lane_entries_by_item` read once by the caller; None reads this item's entries."""
    entries = reads.item_lane_entries(connection, item) if lane is None else lane.get(item, [])
    standing = [entry for _key, _first, entry in entries if entry.get("status") != "cancelled"]
    if not standing or standing[-1].get("branch") == branch:
        return {}
    return standing[-1]


def _send_back(connection, members: list[dict], finding: str, stamp: str, *, who: str, why: str, result: str,
               said: str) -> None:
    """Each member's item to `ready` with `finding` as its note, and its build queued again, as Send to builder
    does: the next builder resumes the same branch and worktree, and its brief quotes the finding (pack sd:6020).
    A machine park, such as retention's, lifts first, so the status the dispatcher reads is ready; a park by hand
    never reaches here, since `_waiting` refuses it (lead review round 4 of build/sd-3003)."""
    for member in members:
        unpark(connection, member["item"])
        transition(connection, member["item"], "ready", who=who, reason=why)
        add_note(connection, member["item"], "comment", finding)
        connection.execute("UPDATE build SET status = 'queued', queued_at = ?, started = NULL, ended = NULL, "
                           "result = ? WHERE id = ?", (stamp, f"requeued by {who}: {result}"[:600], member["id"]))
        add_note(connection, member["item"], "comment", f"Build {member['id']} queued again by {who}: {said}",
                 harness_session=sessions.harness())


def branch_run(connection, branch: str) -> dict | None:
    """The newest build run on `branch`, or None: the run that enqueued a lane entry on it (pack sd:8584)."""
    found = connection.execute(
        "SELECT runner_run.* FROM runner_run JOIN build ON build.id = runner_run.build "
        "WHERE runner_run.branch = ? AND build.scope = ? ORDER BY runner_run.created_at DESC, runner_run.run DESC "
        "LIMIT 1", (branch, SCOPE)).fetchone()
    return dict(found) if found else None


def _last_builds(connection, ids: Collection[int], items: Collection[int]) -> dict[int, dict]:
    """Each of `items`' newest build run outside the builds `ids`, by the bundle it rode in, keyed by item: an
    build that never ran (a press cancelled before its claim) hides no earlier build (lane review of
    build/sd-1808), nor does a run that ended before its builder ran (`step` still `claimed` or `worktree`): it
    built nothing, so the earlier run holds the item's newest work (lane review at 992ef580). A run from before
    `step` was kept (NULL) counts as built."""
    marks = ", ".join("?" for _ in ids)
    found = {item: connection.execute(
        f"SELECT runner_run.id, runner_run.outcome FROM runner_run JOIN build ON {rides()} "
        f"WHERE build.item = ? AND build.scope = ? AND build.id NOT IN ({marks}) "
        f"AND COALESCE(runner_run.step, '') NOT IN ('claimed', 'worktree') "
        f"ORDER BY runner_run.created_at DESC, runner_run.run DESC, runner_run.build DESC LIMIT 1",
        (item, SCOPE, *ids)).fetchone() for item in items}
    return {item: dict(row) for item, row in found.items() if row}


def lane_failed_start(connection, lead: int) -> dict | None:
    """Where a new bundle under build `lead` starts when its items were last built in a bundle whose lane entry
    failed: that run's `branch` and its `detail` (sd:10379). An item
    moved back to ready and built again is a fresh Build with a new branch, which from origin/main dropped the
    failed bundle's commits. None, so main, unless exactly one lane-failed run that some item last rode in had
    every item it built in this bundle: its commits cite them, and a missing one would not deliver. An item never
    built, or last built elsewhere, rides along: it cites nothing on that branch (lane review of build/sd-1808).
    That run must be the last build of each item it built, too: an item built again since has newer work on
    another branch, and the failed branch holds only its older commits (lane review at 992ef580)."""
    # A member cancelled out of this bundle (`ALONE`) is not selected: it neither builds nor delivers here.
    bundle = connection.execute(f"SELECT id, item FROM build WHERE (id = ? OR parent = ?) AND scope = ? "
                                f"AND {_in_group()}", (lead, lead, SCOPE)).fetchall()
    ids, items = {row["id"] for row in bundle}, {row["item"] for row in bundle}
    last = _last_builds(connection, ids, items)
    runs = {row["id"] for row in last.values() if row["outcome"] == "lane_failed"}
    whole = [failed for failed in (run(connection, ident) for ident in sorted(runs))
             if all(member["item"] in items and last.get(member["item"], {}).get("id") == failed["id"]
                    for member in failed["members"])]
    if len(whole) != 1:
        return None
    failed = whole[0]
    return {"run": failed["id"], "branch": failed["branch"], "detail": failed["detail"] or "", "items": items}


def outside_rebuild(connection, lead: int, cited: Collection[int]) -> list[int]:
    """Of `cited`, the items outside the bundle under `lead` when it builds again an item whose last bundle failed
    in the lane; [] for any other bundle. Its branch may start at that bundle's head (`lane_failed_start`) and so
    hold its trailers, and the lane's merge closes every open item one cites. Read from history alone, each row of
    the bundle counted, so a member that leaves mid-run turns no check off (class pass of build/sd-1808)."""
    bundle = connection.execute("SELECT id, item FROM build WHERE (id = ? OR parent = ?) AND scope = ?",
                                (lead, lead, SCOPE)).fetchall()
    ids, items = [row["id"] for row in bundle], {row["item"] for row in bundle}
    if any(last["outcome"] == "lane_failed" for last in _last_builds(connection, ids, items).values()):
        return sorted(set(cited) - items)
    return []


def delivery_hold(connection, build: int, members: list[int], cited: Collection[int],
                  asked_since: str) -> tuple[list[int], list[int], list[int], str | None]:
    """How a build's delivery reads when it is queued: (`delivered`, `asked`, `outside`, why it may not ship or
    None). The one rule the supervisor's enqueue (`Supervisor.enqueuing`) and `sd-ship lane enqueue --build`
    (sd:11280) ask, read from the branch's citations alone: a `Refs:` line keeps an item open, but the tree still
    carries what its commits wrote, so no body line hides a design from these checks (lead review of sd:11280).

    `delivered`: each member a trailer cites (`cited`) but one with a question since the run started, or a design
    whose ruling was taken back (`asked`, `waits_on_operator`); `outside`: each cited item outside a rebuilt
    bundle (`outside_rebuild`). A delivery holds when every cited member was asked, when a delivered member
    waits on a design it leaves out (`design_left`), when an asked design rides the branch with its design.md
    written under the old ruling, or when it delivers only design (class pass of sd:10096)."""
    delivered = [item for item in members if item in cited]
    asked = [item for item in delivered if waits_on_operator(connection, item, asked_since)]
    delivered = [item for item in delivered if item not in asked]
    if not delivered and asked:
        return delivered, asked, [], (f"every cited item has an open question since the run started: "
                                      f"{', '.join(f'sd:{item}' for item in asked)}")
    left = design_left(connection, delivered, members)
    if left:
        return delivered, asked, [], f"{left}; rule on the design or commit its design.md"
    stale = sorted(aboard(connection, asked))
    if stale:
        return delivered, asked, [], (f"design {', '.join(f'sd:{item}' for item in stale)} waits on the operator "
                                      f"again, and the branch holds its design.md written under the old ruling; "
                                      f"rule on it")
    if delivered and aboard(connection, delivered) == set(delivered):
        return delivered, asked, [], (f"the branch delivers only design "
                                      f"{', '.join(f'sd:{item}' for item in delivered)}, and a design ships with "
                                      f"code; settle what held the code items")
    return delivered, asked, outside_rebuild(connection, build, cited), None


def lane_fix_check(connection, run: str) -> tuple[list[dict], str, dict]:
    """Whether Fix on a failed lane entry (pack sd:8584) takes build run `run`: its bundle's members to send back, and
    the lane entry's key and body to hand back. Fix's state on the page and its press both read this one check.

    Only one state passes: `run` is its lead's latest run, released, ended `lane_failed`; the lead build is
    `done`; a member is still `in_progress`; and the branch's newest lane entry failed (`_lane_entry`). Every other
    state is `BuildRefused` with its reason, so a blocked or cancelled rebuild is never a plain Send to builder."""
    read = connection.execute("SELECT * FROM runner_run WHERE id = ?", (run,)).fetchone()
    if read is None:
        raise BuildRefused(f"no build run {run}")
    latest = connection.execute("SELECT id FROM runner_run WHERE build = ? ORDER BY run DESC LIMIT 1",
                                (read["build"],)).fetchone()
    status = connection.execute("SELECT status FROM build WHERE id = ?", (read["build"],)).fetchone()
    if latest["id"] != run:
        raise BuildRefused(f"build run {latest['id']} is newer than {run}")
    if read["released_at"] is None:
        raise BuildRefused(f"build run {run} still holds its lease")
    if read["outcome"] != "lane_failed":
        raise BuildRefused(f"build run {run} ended {read['outcome'] or 'nothing yet'}, not lane_failed; Fix sends "
                           "back only a bundle whose lane entry failed")
    if status is None or status[0] != "done":
        raise BuildRefused(f"the bundle is {status[0] if status else 'gone'} again")
    members, behind = _sendable(connection, dict(read))
    if not members:
        raise BuildRefused(_moved_on(connection, dict(read)))
    if away := _split_away(connection, dict(read)):
        raise BuildRefused(left_with_commits([member["item"] for member in away], read["branch"]))
    if waiting := _waiting(connection, members, behind):
        raise BuildRefused(f"{waiting}; Fix sends the bundle back once that is done")
    named = LANE_ENTRY.match(read["detail"] or "")
    return members, *_lane_entry(connection, read["branch"], named.group(1) if named else None)


def _tasks_refusals(connection, items: list[int], *, once_ready: bool = False) -> dict[int, str]:
    """Why Tasks' Build (`queue`) refuses each of `items`, the rest pressed together: what a step that names Tasks
    asks, so the step named is one Tasks takes (review of build/sd-3300). It reads as the press reads: a restore
    refuses all; each item passes `_item` with the press's rides (`_pressed_rides`), a build's park lifted. An item
    refused leaves the press, so the rest is read again without it: a member that waits on a refused design is
    refused too. `once_ready`: as the press reads an item once it is set ready, its park by hand and
    `_press_refusal`, for a planning or blocked one."""
    if restoration_pending(connection):
        return dict.fromkeys(items, RESTORING)
    refused: dict[int, str] = {}
    while True:
        pressed = [item for item in items if item not in refused]
        riding = _pressed_rides(connection, pressed)
        found: dict[int, str] = {}
        for item in pressed:
            why: str | None = ""
            if once_ready:
                why = (f"item {item} {parked_why(connection, item)}" if hand_park(connection, item) else
                       _press_refusal(connection, connection.execute(_REPO, (item,)).fetchone(), riding=riding))
            else:
                try:
                    _item(connection, item, riding=riding, lift=True)
                except BuildRefused as refusal:
                    why = str(refusal)
            if why:
                found[item] = why
        if not found:
            return refused
        refused.update(found)


def _moved_on(connection, read: dict) -> str:
    """Why Fix has no bundle to send back for `read`, its lead item no longer in_progress on its branch, with the step
    that works from its lead's status (sd:12759): Tasks builds only a ready item, so a planning or blocked lead is
    set ready first; a lead a hand split moved to a lane entry of its own that holds its work is named with that
    entry's step, as Tasks' Build refuses it (`_split_holds`, sd:12761), or one that merged it (`left_bundle`,
    lane review at 7b646926), and the rest left to build fresh (`split_left`); a done or cancelled lead leaves
    nothing to send back. Each Tasks step is named only when Tasks' own check takes it (`_tasks_refusals`); else
    that check's refusal is named."""
    lead = connection.execute("SELECT item FROM build WHERE id = ?", (read["build"],)).fetchone()["item"]
    row = connection.execute("SELECT status, fields FROM item WHERE id = ?", (lead,)).fetchone()
    status = writes.status_under_park(row) if row is not None else "gone"
    said = f"its lead sd:{lead} moved on since the lane failed and is {status}"
    entry = _newest_elsewhere(connection, lead, read["branch"])
    if entry.get("status") in (*LANE_HOLDS, "merged"):  # as `left_bundle` reads a split
        moved = f"its lead sd:{lead} moved to lane entry {entry.get('id')} on branch {entry.get('branch')}, which"
        if entry["status"] == "merged":
            said = f"{moved} merged it"
        else:
            step = "it lands or fails there" if entry["status"] in reads.LANE_LIVE else "Retry that entry in the lane"
            said = f"{moved} is {entry['status']} and holds its work; {step}"
        rest = [member["item"] for member in _send_back_candidates(connection, read)
                if member["item"] != lead and not held_elsewhere(connection, member["item"], read["branch"])]
        refused = _tasks_refusals(connection, rest)
        steps = [f"Tasks refuses sd:{item}: {refused[item]}" for item in rest if item in refused]
        if free := [item for item in rest if item not in refused]:
            names = ", ".join(f"sd:{item}" for item in free)
            steps.insert(0, f"Build {names} from Tasks to build them fresh on a new branch")
        return "; ".join([said, *(steps or ["nothing is left to send back"] if entry["status"] == "merged" else steps)])
    if status in ("ready", "planning", "blocked"):
        if why := _tasks_refusals(connection, [lead], once_ready=status != "ready").get(lead):
            return f"{said}; Tasks refuses it: {why}"
        return f"{said}; {'' if status == 'ready' else 'set it ready, then '}Build it from Tasks"
    if status == "in_progress":
        return f"its lead sd:{lead} has a newer build; act on that build"
    return f"{said}; nothing is left to send back"


def lane_fix(connection, run: str, finding: str, *, who: str) -> list[int]:
    """Fix on a failed lane entry (pack sd:8584): the bundle whose run ended `lane_failed` goes back to its builder
    with `finding` as a Send to builder note, as a conflict's rebuild does; the items queued again. The lane entry is
    handed back to the builder first. The caller holds the transaction and checked the lead's revision. A state
    `lane_fix_check` refuses is `BuildRefused` and writes nothing."""
    members, key, entry = lane_fix_check(connection, run)
    _leave(connection, _sendable(connection, dict(connection.execute("SELECT * FROM runner_run WHERE id = ?",
                                                                     (run,)).fetchone()))[1],
           who=who, run=run, parked=True, note=f"left Fix of build run {run}: it waits on an item of its bundle")
    stamp = clock()
    _hand_back(connection, key, entry, run, who=who, by="Fix", stamp=stamp)
    said = f"Fix of build run {run}'s failed lane entry"
    _send_back(connection, members, FINDING + finding, stamp, who=who, why=said, result=said, said=said)
    return [member["item"] for member in members]


def _hand_back(connection, key: str, entry: dict, run: str, *, who: str, by: str, stamp: str) -> None:
    """The builder now owns the worktree: the lane entry at `key` is cancelled and `handed_back`, a new checkpoint
    row of its key, so `sd_lane.retry` refuses it (pack sd:8584). Fix and a conflict rebuild both write it."""
    entry.update(status="cancelled", finished_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 handed_back={"run": run, "by": who, "at": stamp},
                 reason=f"handed back to its builder by {by} (build run {run}); it was {entry['status']}: "
                        f"{entry.get('reason') or 'no reason kept'}"[:2000])
    connection.execute("INSERT INTO state(kind, key, timestamp, body) VALUES ('checkpoint', ?, ?, ?)",
                       (key, stamp, json.dumps(entry, sort_keys=True)))


def take_over(connection, failed: dict, run: str) -> str:
    """Build run `run` starts its branch at the failed bundle `failed`'s tip (`lane_failed_start`), so it owns that
    work now: the failed lane entry is handed back (`_hand_back`), as Fix does. Its head may stay unchanged, and the
    lane refuses a head an imported entry ended (`sd_lane.refuse_ran`) but not a cancelled one; nor does a Retry
    of the old entry deliver the same commits beside the rebuild (lead review of build/sd-1808). Only the entry the
    failed run recorded is handed back, as the conflict rebuild checks: a newer one on that branch (a lane Retry)
    is an attempt this build never read. Answers "" once handed back, or why not: one already handed back by an
    earlier try of this start, another entry, or a lane not read, writes nothing, and the enqueue then names
    any refusal."""
    named = LANE_ENTRY.match(failed["detail"] or "")
    ident = named.group(1) if named else None
    with transaction(connection):
        try:
            key, entry = _lane_entry(connection, failed["branch"], ident, actor="the rebuild")
            if ident is not None and entry.get("id") != ident:
                raise BuildRefused(f"branch {failed['branch']}'s newest lane entry is {entry.get('id')}, not {ident}")
        except BuildRefused as refused:
            return str(refused)
        _hand_back(connection, key, entry, run, who="build", by="a rebuild", stamp=clock())
    return ""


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
        if isinstance(entry, dict) and entry.get("branch") == branch and entry.get("status") in ("pending", "running"):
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
    if entry.get("status") not in takes:
        raise BuildRefused(f"branch {branch}'s newest lane entry is {entry.get('status')}; {actor} takes a failed one")
    if entry.get("handed_back"):
        raise BuildRefused(f"branch {branch}'s newest lane entry was handed back to its builder already; {actor} "
                           "writes nothing")
    return key, entry


class Probe:
    """The liveness probe: `alive` and `group` are True, False (ESRCH) or None (EPERM, unknown); `started` is `ps -o lstart=`."""

    @staticmethod
    def alive(pid: int) -> bool | None:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return None
        return True

    @staticmethod
    def group(pgid: int) -> bool | None:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            # macOS answers EPERM for a group of zombies only (sd:6406): one runs nothing, so it is gone.
            return False if _zombies_only(pgid) else None
        except OSError:
            return None
        return True

    @staticmethod
    def started(pid: int) -> str | None:
        try:
            done = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True,
                                  timeout=10, check=False, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            return None
        if done.returncode != 0:
            return None
        return " ".join(done.stdout.split()) or None


def _zombies_only(pgid: int) -> bool:
    """Whether `ps` reads every member of the group as a zombie (none left counts); False when unread."""
    try:
        done = subprocess.run(["ps", "-A", "-o", "pgid=,stat="], capture_output=True, text=True,
                              timeout=10, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    if done.returncode != 0:
        return False
    rows = [line.split() for line in done.stdout.splitlines()]
    return all(row[1].startswith("Z") for row in rows if len(row) == 2 and row[0] == str(pgid))


def _age(stamp: str, now: str) -> float:
    return (datetime.fromisoformat(now) - datetime.fromisoformat(stamp)).total_seconds()


def alive(row: dict, *, now: str, probe=Probe) -> bool:
    """Whether a run's supervisor lives: a beat (or, before the first, the claim) under `STALE_SECONDS` old,
    and its pid answering with the process start it recorded.

    A probe that cannot answer is no verdict: the run counts as alive until
    its beat goes stale, which needs no probe.
    """
    if _age(row["heartbeat_at"] or row["created_at"], now) >= STALE_SECONDS:
        return False
    pid = row["supervisor_pid"]
    if pid is None:
        return True
    answer = probe.alive(pid)
    if answer is not True:
        return answer is None
    started = probe.started(pid)
    return started is None or started == row["supervisor_start"]


def same_process(pid: int | None, start: str | None, *, probe=Probe) -> bool:
    """Whether `pid` is the process a run recorded: alive, and started at `start`.

    Anything less is not proof: no pid or start recorded, a pid gone, a start
    that differs (the pid was reused) or one the probe cannot read. Nothing is
    signalled without it.
    """
    if pid is None or not start or probe.alive(pid) is not True:
        return False
    return probe.started(pid) == start


GONE, OURS, UNSURE = "gone", "ours", "unsure"
#: Outcomes of a run that ended unretried while a process may live: it keeps its lease until `_release`.
HELD = ("blocked", "abandoned")
#: Unsure reaps in a row before a run ends blocked.
DOUBTS = 3


def _side(pid: int | None, start: str | None, pgid: int | None, *, probe=Probe) -> str:
    """One process of a run, and its group, as gone, ours or unsure: the one probe `verdict` takes twice.

    - Gone: nothing recorded (no process was spawned), or ESRCH on the group
      with the pid dead or now started at another time.
    - Ours: the pid answers with the start the run recorded, and its group
      is recorded, so a kill can reach every child.
    - Unsure: anything else, such as a pid with no group recorded, a group
      with members while its leader is dead or reused, EPERM, an unread
      start or an unknown probe.
    """
    if pid is None and pgid is None:
        return GONE
    if pid is not None and same_process(pid, start, probe=probe):
        return OURS if pgid is not None else UNSURE
    if pgid is None or probe.group(pgid) is not False:
        return UNSURE
    if pid is None:
        return GONE
    answer = probe.alive(pid)
    if answer is False:
        return GONE
    started = probe.started(pid) if answer is True else None
    return GONE if started is not None and started != start else UNSURE


def verdict(row: dict, *, probe=Probe) -> tuple[str, list[int]]:
    """What a reap may do to an ended run's processes, and the groups to kill: every gone, release or retry asks it.

    The supervisor (`supervisor_pid`, `supervisor_pgid`) and the builder
    (`builder_pgid` and its leader) are each a `_side`; the run is `UNSURE`
    when either is, else `OURS` when either is, else `GONE`. So nothing is
    released or retried until ESRCH answers on both groups, and a paused
    supervisor, or a child of a dead one, cannot run beside a replacement.
    """
    sides = [(_side(row["supervisor_pid"], row["supervisor_start"], row["supervisor_pgid"], probe=probe),
              row["supervisor_pgid"]),
             (_side(row["builder_pgid"], row["builder_start"], row["builder_pgid"], probe=probe), row["builder_pgid"])]
    states = [state for state, _ in sides]
    state = UNSURE if UNSURE in states else OURS if OURS in states else GONE
    return state, [group for side, group in sides if side == OURS] if state == OURS else []


def descendant_groups(pgid: int) -> dict[int, str] | None:
    """The groups that descendants of `pgid`'s members run in now, apart from `pgid`, each with its leader's
    start (`ps lstart`, "" when no leader lives); None when `ps` did not answer.

    `sd gate run` puts an unmanaged run's check in a group of its own, so a kill of the recorded groups alone
    left it running beside the retry (review of pack sd:7868). Read live, every group is one the run's own
    processes started, not a recorded number a reused pid may hold now.
    """
    try:
        listing = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,lstart="], capture_output=True, text=True,
                                 timeout=10, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if listing.returncode != 0:
        return None
    children: dict[int, list[tuple[int, int]]] = {}
    starts: dict[int, str] = {}
    todo: list[int] = []
    for line in listing.stdout.splitlines():
        fields = line.split()
        if len(fields) < 3 or not all(field.isdigit() for field in fields[:3]):
            continue
        pid, parent, group = map(int, fields[:3])
        starts[pid] = " ".join(fields[3:])
        children.setdefault(parent, []).append((pid, group))
        if group == pgid:
            todo.append(pid)
    found: dict[int, str] = {}
    seen = set(todo)
    while todo:
        for pid, group in children.get(todo.pop(), []):
            if pid not in seen:
                seen.add(pid)
                todo.append(pid)
                if group not in (pgid, os.getpgrp()) and group > 1:
                    found[group] = starts.get(group, "")
    return found


def kill_group(pgid: int) -> bool:
    """SIGKILL a builder's process group and each group its members' descendants run in; True once ESRCH
    answers on every one, False while one may live.

    A `ps` that did not answer leaves only the recorded group to signal and
    read: its ESRCH is True, as `end_group` reads it. A failed read blocked
    every reap, of managed builds too, with every group gone (review of
    3072db937).
    """
    if not isinstance(pgid, int) or pgid <= 1 or pgid == os.getpgrp():
        return False
    below = descendant_groups(pgid)
    groups = [pgid, *sorted(below or ())]
    for group in groups:
        try:
            os.killpg(group, signal.SIGKILL)
        except OSError:
            pass  # ESRCH: gone; EPERM may be a group of zombies only: the probe decides
    for _ in range(20):
        if all(Probe.group(group) is False for group in groups):
            return True
        time.sleep(0.1)
    return False


def reap(connection, *, now: str | None = None, probe=Probe, kill=kill_group,
         hosts: Collection[str | None] | None = None) -> list[dict]:
    """End every open build run that fails `alive`; the runs settled, each `{run, outcome, retry}`.

    1. Compare-and-set `outcome` (`interrupted`, or `cancelled` when a cancel
       was asked) where every `REAP_READS` column is the value read; a lost
       race means a writer moved the run (a beat, a registration, `enqueued`,
       a cancel), and the run is left alone this tick.
    2. Take the `verdict`. `OURS`: kill the supervisor's group, then the
       builder's; a group that still has a process after the SIGKILL ends
       the run `blocked`, not retried, unreleased with its lease until
       `_release` finds every group gone. `UNSURE`:
       the run stays ended and unreleased, its lease held, nothing killed;
       the `DOUBTS`th unsure reap in a row ends it blocked, not retried.
    3. `_settle` it in one transaction.

    A held run (`HELD`) goes to `_release` at any step, `enqueued` too. An
    open run at `enqueued` is left alone: it waits on the lane, and no
    supervisor runs until the merge; `checking` and `cleaning` run under a
    fresh supervisor and take the verdict like any step. Nothing is reaped while a restore
    awaits `sd restore resume`: `abandon` ended
    every run the restore found, and a run it did not find is not this
    store's to judge.

    Only the runs of `hosts` (`lane_hosts` when None) are judged: a pid or a
    group of another machine's run means nothing here (pack sd:7933). The
    hub then blocks another host's quiet runs without a probe, their leases kept (`_strand`).
    """
    hosts = lane_hosts(connection) if hosts is None else hosts
    settled = _reap(connection, open_runs, _settle, now=now, probe=probe, kill=kill, hosts=hosts)
    if None in hosts and not restoration_pending(connection):
        settled += _strand(connection, hosts, now=now or clock())
    return settled


def _strand(connection, hosts: Collection[str | None], *, now: str) -> list[dict]:
    """The hub ends another host's open runs blocked once both its dispatcher and the run went quiet (review
    rounds 3 and 4).

    Quiet is `dispatcher_gone` for the run's host and no run beat for
    `STALE_SECONDS`, read by `_lead_age`: that host stamps the beat on its
    own clock, so one too far ahead has no age and is no beat (pack
    sd:7970). A dispatcher beat too far ahead (`_ahead`) is a fast clock,
    not a dead dispatcher: that host's ticks still reap its own runs, so
    the hub leaves them while `_beat_moves` reads new beats recorded; once
    they stop, the runs strand as any quiet host's (pack sd:8001). A missing beat does not prove that host's processes
    stopped, so the run keeps its lease: it ends `blocked` with the reason
    (a pending cancel named in it), unreleased, and no Retry or claim takes
    its items until that host's own reap reads its groups gone and releases
    it. A held run stays held. No pid or group is probed or signalled: they
    are another machine's. A run at a lane step waits on that host's lane.
    """
    settled: list[dict] = []
    for row in open_runs(connection):
        host = run_host(row["owner"])
        if mine(row, hosts) or host is None or row["outcome"] is not None or row["step"] in LANE_STEPS:
            continue
        quiet = _lead_age(row["heartbeat_at"] or row["created_at"], now)
        if quiet is not None and quiet < STALE_SECONDS:
            continue
        gone = dispatcher_gone(connection, host)
        if gone is None:
            continue
        beat = _beat(connection, host)
        other = mismatched_build(beat["body"]) if beat else None
        if other is not None:
            # sd:10934: a host on another build is refused until it follows the pins; its runs pause.
            age = _lead_age(beat["timestamp"], now)
            if age is not None and age < MISMATCH_SECONDS:
                continue
            gone = f"{gone}; its last beat ran sd_db build {other}, not this hub's, over {MISMATCH_SECONDS} s ago"
        if _ahead(connection, host) is not None:
            if _beat_moves(connection, host, now):
                continue  # a beat too far ahead is skew: that host's ticks still reap its own runs
            gone = f"{gone}, and the hub recorded no beat from it for {STALE_SECONDS} s"
        detail = f"{host}'s dispatcher went quiet ({gone}) and the run sent no beat for {STALE_SECONDS} s"
        if row["cancel_requested"]:
            detail = f"{row['cancel_requested']}, but {detail}"
        with transaction(connection):
            if connection.execute(
                    f"UPDATE runner_run SET outcome = 'interrupted', detail = ?, updated_at = ? WHERE id = ? "
                    f"AND {_SAME}", (detail, clock(), row["id"], *(row[name] for name in REAP_READS))).rowcount != 1:
                continue
        result = _settle(connection, {**row, "outcome": "interrupted", "detail": detail},
                         block=f"the hub ended it on {host}: {detail}; it releases once {host} reads its groups gone")
        if result is not None:
            settled.append(result)
    return settled


def _reap(connection, runs, settle, *, now: str | None, probe, kill,
          hosts: Collection[str | None] | None = None) -> list[dict]:
    """`reap` over `runs(connection, hosts)`, each ended run passed to `settle`: a draft run's reap is this one too."""
    now = now or clock()
    settled: list[dict] = []
    if restoration_pending(connection):
        return settled
    for row in runs(connection, lane_hosts(connection) if hosts is None else hosts):
        if row["outcome"] in HELD:
            _release(connection, row, probe=probe)
            continue
        if row["step"] == "enqueued" and row["outcome"] is None:
            continue
        if row["outcome"] is None:
            if alive(row, now=now, probe=probe):
                continue
            outcome = "cancelled" if row["cancel_requested"] else "interrupted"
            detail = (row["cancel_requested"] if outcome == "cancelled"
                      else f"supervisor lost at step {row['step']}: no live beat for {STALE_SECONDS} s")
            with transaction(connection):
                if connection.execute(
                        f"UPDATE runner_run SET outcome = ?, detail = ?, updated_at = ? WHERE id = ? AND {_SAME}",
                        (outcome, detail, clock(), row["id"], *(row[name] for name in REAP_READS))).rowcount != 1:
                    continue
            row = {**row, "outcome": outcome, "detail": detail}
        (state, groups), block = verdict(row, probe=probe), None
        if state == UNSURE:
            doubts = _doubt(connection, row["id"])
            if doubts < DOUBTS:
                continue
            block = (f"{doubts} reaps in a row could not tell whether builder group {row['builder_pgid']} "
                     f"or supervisor {row['supervisor_pid']} still runs; nothing was killed")
        elif state == OURS:
            survivors = [group for group in groups if not kill(group)]
            if survivors:
                block = f"process group {', '.join(map(str, survivors))} still had a process after SIGKILL"
        result = settle(connection, row, block=block)
        if result is not None:
            settled.append(result)
    return settled


def _cancel_unwanted(connection, lead: int, ident: str, stamp: str) -> None:
    """Once run `ident` is released, cancel each blocked build of its bundle whose item is done or in planning: the
    lease kept it the runner's (`cancel_unwanted_blocked`). Every release calls it; one that did not left a done
    member's build blocked, and its item in the queue, for days (sd:12272)."""
    for member in _members(connection, lead, "blocked"):
        cancel_unwanted_blocked(connection, member["item"], stamp,
                                f"build run {ident} released; item is done or in planning")


def _release(connection, read: dict, *, probe=Probe) -> bool:
    """Release a held run (`blocked` or `abandoned`), and its lease, once `verdict` reads it gone; True if released.

    The probe alone decides: no kill, no retry, no note. Unsure or alive
    leaves the run as it is for the next tick. The write matches the row
    read, as the reap's compare-and-set does.
    """
    if verdict(read, probe=probe)[0] != GONE:
        return False
    with transaction(connection):
        stamp = clock()
        if connection.execute(f"UPDATE runner_run SET released_at = ?, updated_at = ? WHERE id = ? AND {_SAME}",
                              (stamp, stamp, read["id"], *(read[name] for name in REAP_READS))).rowcount != 1:
            return False
        connection.execute("UPDATE runner_lease SET released_at = ? WHERE run = ? AND released_at IS NULL",
                           (stamp, read["id"]))
        _cancel_unwanted(connection, read["build"], read["id"], stamp)
        if read["outcome"] == "blocked":
            _park(connection, read["id"], read["build"], stamp)
        return True


def _doubt(connection, ident: str) -> int:
    """Count one unsure reap on an ended, unreleased run; the count so far (0 when the run moved on)."""
    with transaction(connection):
        connection.execute("UPDATE runner_run SET doubts = COALESCE(doubts, 0) + 1, updated_at = ? "
                           "WHERE id = ? AND released_at IS NULL", (clock(), ident))
        row = connection.execute("SELECT doubts FROM runner_run WHERE id = ? AND released_at IS NULL",
                                 (ident,)).fetchone()
        return 0 if row is None else row["doubts"]


def _settle(connection, read: dict, *, block: str | None = None, skipped: Collection[int] = ()) -> dict | None:
    """Release an ended run and its lease, then retry it, block it, or end it cancelled, in one transaction.

    A retry is a fresh row: `run` + 1, the same worktree and branch, the
    `RESUME` step, the old `review_round` and `session_id`, no outcome; the
    old row's outcome stays set, so a late old supervisor writes nothing. A
    second loss at the same step blocks the bundle. A run with
    `cancel_requested` ends cancelled whatever its outcome: no fresh row,
    and each item back at ready parked, so auto-pickup leaves it (sd:9222).

    `read` is the row the reap decided on; nothing happens unless every
    `REAP_READS` column still holds its value (a cancel since then moves it).

    `block` names processes the reap could not end or could not judge: the
    bundle ends blocked, never retried, whatever the outcome. A member in
    `skipped` that waits on no question goes back to ready instead (`_skip`,
    sd:11248), never the lead, which stays to hold the block.
    """
    ident = read["id"]
    with transaction(connection):
        row = connection.execute(f"SELECT * FROM runner_run WHERE id = ? AND outcome IS NOT NULL AND {_SAME}",
                                 (ident, *(read[name] for name in REAP_READS))).fetchone()
        if row is None:
            return None
        stamp = clock()
        lead = row["build"]
        members = _members(connection, lead, "done" if row["step"] in LANE_STEPS else "running")
        if block is not None:
            # A process may live: the run stays unreleased and keeps its
            # lease, so it still counts in `room`, until `_release` finds
            # every group gone.
            reason = _blocked(row, block)
            connection.execute("UPDATE runner_run SET outcome = 'blocked', detail = ?, updated_at = ? WHERE id = ?",
                               (reason, stamp, ident))
            since = asked_since(connection, lead, row["run"])
            # Never the lead: its row is the bundle's status and its worktree holds the work, so a Retry of a
            # skipped lead left the blocked co-member out (review of sd:11248).
            left = [member for member in members if member["item"] in skipped and member["id"] != lead
                    and not waits_on_operator(connection, member["item"], since)]
            if len(left) < len(members):
                for member in left:
                    _skip(connection, member, ident, row["final"], stamp)
                members = [member for member in members if member not in left]
            _block(connection, members, reason, stamp, followup=not asked(row, reason))
            return {"run": ident, "outcome": "blocked", "retry": None, "blocked": block}
        connection.execute("UPDATE runner_run SET released_at = ?, updated_at = ? WHERE id = ?", (stamp, stamp, ident))
        connection.execute("UPDATE runner_lease SET released_at = ? WHERE run = ? AND released_at IS NULL", (stamp, ident))
        _cancel_unwanted(connection, lead, ident, stamp)
        retry = None
        if row["outcome"] == "cancelled" or row["cancel_requested"]:
            for member in members:
                connection.execute("UPDATE build SET status = 'cancelled', ended = ?, result = ? WHERE id = ?",
                                   (stamp, row["detail"], member["id"]))
                _move(connection, member["item"], "ready", f"build run {ident} {row['detail']}; worktree {row['work_path']} kept")
                # Parked, so auto-pickup does not queue it again on its next tick (sd:9222).
                park(connection, member["item"], ("ready",), stamp, CANCEL_PARKED.format(run=ident))
        elif row["outcome"] == RATE_LIMITED:
            # No loss and no block (pack sd:9907): the account, not the work, stopped it. The bundle queues again
            # as it was, its place kept, and its host claims nothing until the limit resets (`rate_hold`).
            host = run_host(row["owner"]) or this_host()
            until = hold_until(row["final"], stamp)
            set_setting(connection, hold_key(host), until)
            for member in members:
                connection.execute("UPDATE build SET status = 'queued', started = NULL, ended = NULL, "
                                   "result = NULL WHERE id = ?", (member["id"],))
                _move(connection, member["item"], "ready", f"build run {ident} hit the usage limit; queued again")
                add_note(connection, member["item"], "comment",
                         f"Build run {ident} hit the builder account's usage limit at step {row['step']}; "
                         f"build {member['id']} queued again; {host} builds from {until}")
        elif row["outcome"] in LOSSES:
            marks = ", ".join("?" for _ in LOSSES)
            losses = connection.execute(f"SELECT COUNT(*) FROM runner_run WHERE build = ? AND step IS ? "
                                        f"AND outcome IN ({marks})", (lead, row["step"], *LOSSES)).fetchone()[0]
            if not members:
                # Nothing of the bundle runs any more (a hand edit, an old
                # restore): released, and nothing to retry.
                pass
            elif losses <= RETRIES:
                step = row["step"] or "claimed"
                retry = _open_run(connection, lead, repo=row["repo"], owner=row["owner"], step=RESUME.get(step, step),
                                  model=row["model"] or OPUS, work=Path(row["work_path"]), stamp=stamp,
                                  session_id=row["session_id"], review_round=row["review_round"])
                for member in members:
                    add_note(connection, member["item"], "comment",
                             f"Build run {ident} lost at step {row['step']}; retried as run {retry}")
            elif row["step"] == "checking":
                retry = _health_unknown(connection, row, members, stamp)
            elif row["step"] == "cleaning":
                # Merged, and the lane owns the items: nothing is blocked, the worktree just stays.
                connection.execute("UPDATE runner_run SET outcome = 'done', updated_at = ? WHERE id = ?",
                                   (stamp, ident))
                for member in members:
                    add_note(connection, member["item"], "comment",
                             f"Build run {ident} lost at cleaning a second time; worktree {row['work_path']} kept: "
                             f"remove it by hand once it is clean")
                return {"run": ident, "outcome": "done", "retry": None, "blocked": None}
            else:
                reason = (f"build run {ident} lost at step {row['step']} a second time; "
                          f"log {row['log_path'] or 'none'}, worktree {row['work_path']}")
                _block(connection, members, reason, stamp)
                _park(connection, ident, lead, stamp)
        return {"run": ident, "outcome": row["outcome"], "retry": retry, "blocked": block}


def _health_unknown(connection, row, members: list[dict], stamp: str) -> str:
    """A second loss at `checking`: the merge's health is unknown, so auto-pickup goes off first, an item is filed,
    and a fresh row goes on to `cleaning` (design, "Run ownership by step"); the fresh row's id."""
    set_setting(connection, AUTO_PICKUP, None)
    filed = create_item(connection, kind="task", title=f"Build run {row['id']}: health unknown after its merge",
                        repo=row["repo"])
    add_note(connection, filed, "comment",
             f"Build run {row['id']} was lost at checking a second time, so the health check after its merge has no "
             f"answer. Auto-pickup ({AUTO_PICKUP}) is off. Run `repo-sync.sh refresh` and `dashboard.sh health`, "
             f"then turn it on again. Log {row['log_path'] or 'none'}.")
    retry = _open_run(connection, row["build"], repo=row["repo"], owner=row["owner"], step="cleaning",
                      model=row["model"] or OPUS, work=Path(row["work_path"]), stamp=stamp,
                      session_id=row["session_id"], review_round=row["review_round"])
    for member in members:
        add_note(connection, member["item"], "comment",
                 f"Build run {row['id']} lost at checking a second time; auto-pickup is off, item {filed} filed, "
                 f"run {retry} cleans up")
    return retry


def _blocked(row, block: str) -> str:
    """The reason a blocked run `row` records for its `block`."""
    return (f"build run {row['id']} ended at step {row['step']}: {block}; check the group, then requeue or "
            f"cancel; log {row['log_path'] or 'none'}, worktree {row['work_path']}")


def asked(row, reason: str) -> bool:
    """Whether `reason` is, whole, run `row`'s reason for an `ASKED` block, its list `sd:N, sd:N` read from the
    reason itself. The recorded reason alone decides: members and notes move after the run ends (class pass of
    sd:9219), and a reason that only quotes `ASKED`, such as a review finding, is another block."""
    head, tail = _blocked(row, ASKED + "\0").split("\0")
    return re.fullmatch(re.escape(head) + r"sd:\d+(, sd:\d+)*" + re.escape(tail), reason) is not None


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


def _park(connection, ident: str, lead: int, stamp: str) -> None:
    """Park each item of a blocked run, once the run and its lease are released, as the nightly prune parks an idle
    one (pack sd:6132, sd:6008). A run blocked by its questions (`ASKED`) parks none: its items wait on the
    operator's answers, and a park would hide them (sd:9219). Nor does it park an item whose own pull request
    waits (`_pull_waits`): it is in review, and a park hid it (sd:12225). Only this park skips one: a cancel's or
    a wait's park holds auto-pickup, which must not take the item once its pull request closes (review of
    sd:12225)."""
    row = connection.execute("SELECT * FROM runner_run WHERE id = ?", (ident,)).fetchone()
    if asked(row, row["detail"] or ""):
        return
    for member in _members(connection, lead, "blocked"):
        if _pull_waits(connection, member["item"]):
            continue
        park(connection, member["item"], ("blocked",), stamp, PARKED.format(run=ident))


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


def abandon(connection, reason: str) -> list[str]:
    """End every unreleased build or draft run `abandoned`, never retried; the ids.

    A restore and a promotion call it in the transaction that blocks the
    builds: the rows came from a store, or a machine, that is no longer
    this one, so nothing may signal or retry them from here. Each keeps its
    lease, as a `blocked` run does, until a reap's `_release` finds its
    groups gone: a supervisor of the old store may still run here.
    """
    with transaction(connection):
        stamp = clock()
        runs = [row["id"] for row in connection.execute(
            "SELECT runner_run.id, runner_run.outcome FROM runner_run JOIN build "
            "ON build.id = runner_run.build WHERE runner_run.released_at IS NULL AND build.scope IN (?, ?) "
            "ORDER BY runner_run.created_at, runner_run.id", (SCOPE, DRAFT)) if row["outcome"] not in HELD]
        for ident in runs:
            connection.execute("UPDATE runner_run SET outcome = 'abandoned', detail = COALESCE(detail, ?), "
                               "updated_at = ? WHERE id = ?", (reason, stamp, ident))
        return runs


def _move(connection, item: int, target: str, reason: str) -> None:
    row = connection.execute("SELECT status FROM item WHERE id = ?", (item,)).fetchone()
    if row is not None and row["status"] != target and row["status"] != "done":
        transition(connection, item, target, who="build", reason=reason)
