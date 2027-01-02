"""The nightly row prune: what ages out of the database, after a backup passed.

One retention table, read by one prune that `sd db backup` runs after
its snapshot restored and compared, and never before. What the table says:

    cost rows        never.  The ledger: a build's budget is admitted
                     by summing its rows and the item screen reports an item
                     by them, so a hole in it is a budget spent twice or a
                     cost understated (prd C-70).
    exec notes       never.  The audit record of what the palette ran --
                     identity, entry, arguments, exit code -- and it leaves
                     only with its item (prd C-66).
    exec output      ninety days.  The output file under `<db>/executions/`
                     is removed and the note is marked `output expired`; the
                     palette then says so instead of reading nothing.
    heartbeat rows   one per key.  Schema 005 already keeps `runner` unique
                     with a partial index; every other key accumulates a row
                     per tick, and the newest is the only one any reader asks
                     for. A `session:` row older than `sessions.STALE` goes
                     whole: that session ended without its hook (sd:6024).
    checkpoint rows  deleted outright by three rules (sd:3472, sd:8655); no
                     copy is kept anywhere (sd:9064).
                     `NEWEST_ONLY_CHECKPOINTS`: one row per key, once the
                     key sat a week. Every reader takes the newest row
                     (`ship.read`, `LIMIT 1`, `MAX(id)`), yet `ship.save`
                     appends one before each side effect: 24k `ship:` rows
                     held 700 MB on 2026-10-12. A key whose newest row is
                     younger than `CHECKPOINT_IDLE_AGE` keeps every row, so
                     a live ship's phases stay readable; a `ship:` key
                     keeps them a day, `SHIP_IDLE_AGE`; and a
                     `ROW_AGED_CHECKPOINTS` key, `contribution:`, loses
                     each superseded row at that age, since an open pull
                     request's key is written every day. `STALE_CHECKPOINTS`:
                     a merged `ship:` key that
                     owes no close and whose items are done, or an unmerged
                     one with no pull request and no review pass
                     (sd:12283), or with a pass and its item done
                     (sd:15852), goes whole once it sat `STALE_KEY_AGE`.
                     `GATE_CHECKPOINTS`: an `sd-gate-receipt:` or
                     `sd-gate-failure:` key goes whole once it sat
                     `GATE_KEY_AGE`, a day: its readers refuse a record
                     over six hours old.
                     `NEWEST_AND_RESOLVED_CHECKPOINTS`: the newest row and
                     the newest resolved row, at any age: `contribution_sync`
                     and `removal` read only the newest resolved one, and
                     the one key held 408 rows, 305 MB, on 2026-11-13.
                     `FIRST_AND_NEWEST_CHECKPOINTS`: the first row and the
                     newest, once the newest is older than `LANE_IDLE_AGE`:
                     `sd_lane.enqueue_order` reads the first as the queue
                     order, the lane reads the newest, and `entry_times`
                     reads the rows between only inside its 7-day window.
                     `KEPT_CHECKPOINTS` names every
                     other checkpoint key a writer uses, and why it stays.
                     `CLOSED_CHECKPOINTS` (sd:13584): a pull request or
                     issue closed and idle `CLOSED_KEY_AGE` goes whole, a
                     lane entry idle `LANE_KEY_AGE` (Metrics' 6mo range)
                     but its repository's newest (Metrics' person-merged share),
                     with a pull request's successful observe heartbeat, once no
                     reader needs it: a lane entry when every item it
                     delivers is done, no kept entry names one, and it
                     owes no post-merge or release; a pull request with no
                     acknowledgement, attention or unsent notification and
                     no item naming or depending on it. The lane queue is these rows, so this is its
                     compaction. A no-item review record stays. `RETIRED_CHECKPOINTS`: keys no
                     writer uses go at any age.
    aged rows        ninety days (sd:13584).  `judgment` but a kept row's
                     ancestors, a closed or merged
                     `shadow` row the sync no longer sees, and a released
                     `runner_run` and its lease once its whole build was
                     released that long ago and every item it built is
                     done; an item's newest design run, a `build`-scope
                     run, and one a cost row or open note cites stay. Cost, exec
                     notes, builds and items stay (`age_rows`).
                     `request_outcome` goes at a week (`OUTCOME_AGE`):
                     a client asks for an outcome for a minute.
    clean reports    seven days in `planning`, then `done`.  `reporting.ingest`
                     opens every report as `planning`; an attention report
                     carries a followup and waits for a person, a clean one
                     carries nothing and waited for nobody -- 127 of them sat
                     in `planning` on the live database on 2026-09-12. The
                     row stays; only its status moves, by the transition
                     `acknowledge` uses, as `retention`.

                     Since sd:739 there are far fewer of them to settle: a
                     quiet tick through `reporting.ingest_log` writes a
                     heartbeat instead of an item, and since sd:3509 a
                     recovery does too, so that path files no clean report.
                     It is `ingest_log` that changed, not `ingest`: a
                     caller that files a report directly still files one
                     per run, and `prune` below is such a caller -- its own
                     successful report is clean.  This rule is unchanged
                     and still needed -- direct callers keep arriving, and
                     rows predating those changes are still here.
    backups          `backup --keep N` or `--keep-days N`, not here. The
                     nightly job keeps 90 days by the 2026-12-11 ruling,
                     every snapshot but the newest zstd-compressed
                     (sd:13607), and this module does not touch it. The
                     hourly job keeps a rolling week with `--keep-days 7`
                     and skips this prune with `--no-row-prune`, so it
                     files no report item.
    free pages       a VACUUM once `VACUUM_FREE_BYTES` are free, by the
                     backup job after this prune, never inside it.
    build logs       thirty days (sd:11320).  A build run's files under
                     `<root>/<repository>/build/` of the local root
                     (`build_run.local_root`) and `sd.bulk_storage_root`,
                     by mtime, once every run that owns them was released
                     (`build_run._released`), unless an open item's note or
                     a lane entry not merged or cancelled cites the run id,
                     the `sd-N` stem or the file name, exactly; one of a
                     run's files cites the run, and a sentence's end
                     punctuation is no part of a word. Only names a build
                     writes go; a symlink or another file stays. A root
                     that does not read is named in the report, which asks
                     for a person; so is a lane entry that does not read,
                     and that night removes no build log at all.
    lane logs        thirty days (sd:13650).  What the lane writes under
                     `<lane root>/<repository>/lane/logs/`: a step's
                     `<step>-<item>-<stamp>.log` and its `shots-<item>-<stamp>`
                     folder of PNGs, by mtime, once the item is `done` or
                     `cancelled` in this database under a repository of the
                     lane folder's name, unless an
                     open item's note or a lane entry not merged or cancelled
                     cites the file, as the build log rule reads citations:
                     by name or stem, case folded; a shots folder stays
                     whole when one PNG in it is cited.
                     The lane root is `lane_log_root`'s. Another name, a
                     symlink, or a shots folder holding anything but PNGs
                     stays; a lane entry that does not read keeps them all.
                     A shots folder its parent will not let go keeps
                     its PNGs; one that does not go is named in the
                     report (sd:14399).
                     They are removed, not compressed: nothing reads a lane
                     log after its entry closed.
    runner journals  rewritten, never removed (sd:12283).  A released run's
                     file from before migration 014, 018 or 042 takes
                     today's shape (`runner_journal.refresh_released`):
                     the backup check needs a file for each run.
    path skill uses  deleted outright (sd:13583).  A `skill_use` row whose
                     skill holds a `/` is a pasted file path the prompt hook
                     once took for a slash command; no skill name holds one.
    kept worktrees   never.  A kept clone may hold work; this prune does not
                     touch it.
    untouched P4     thirty days, then parked (sd:3007).  An open priority-4
                     item whose newest `updated_at` or note is older than the
                     age moves to status `parked` and gets a `comment` note by
                     `retention`. Parked items leave Today and the backlog and
                     stay readable by id and in the capture list. Writing
                     pieces keep their own park; an item with a due date
                     waits on it; P1-P3 are never touched.
                     `workflow.edit_item` unparks one to the status it left,
                     and parks an item by hand (sd:5905, sd:11275).
    idle planning    ninety days, then parked (sd:6008, sd:11319).  An
                     open item in `planning` parks by the same touch rule,
                     any priority, whether or not a build ever ran it,
                     with its own note. Reports and followups wait for a
                     person, and
                     a recurring item, like a dated one, waits on its date.

There is no request-log rule, and the prd's table no longer names one (it
said "the request log thirty days" until the 2026-09-12 amendment, sd:541).
There is no such store: the dashboard silences its HTTP log (`server.py`'s
`log_message`) and writes no request rows; the `operator-action` checkpoint
rows are accepted mutations `reporting.metrics` counts by week, not a
request log. Should a store ever be written, its rule goes in the prd's
table first and here second.

The prune writes one `report` item with the counts it removed, so the
Operations screen shows what the night took, and it refuses to run against
a backup that did not pass: not the caller's word for it, but the dated
directory verified again and its checkpoint row found in this database.
"""

from __future__ import annotations

import errno
import json
import os
import re
import sqlite3
import stat
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import pack, removal, reporting, runner_journal, sessions, shadow_sync
from .backup import BULK_PATTERN, Snapshot, passed
from .database import refuse_hub_only, transaction
from .errors import SdDbError
from .reads import NOT_A_DOCUMENT, lane_entries
from .repos import item_refs
from .writes import TransitionRefused, add_note, park, transition

#: How long an `exec` note keeps its output file.
EXEC_OUTPUT_AGE = timedelta(days=90)

#: How long a checkpoint key goes unwritten before its older rows go.
CHECKPOINT_IDLE_AGE = timedelta(days=7)

#: Checkpoint key prefixes whose every reader takes the newest row per key.
#: All but the last two are written through `ship.save` and read through
#: `ship.read`.
NEWEST_ONLY_CHECKPOINTS = (
    "ship:", "ship-review-no-item:", "ship-review-no-item-index:", "ship-adjudication:",
    "ship-adjudication-no-item:", "sd-gate-receipt:", "sd-check-receipt:", "contribution:", "provider-orders:",
    "review:", "jira-moves", "sd-gate-failure:",
)

#: How long a `ship:` key goes unwritten before its superseded rows go: a day, not the week of
#: `CHECKPOINT_IDLE_AGE` (sd:15852). `ship.save` appends the whole receipt before each side effect, up to 57 rows
#: of 434 kB a key, and at a week 4,656 superseded rows held 120 MB on 2026-12-25. A key written inside the day
#: keeps every row. Every reader takes the newest row but one: `sd-review`'s blocker checklist (`BLOCKER_QUERY`)
#: reads each receipt's newest row before the reviewed base's commit time, 14 days back. For a base over a day
#: old it loses the classes of a receipt written after that base. Accepted: the lines are an advisory hint, the
#: week's rule dropped the same rows six days later, and a lane branch merges origin/main before its review.
SHIP_IDLE_AGE = timedelta(days=1)

#: Newest-only prefixes whose superseded rows go by their own age, `CHECKPOINT_IDLE_AGE`, not the key's (sd:15852):
#: an open pull request or issue is read every day, so its key never sat a week and kept every reading, 17,842
#: rows on 58 keys on 2026-12-25. `build_claim._ended_after` reads a key's rows together, for the last read that
#: saw a pull request open: the newest stays, an unchanged read moves it in place (`contributions._save`), and an
#: end over a week old is dated by its own close time, as it is once a key sat a week.
ROW_AGED_CHECKPOINTS = ("contribution:",)

#: Newest-only prefixes whose newest row goes too once the key sat
#: `STALE_KEY_AGE` (sd:8879): after the rules above, these newest rows held
#: most of 426 MB on 2026-11-14. A ship receipt goes once
#: its phase is `merged`, or it opened no pull request and holds no review
#: pass (`_unsent`, sd:12283); one whose pull request exists or may is what
#: resume, watch, merge and reconcile read, and one with a pass is what the
#: review cap counts, until its item is done (`HISTORY_KEYS`).
#: A merged one with a `closing_owed` not yet `closing_paid` stays too:
#: `sd_ship_squash.owed_closes` pays it on a later squash. So does one
#: whose delivered or co-delivered items are not all `done` (`_delivered`).
STALE_CHECKPOINTS = ("ship:",)

#: How long a `STALE_CHECKPOINTS` key goes unwritten before its newest row goes.
STALE_KEY_AGE = timedelta(days=30)

#: Newest-only prefixes whose key goes whole, superseded rows and newest, once it sat `GATE_KEY_AGE`: a gate
#: receipt stands thirty minutes, or six hours when keyed by tree (`sd_gate_receipts.REUSE_WINDOW_SECONDS`,
#: `TREE_REUSE_WINDOW_SECONDS`), and a failed gate's record as long (`sd_gate_fix.FAILURE_WINDOW_SECONDS`).
#: Every reader takes the key's newest row and refuses one past its window, so a day-old key has none. At
#: `STALE_KEY_AGE` these held 2,014 rows, 29 MB, on 2026-12-25.
GATE_CHECKPOINTS = ("sd-gate-receipt:", "sd-gate-failure:")

#: How long a `GATE_CHECKPOINTS` key goes unwritten before it goes whole.
GATE_KEY_AGE = timedelta(days=1)
#: The ship phases before any pull request: a receipt in one goes whole once idle `STALE_KEY_AGE`, as a merged
#: one does, unless it holds an `OPENED_KEYS` field, or a `HISTORY_KEYS` pass while its item is not `done`
#: (sd:12283): a new prepare starts fresh. `ready_to_send` and
#: later have a pull request that merge and reconcile read from the receipt (review of build/sd-3042).
UNSENT_PHASES = ("new", "reviewing", "reviewed")
#: The receipt fields a create or its pull request leaves: a re-review after the create goes back to an
#: `UNSENT_PHASES` phase with them still set, and its pull request still needs the receipt.
OPENED_KEYS = ("create_dispatched", "opened_pull_request", "pull_request")
#: The receipt fields the review cap counts (`sd_ship_history.ReviewHistory.spent`): a receipt with a pass in
#: either keeps its newest row until its item is `done`, or a prepare resumed after `STALE_KEY_AGE` starts a
#: fresh receipt and a fresh budget (lane review of build/sd-3042). No prepare resumes for a done item, so the
#: row then goes at that age (sd:15852); an item with no row, or none named, keeps it. Superseded rows still go.
HISTORY_KEYS = ("passes", "superseded_reviews")
#: The receipt flags that hold an explicit `--copilot-review request|skip`, saved before lint runs: a receipt with
#: either true keeps its newest row, or a retry with the default `auto` loses the direction (lead review of
#: build/sd-3042).
DIRECTION_KEYS = ("copilot_review_owed", "copilot_review_suppressed")

#: Checkpoint keys, whole keys and not prefixes, whose readers take the newest
#: row and the newest resolved row: `contribution_sync._queue` and
#: `removal._malformed`, `resolved_at IS NOT NULL ORDER BY id DESC LIMIT 1`.
#: The rows between go at any age.
NEWEST_AND_RESOLVED_CHECKPOINTS = ("contribution-refresh-queue",)

#: Checkpoint key prefixes whose readers take each key's first row and its
#: newest: `sd_lane.enqueue_order`, `today` and `build` read `MIN(id)`, the
#: lane and `reads.lane_entries` read `MAX(id)`.
FIRST_AND_NEWEST_CHECKPOINTS = ("lane:",)

#: How long a `FIRST_AND_NEWEST_CHECKPOINTS` key goes unwritten before its
#: middle rows go: far past `sd_lane.TIMES_DAYS`, the window in which
#: `entry_times` reads them.
LANE_IDLE_AGE = timedelta(days=30)

#: Checkpoint keys retention never compacts, and why. A backup run id has no
#: prefix: it is 32 hex digits, one row per run.
KEPT_CHECKPOINTS = {
    "operator-action": "`reporting.metrics` counts every row by week",
    "operations:": "each row is a request or a cancel the operator made",
    "<backup run id>": "one row per run; `backup.passed` finds it by key",
    # A build run's own records (sd:15852): 1,899 rows, 88 kB, under three of them on 2026-12-25. A reader takes several rows of
    # a key, so none is newest-only, and a build stays for ever, so no run's end drops them.
    "build-round-head:": "`build_queue.repeated_round` reads each round's row since its run began",
    "build-rulings-applied:": "`rulings_applied` reads every mark of its build",
    "build-run-ruled:": "one row per ruled blocker; `ruled` and `settled` read each of the run's head",
    "build-run-filed:": "one row per blocker filed as an item; `filed_as` reads each of the build",
    "build-cap-split:": "one row per capped run; `build_run_dispatch.split_capped` reads the unresolved one",
}

#: Checkpoint key prefixes no writer has used since October 2026: every row goes, at any age (sd:13584).
RETIRED_CHECKPOINTS = ("review-ack:", "lane-request:", "sd-lane-pack:", "sd-gate-offload:")

#: How long a closed key of `CLOSED_CHECKPOINTS` goes unwritten before it goes whole (sd:13584).
CLOSED_KEY_AGE = timedelta(days=30)

#: How long a closed lane key goes unwritten before it goes whole: Metrics' 6mo range reads lane entries over
#: six calendar months, this one to date (`metrics_screen._ranged`, at most 184 days), ruling #138311.
LANE_KEY_AGE = timedelta(days=190)

#: A registered item's contribution url as `contributions._key` spells it: lowered, less a trailing slash.
_REGISTERED = ("lower(rtrim(json_extract(item.fields, '$.contribution.{name}'), '/'))")

#: Each prefix whose key goes whole once closed, and the predicate on its newest row (`newest`) that says
#: closed and that no reader needs it (sd:13584 class pass). A pull request or issue merged or closed, with
#: no acknowledgement or dismissal a later read would lose, and no item registering its url: its
#: notifications hold the followups it filed, which a read with no checkpoint files again. Age proves no
#: work finished (ruling #137011): open attention, a notification not `sent`, or an item's `depends_on`
#: naming the url (`contributions._unmet` reads that checkpoint) keeps the key. A no-item review
#: record is never here: its index rows name it, and a head it owns refuses every allocation once it is gone.
#: Lane keys have their own rule (`_closed_lanes`). Only url keys close: `contributions._unmet` reads an
#: `item:N` key's dependency observation for as long as the item lives (ruling #138311).
_CONTRIBUTION_CLOSED = ("json_extract(newest.body, '$.observation.state') IN ('merged', 'closed')"
                        " AND coalesce(json_array_length(newest.body, '$.acknowledged'), 0) = 0"
                        " AND coalesce(json_type(newest.body, '$.dismissed'), 'null') = 'null'"
                        " AND (coalesce(json_type(newest.body, '$.attention'), 'null') = 'null'"
                        "  OR (json_type(newest.body, '$.attention') = 'array'"
                        "   AND json_array_length(newest.body, '$.attention') = 0))"
                        " AND NOT EXISTS (SELECT 1 FROM json_each(newest.body, '$.notifications') AS notice"
                        "  WHERE CASE WHEN notice.type = 'object'"
                        "   THEN coalesce(json_extract(notice.value, '$.status'), '') <> 'sent' ELSE 1 END)"
                        # Not correlated, so SQLite reads each item set once per sweep, not once per key: per
                        # key, 5,000 keys over 3,000 items held the write lock past the writer timeout.
                        " AND newest.key NOT IN (SELECT held FROM ("
                        # A `depends_on` entry's url and contains_pull, spelled as `contributions._key` does.
                        "  SELECT form.prefix || lower(rtrim(json_extract(dep.value, form.path), '/')) AS held"
                        "   FROM item AS dependent, json_each(CASE WHEN json_valid(dependent.fields)"
                        "    THEN dependent.fields END, '$.contribution.depends_on') AS dep,"
                        "   (SELECT 'contribution:github:' AS prefix, '$.url' AS path"
                        "    UNION ALL SELECT 'contribution:issue:', '$.url'"
                        "    UNION ALL SELECT 'contribution:github:', '$.contains_pull') AS form"
                        "   WHERE dependent.kind IN ('task', 'followup') AND dep.type = 'object'"
                        "  UNION SELECT 'contribution:github:' || " + _REGISTERED.format(name="pull_url") +
                        "   FROM item WHERE item.kind IN ('task', 'followup') AND json_valid(item.fields)"
                        "  UNION SELECT 'contribution:issue:' || " + _REGISTERED.format(name="issue_url") +
                        "   FROM item WHERE item.kind IN ('task', 'followup') AND json_valid(item.fields))"
                        "  WHERE held IS NOT NULL)"
                        # An item's fields that do not read keep every key, as one that might register it.
                        " AND NOT EXISTS (SELECT 1 FROM item WHERE item.kind IN ('task', 'followup')"
                        "  AND item.fields IS NOT NULL AND NOT json_valid(item.fields))")
CLOSED_CHECKPOINTS = (("contribution:github:", _CONTRIBUTION_CLOSED), ("contribution:issue:", _CONTRIBUTION_CLOSED))

#: The release steps that end a merged lane entry's release chain (`sd_release.FINAL`).
LANE_DONE_RELEASE = ("done", "stopped")

#: The mark a lane entry's `post_merge` or `release` holds while that step is owed (`sd_lane_base.*_OWED`).
LANE_OWED = "owed"

#: The heartbeat each contribution key's observation writes, which goes once its key went, unless it says a failure.
OBSERVE_HEARTBEAT = "contribution-observe:"

#: How long an aged table row stays (sd:13584): judgment, closed shadow rows, released runs.
ROW_AGE = timedelta(days=90)

#: How long a `request_outcome` row stays (sd:15852): a client asks the hub for an outcome for a minute
#: (`remote.OUTCOME_BOUND`), and a person told to wait for the hub's answer asks within days. At `ROW_AGE`
#: 405,048 of 442,757 rows were over a week old on 2026-12-25. An id whose row went answers `absent`.
OUTCOME_AGE = timedelta(days=7)

#: How many ids one statement names: far under SQLite's variable limit.
CHUNK = 500

#: The free pages, in bytes, that make `vacuum` run.
VACUUM_FREE_BYTES = 50 * 1024 * 1024

#: How long, in milliseconds, `vacuum` waits for another writer's transaction.
VACUUM_BUSY_MS = 60_000

#: How long a clean run report waits in `planning` for an acknowledgement
#: before retention settles it.
CLEAN_REPORT_AGE = timedelta(days=7)

#: How long an open P4 item may go untouched before retention parks it.
P4_PARK_AGE = timedelta(days=30)

#: How long a `planning` item may go untouched before retention parks it.
PLANNING_PARK_AGE = timedelta(days=90)

#: The `who` on the status_change note a settled report carries.
RETENTION = "retention"

#: The key the note's body carries once its output is gone. The body is the
#: execution descriptor; `verify_descriptor` refuses a descriptor with an
#: extra key, which is right: an expired execution is never run again.
OUTPUT_EXPIRED = "output_expired"

#: The job name the report row is filed under.
JOB = "sd-db-prune"

#: How many ids of `planning` reports with unreadable `fields` the prune
#: report names: all of them up to this many in its text, far inside
#: `reporting.MAX_REPORT`, and fewer in the attention basis, which `ingest`
#: refuses past 2000 characters -- about 280 four-digit ids. A refused prune
#: report would fail the backup job every night after the expiry, compaction
#: and settle had already committed.
UNREADABLE_TEXT_IDS = 1000
UNREADABLE_BASIS_IDS = 20

LOG_NAME = re.compile(r"[a-f0-9]{32}\.log")

#: How long a build run's files stay once its runs were released (sd:11320).
BUILD_LOG_AGE = timedelta(days=30)
#: How long a lane's logs stay once their item closed (sd:13650).
LANE_LOG_AGE = timedelta(days=30)
#: How long the lane prune removes files under one write lock before it lets writers in and reads the
#: citations again: the citation read took 0.85 s on the hub (2026-12-14), and a writer waits `BUSY_TIMEOUT`.
LANE_LOCK_SECONDS = 2.0
#: How many lane files that did not go the report names, and how much of each.
DENIED_NAMED, DENIED_CHARS = 3, 200
#: A file a build writes: `<run id>.<what>` or `sd-<build>.<what>`; its stem is what a citation names.
BUILD_FILE = re.compile(r"(?:[0-9a-f]{32}|sd-[0-9]+)\.[A-Za-z0-9_.-]+")
#: A log the lane writes, each step by its writer's name: `sd_lane_process` (prepare, merge and its
#: `-retry<N>`), `sd_lane_land` (fast-forward), `sd_lane_train` (speculate, train-*, a prepare's `-retry`);
#: `<step>-<item>-<UTC stamp>`.
LANE_LOG = re.compile(r"(?:prepare|merge|fast-forward|speculate|train-join|train-prepare|train-merge)-([0-9]+)"
                      r"-[0-9]{8}T[0-9]{6}(?:-retry[0-9]*)?\.log")
#: The folder `draw_shots` fills for one prepare, and a file `dashboard.sh shots` writes in it:
#: `<page>-<light|dark>-<N>.png`.
LANE_SHOTS = re.compile(r"shots-([0-9]+)-[0-9]{8}T[0-9]{6}")
SHOT_FILE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*-(?:light|dark)-[0-9]+\.png")
#: What cites a file in case-folded text, by its stem's shape wherever it stands: a word split lost a name
#: beside a letter, as a color code or a JSON escape puts there (reviews of build/sd-2754 and build/sd-3758).
#: A run id is read at every offset, so one inside a longer hex string counts: a doubt keeps the file.
CITED_RUN = re.compile(r"(?=([0-9a-f]{32}))")
CITED_STEM = re.compile(r"sd-[0-9]+")
CITED_LANE = re.compile(r"((?:prepare|merge|fast-forward|speculate|train-join|train-prepare|train-merge|shots)-[0-9]+"
                        r"-[0-9]{8}t[0-9]{6})(?:-retry[0-9]*)?")
#: The end of a shot's stem; its page is the name characters before it, at most `NAME_CHARS`.
CITED_SHOT = re.compile(r"-(?:light|dark)-[0-9]+")
NAME_CHARS = 255
#: The lane entry states that are closed for good; an entry in any other state, or in none, is open.
LANE_CLOSED = ("merged", "cancelled")


class RetentionRefused(SdDbError):
    """The prune did not run, and nothing was removed."""


class VacuumStageFailed(SdDbError):
    """The VACUUM ran, or was not due, and a later stage failed; the message names both."""


@dataclass(frozen=True)
class Pruned:
    """What one night's prune removed, and the report row that says so."""

    exec_outputs: int
    heartbeats: int
    clean_reports: int
    report: int
    parked: int = 0
    checkpoints: int = 0
    build_logs: int = 0
    journals: int = 0
    lane_logs: int = 0
    skill_uses: int = 0
    rows: int = 0

    @property
    def counts(self) -> dict[str, int]:
        return {"exec_outputs": self.exec_outputs, "heartbeats": self.heartbeats,
                "checkpoints": self.checkpoints, "clean_reports": self.clean_reports, "parked": self.parked,
                "build_logs": self.build_logs, "journals": self.journals, "lane_logs": self.lane_logs,
                "skill_uses": self.skill_uses, "rows": self.rows}

    def __str__(self) -> str:
        return (f"{self.exec_outputs} exec output(s) expired, "
                f"{self.heartbeats} stale heartbeat row(s) removed, "
                f"{self.checkpoints} superseded checkpoint row(s) removed, "
                f"{self.clean_reports} clean report(s) settled, "
                f"{self.parked} untouched item(s) parked, "
                f"{self.build_logs} old build log file(s) removed, "
                f"{self.lane_logs} old lane log(s) removed, "
                f"{self.journals} old runner journal file(s) rewritten, "
                f"{self.skill_uses} path skill use row(s) removed, "
                f"{self.rows} aged row(s) removed")


def drop_path_skill_uses(connection) -> int:
    """Delete each `skill_use` row whose skill holds a `/`: a path, never a skill name (sd:13583)."""
    with transaction(connection):
        return connection.execute("DELETE FROM skill_use WHERE instr(skill, '/') > 0").rowcount


def _cutoff(now: datetime, age: timedelta) -> str:
    return (now - age).astimezone(UTC).isoformat(timespec="seconds")


def _output_files(connection, row) -> list[Path]:
    """The note's log and its receipt, only where the note says they are.

    A path that spells `<db>/executions` is not inside it when `executions`
    is itself a symlink onto somewhere else. The textual comparison passed
    that, and `_unlink` rejects a symlinked *file* but never looked at the
    directory above it, so a replaced `executions` made the prune delete
    through the link. So the component is checked as well as the spelling.

    Only that component. Resolving both sides would not do: a symlinked
    `executions` resolves to the same place from either side and compares
    equal to itself. And a link above it, in the database's own directory,
    is the operator's choice of where the store lives, not a redirection of
    what the prune may delete.
    """
    refuse_hub_only(connection, "the executions prune")
    database = Path(connection.execute("PRAGMA database_list").fetchone()[2])
    executions = database.parent / "executions"
    path = Path(row["output_path"] or "")
    if path.parent != executions or executions.is_symlink() or not LOG_NAME.fullmatch(path.name):
        raise RetentionRefused(f"exec note {row['id']} names output outside the executions directory: {path}")
    return [path, path.with_suffix(".receipt.json")]


def _unlink(path: Path) -> bool:
    try:
        if path.is_symlink() or not path.is_file():
            return False
        os.unlink(path)
    except FileNotFoundError:
        return False
    return True


def expire_exec_outputs(connection, *, now: datetime) -> int:
    """Remove output files older than `EXEC_OUTPUT_AGE`; keep every note.

    The mark is written first and the file removed second: a marked note
    whose file is still on disk is harmless (the next prune removes it), a
    removed file whose note is unmarked would fail the next backup's
    evidence check. An unfinished note is never touched, however old --
    `reconcile` needs its file to decide what happened.
    """
    cutoff = _cutoff(now, EXEC_OUTPUT_AGE)
    rows = connection.execute(
        "SELECT id, body, output_path FROM note WHERE kind='exec' AND ended IS NOT NULL AND ended < ? ORDER BY id",
        (cutoff,)).fetchall()
    stamp = now.astimezone(UTC).isoformat(timespec="seconds")
    files: list[Path] = []
    with transaction(connection):
        for row in rows:
            try:
                value = json.loads(row["body"])
            except ValueError:
                continue
            if not isinstance(value, dict) or value.get("note") != row["id"]:
                continue
            files.extend(_output_files(connection, row))
            if OUTPUT_EXPIRED not in value:
                value[OUTPUT_EXPIRED] = stamp
                connection.execute("UPDATE note SET body=? WHERE id=?", (json.dumps(value, sort_keys=True), row["id"]))
    removed = 0
    for path in files:
        if _unlink(path) and path.suffix == ".log":
            removed += 1
    return removed


def build_log_roots() -> list[Path]:
    """Where build runs keep files: the local root a live run writes, and `sd.bulk_storage_root` when set."""
    from .build_run import local_root

    bulk = pack.machine_value("bulk_storage_root", BULK_PATTERN)
    return [local_root(), *([Path(bulk).expanduser()] if bulk else [])]


def _words(text: str) -> set[str]:
    """The stem of every build file, lane log and shot `text` may cite, case folded; what stands beside a
    name hides none. A shot's page name has no fixed start, so each of its endings counts."""
    text = text.casefold()
    words = {*CITED_RUN.findall(text), *CITED_STEM.findall(text)}
    for lane in CITED_LANE.finditer(text):
        words.update((lane[0], lane[1]))
    for shot in CITED_SHOT.finditer(text):
        start = shot.start()
        while start and shot.start() - start < NAME_CHARS and (text[start - 1].isalnum() or text[start - 1] == "-"):
            start -= 1
            words.add(text[start:shot.end()])
    return words


def _strings(value: object) -> list[str]:
    """Every string a parsed JSON value holds, keys too, as written: its `json.dumps` text escapes a newline
    or a non-ASCII letter into letters that join the word after them. A loop, not a recursion: an entry
    nested past the recursion limit is still read whole."""
    found, pending = [], [value]
    while pending:
        each = pending.pop()
        if isinstance(each, str):
            found.append(each)
        elif isinstance(each, dict):
            pending.extend(each)
            pending.extend(each.values())
        elif isinstance(each, list):
            pending.extend(each)
    return found


def _text(value: object) -> str:
    """A stored body as text: bytes decoded, each byte that is no UTF-8 replaced; nothing for none."""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return "" if value is None else str(value)


def _cited(connection) -> tuple[set[str], list[str]]:
    """Every file stem an open item's note or an open lane entry cites, as `_words` reads it, and each lane entry
    that does not read. A source reads as closed only when it says so: an item `done` or `cancelled`, an
    entry whose status is exactly one of `LANE_CLOSED`; an entry of another shape or status still cites.
    What an unread entry cites is unknown, so the caller deletes nothing while there is one."""
    words: set[str] = set()
    unread: list[str] = []
    for (body,) in connection.execute(
            "SELECT CAST(note.body AS BLOB) FROM note JOIN item ON item.id = note.item "
            "WHERE item.status NOT IN ('done', 'cancelled')"):
        words.update(_words(_text(body)))
    for row in lane_entries(connection):
        if row["body"] is None:  # a row with no body cites nothing
            continue
        try:
            entry = json.loads(row["body"])
        except (TypeError, ValueError, RecursionError):
            unread.append(str(row["key"]))
            continue
        status = entry.get("status") if isinstance(entry, dict) else None
        if not (isinstance(status, str) and status in LANE_CLOSED):
            words.update(_words("\n".join(_strings(entry))))
    return words, unread


def expire_build_logs(connection, roots: Sequence[Path], *, now: datetime) -> tuple[int, list[str]]:
    """Remove build run files older than `BUILD_LOG_AGE` that nothing open cites; the count and each root
    that did not read. A missing root is a volume not mounted: nothing to do there. With a lane entry
    that does not read, nothing is removed and the entry is named: it may cite any of them."""
    from .build_run import _released

    cutoff = (now - BUILD_LOG_AGE).timestamp()
    cited: set[str] | None = None
    removed = 0
    problems: list[str] = []
    if not roots:
        return removed, problems
    for root in roots:
        try:
            if not root.is_dir():
                continue
            for repository in sorted(root.iterdir()):
                folder = repository / "build"
                if repository.is_symlink() or folder.is_symlink() or not folder.is_dir():
                    continue
                for path in sorted(folder.iterdir()):
                    if not BUILD_FILE.fullmatch(path.name):
                        continue
                    try:
                        found = path.lstat()
                    except FileNotFoundError:
                        continue
                    if not stat.S_ISREG(found.st_mode) or found.st_mtime >= cutoff:
                        continue
                    if cited is None:
                        cited, unread = _cited(connection)
                        if unread:
                            return 0, [f"no build log removed: lane entry {', '.join(unread[:5])}"
                                       f"{f' and {len(unread) - 5} more' if len(unread) > 5 else ''} does not read"]
                    if _named(path.name, cited) or not _released(connection, path):
                        continue
                    removed += _unlink(path)
        except OSError as error:
            problems.append(f"build logs under {root} not read: {error}")
    return removed, problems


def lane_log_root(environ: dict[str, str] | None = None) -> Path:
    """The lane root as `sd_lane_base.lane_root` reads it: `$SD_LANE_ROOT`, `sd.lane_root`, else the state default."""
    env = dict(os.environ) if environ is None else environ
    value = env.get("SD_LANE_ROOT") or pack.machine_value("lane_root", BULK_PATTERN, env)
    if value:
        return Path(value).expanduser()
    state = env.get("XDG_STATE_HOME") or os.path.join(env.get("HOME") or os.path.expanduser("~"), ".local/state")
    return Path(state) / "sd" / "lanes"


def _old(path: Path, cutoff: float) -> int | None:
    """The `stat` mode of `path` itself, a symlink not followed, when it was last written before `cutoff`."""
    try:
        found = path.lstat()
    except FileNotFoundError:
        return None
    return found.st_mode if found.st_mtime < cutoff else None


def _regular(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def _named(name: str, cited: set[str]) -> bool:
    """Whether `cited` (`_words`) names the file `name` by its stem before the first dot, case folded: the hub's
    disk folds case, so `ROOT-DARK-1440.PNG` names `root-dark-1440.png` (lane review of build/sd-3758)."""
    return name.casefold().split(".", 1)[0] in cited


def _remove_shots(folder: Path, cited: set[str]) -> bool:
    """Remove a shots folder whose every entry is a PNG file `dashboard.sh shots` names and none `cited`;
    leave one holding anything else, or a cited PNG, whole: a note cites a shot by its file name alone, and
    those repeat across folders (lane review of build/sd-3758). A folder whose rmdir its parent refuses keeps
    its PNGs; a failed rmdir raises, so the caller names it (sd:14399)."""
    files = list(folder.iterdir())
    if any(not SHOT_FILE.fullmatch(file.name) or not _regular(file) or _named(file.name, cited)
           for file in files):
        return False
    if not os.access(folder.parent, os.W_OK | os.X_OK):
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(folder.parent))
    for file in files:
        _unlink(file)
    folder.rmdir()  # a file that arrived meanwhile fails it: named, and the next night takes the folder
    return True


def expire_lane_logs(connection, root: Path | None, *, now: datetime) -> tuple[int, list[str]]:
    """Remove lane logs older than `LANE_LOG_AGE` whose item is closed and that nothing open cites; the count
    and each problem. A missing root is a lane never run here. A log goes only when this database holds its
    item, closed, under a repository whose folder name is the lane folder's (`sd_lane_base.lane_dir`): a lane
    root beside another database, or a test's database, keeps its logs.

    Two phases. The scan lists the old files the lane wrote and takes no lock. Then one write transaction
    reads the citations and the closed items and removes each file before it ends: a note or an item
    status a writer commits after that read waits for the lock, so no file goes on a stale read (lead review
    of build/sd-3758). Inside the lock run only those reads, an `lstat` and the unlinks, for at most
    `LANE_LOCK_SECONDS`; the rest go in the next transaction, after a fresh read. A file that does not go
    is named in the problems, never counted."""
    if root is None:
        return 0, []
    cutoff = (now - LANE_LOG_AGE).timestamp()
    found: list[tuple[str, str, Path, bool]] = []
    try:
        if not root.is_dir():
            return 0, []
        for repository in sorted(root.iterdir()):
            folder = repository / "lane" / "logs"
            if (repository.is_symlink() or (repository / "lane").is_symlink() or folder.is_symlink()
                    or not folder.is_dir()):
                continue
            for path in sorted(folder.iterdir()):
                log, shots = LANE_LOG.fullmatch(path.name), LANE_SHOTS.fullmatch(path.name)
                match = log or shots
                mode = None if match is None else _old(path, cutoff)
                if match is None or mode is None or not (stat.S_ISREG(mode) if log else stat.S_ISDIR(mode)):
                    continue
                found.append((repository.name, match[1], path, bool(log)))
    except OSError as error:
        return 0, [f"lane logs under {root} not read: {error}"]
    if not found:
        return 0, []
    found.reverse()  # popped from the end, in scan order
    removed = 0
    denied: list[str] = []
    while found:
        with transaction(connection):
            cited, unread = _cited(connection)
            if unread:
                return removed, [*_denied(denied, root), f"no lane log removed: lane entry {', '.join(unread[:5])}"
                                 f"{f' and {len(unread) - 5} more' if len(unread) > 5 else ''} does not read"]
            closed = {(Path(str(row[1] or "")).name, str(row[0])) for row in connection.execute(
                "SELECT id, repo FROM item WHERE status IN ('done', 'cancelled')")}
            deadline, taken = time.monotonic() + LANE_LOCK_SECONDS, 0
            while found and (not taken or time.monotonic() < deadline):  # one file at least per lock
                taken += 1
                lane, item, path, is_log = found.pop()
                if (lane, item) not in closed or _named(path.name, cited):
                    continue
                try:
                    mode = _old(path, cutoff)  # again: it may have changed since the scan
                    if mode is None or not (stat.S_ISREG(mode) if is_log else stat.S_ISDIR(mode)):
                        continue
                    removed += _unlink(path) if is_log else _remove_shots(path, cited)
                except OSError as error:
                    denied.append(f"{lane}/{path.name}: {error.strerror or error}"[:DENIED_CHARS])
    return removed, _denied(denied, root)


def _denied(denied: list[str], root: Path) -> list[str]:
    """One problem line for every lane file that did not go, count first: the first `DENIED_NAMED` named
    by lane folder and file name, each cut to `DENIED_CHARS`, then the root; nothing for none. A line per
    file grew past the report's limit and failed the nightly job after its removals committed (lead review
    of build/sd-3758); the basis keeps 200 characters of each line, so the count and first name lead."""
    if not denied:
        return []
    named = f" ({DENIED_NAMED} named and {len(denied) - DENIED_NAMED} more)" if len(denied) > DENIED_NAMED else ""
    return [f"{len(denied)} lane log(s) not removed{named}: {'; '.join(denied[:DENIED_NAMED])} (under {root})"]


def compact_heartbeats(connection, *, now: datetime | None = None) -> int:
    """One `heartbeat` row per key, the newest written, by `id` as `usage.newest_heartbeats` reads it, never the
    greatest stamp, which a clock ahead gives an older row (lane review at f269a2b8c); with `now`, no stale session
    row.

    And a second where they differ: the newest real tick (`reporting.REAL_TICK`), the row a job's health reads
    when the newest written carries a stamp rejected as future (sd:10410). Kept alone, that row became health.
    """
    with transaction(connection):
        cursor = connection.execute(
            "DELETE FROM state WHERE kind='heartbeat' AND id NOT IN ("
            "  SELECT id FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY key ORDER BY id DESC) AS rank"
            "                  FROM state WHERE kind='heartbeat') WHERE rank = 1)"
            " AND id NOT IN ("
            "  SELECT id FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY key ORDER BY"
            "                         json_extract(body, '$.ended') DESC, id DESC) AS rank"
            f"                  FROM state WHERE kind='heartbeat' AND {reporting.REAL_TICK}) WHERE rank = 1)")
    stale = sessions.expire(connection, now=now.astimezone(UTC).isoformat(timespec="seconds")) if now else 0
    return cursor.rowcount + stale


def _prefixed(prefixes: tuple[str, ...]) -> tuple[str, list]:
    """A predicate true for a key that starts with one of `prefixes`, and its parameters.

    `substr`, not `LIKE`: `LIKE` folds case and reads `_` as a wildcard.
    """
    return (" OR ".join("substr(key, 1, ?) = ?" for _ in prefixes),
            [value for prefix in prefixes for value in (len(prefix), prefix)])


def checkpoint_victims(connection, *, now: datetime) -> list[int]:
    """The checkpoint rows the three rules drop, by id, oldest first.

    Newest is the highest id, the row `ship.read` takes, so the revision a
    `ship.save` compares against is never one of them, but for a
    `STALE_CHECKPOINTS` key a month idle or a `GATE_CHECKPOINTS` key a day
    idle: a save racing that delete finds its revision gone and refuses.
    The age is the key's newest timestamp; a `ROW_AGED_CHECKPOINTS` row's
    is its own.
    """
    return [row[0] for row in _victims(connection, now=now)]


def _victims(connection, *, now: datetime) -> list[tuple]:
    """Each `checkpoint_victims` row as (id, key's first id, key's newest id, timestamp, resolved_at), from one read.

    This read takes `resolved_at` from every checkpoint row, and that
    column sits after `body`, so it walks each body's overflow pages: run
    it outside the write lock. `_still_due` re-checks the bounds under it.
    """
    newest, newest_args = _prefixed(NEWEST_ONLY_CHECKPOINTS)
    queue, queue_args = f"key IN ({', '.join('?' for _ in NEWEST_AND_RESOLVED_CHECKPOINTS)})", [
        *NEWEST_AND_RESOLVED_CHECKPOINTS]
    lane, lane_args = _prefixed(FIRST_AND_NEWEST_CHECKPOINTS)
    stale, stale_args = _prefixed(STALE_CHECKPOINTS)
    gate, gate_args = _prefixed(GATE_CHECKPOINTS)
    aged, aged_args = _prefixed(ROW_AGED_CHECKPOINTS)
    # A `ship:` row goes once merged and owing no close, or unmerged with no pull request opened or asked for
    # (sd:12283): idle is not finished while a pull request may exist (review of sd:8879). `_delivered` then
    # asks for its item, and keeps a review pass until that item is done (`_unsent`, sd:15852).
    unsent = ", ".join("?" for _ in UNSENT_PHASES)
    opened = " AND ".join([*(f"json_type(row.body, '$.{key}') IS NULL" for key in OPENED_KEYS),
                           *(f"json_type(row.body, '$.{key}') IS NOT 'true'" for key in DIRECTION_KEYS)])
    held = ("substr(ranked.key, 1, 5) = 'ship:' AND NOT EXISTS (SELECT 1 FROM state AS row"
            " WHERE row.id = ranked.id AND json_valid(row.body) AND (json_extract(row.body, '$.phase') = 'merged'"
            " AND (json_extract(row.body, '$.closing_owed') IS NULL"
            f" OR json_extract(row.body, '$.closing_paid') IS NOT NULL)"
            f" OR json_extract(row.body, '$.phase') IN ({unsent}) AND {opened}))")
    sql = (
        "SELECT id, first, last, timestamp, resolved_at FROM (SELECT id, key, rule, timestamp, resolved_at,"
        "  ROW_NUMBER() OVER (PARTITION BY key ORDER BY id DESC) AS rank,"
        "  MIN(id) OVER (PARTITION BY key) AS first, MAX(id) OVER (PARTITION BY key) AS last,"
        "  MAX(timestamp) OVER (PARTITION BY key) AS newest,"
        "  MAX(CASE WHEN resolved_at IS NOT NULL THEN id END) OVER (PARTITION BY key) AS resolved"
        f" FROM (SELECT id, key, timestamp, resolved_at, CASE WHEN {newest} THEN 1 WHEN {queue} THEN 2"
        f"  WHEN {lane} THEN 3 END AS rule FROM state WHERE kind='checkpoint') WHERE rule IS NOT NULL) AS ranked"
        f" WHERE (rank > 1 AND ((rule = 1 AND (newest < ? OR (newest < ? AND ({gate})) OR (timestamp < ? AND ({aged}))"
        "   OR (newest < ? AND substr(key, 1, 5) = 'ship:')))"
        "  OR (rule = 2 AND id IS NOT resolved) OR (rule = 3 AND newest < ? AND id != first)))"
        f" OR (rank = 1 AND rule = 1 AND ((newest < ? AND ({stale})) OR (newest < ? AND ({gate})))"
        f"  AND NOT ({held})) ORDER BY id")
    idle, brief = _cutoff(now, CHECKPOINT_IDLE_AGE), _cutoff(now, GATE_KEY_AGE)
    rows = [tuple(row) for row in connection.execute(sql, (
        *newest_args, *queue_args, *lane_args,
        idle, brief, *gate_args, idle, *aged_args, _cutoff(now, SHIP_IDLE_AGE), _cutoff(now, LANE_IDLE_AGE),
        _cutoff(now, STALE_KEY_AGE), *stale_args, brief, *gate_args, *UNSENT_PHASES))]
    # A newest row here is a stale key's; a ship receipt's goes only once each item it closes is done.
    return [row for row in rows if row[0] != row[2] or _delivered(connection, row[0])]


def _unsent(body: dict, *, passed: bool = False) -> bool:
    """Whether a ship receipt's body is before any pull request and any review pass: an `UNSENT_PHASES` phase,
    no `OPENED_KEYS` field at all (one present, even null, keeps the receipt, as `json_type` reads it in
    `_victims`'s SQL), no `DIRECTION_KEYS` flag true, and no entry in a `HISTORY_KEYS` list. With `passed`, a
    review pass is allowed: the predicate that SQL spells."""
    return (body.get("phase") in UNSENT_PHASES and not any(key in body for key in OPENED_KEYS)
            and (passed or not any(isinstance(body.get(key), list) and body[key] for key in HISTORY_KEYS))
            and not any(body.get(key) is True for key in DIRECTION_KEYS))


def item_open(connection, item: object) -> bool:
    """Whether `item` names a row not yet `done`: a receipt with no pull request keeps the inputs a retried
    prepare reads while it is (lead review, round 4; `sd-ship reconcile`, review of build/sd-3369)."""
    return type(item) is int and connection.execute(
        "SELECT 1 FROM item WHERE id = ? AND status != 'done'", (item,)).fetchone() is not None


def _delivered(connection, ident: int) -> bool:
    """Whether newest row `ident` may go: not a ship receipt, or each item its merge closes is `done`.

    `sd-ship` saves `merged` before it records delivery or closes the
    co-delivered items (review of sd:8879), so a delivery error or a
    landed-tree hold leaves a merged receipt reconcile still needs. Those
    items are its `item` when it delivers, and its `closing` items, the
    published set or, while a prepare publishes, its pending one. A title
    names none (clean break 2, sd:12176). An item with no row keeps the
    receipt: nothing says it was delivered.
    """
    row = connection.execute("SELECT key, body FROM state WHERE id = ?", (ident,)).fetchone()
    if row is None or not str(row["key"]).startswith("ship:"):
        return True
    try:
        body = json.loads(row["body"])
        if _unsent(body):
            # No pull request, so it closed nothing (sd:12283); but it holds the inputs a retried prepare reads
            # (title, body, delivery, Copilot choice), so it waits for its item to be done (lead review, round 4).
            return not item_open(connection, body.get("item"))
        if _unsent(body, passed=True):
            # Its passes count against the review cap of a prepare that resumes (lane review of build/sd-3042);
            # none resumes for an item that is done. No such row, or no item named, keeps it (sd:15852).
            return type(body.get("item")) is int and connection.execute(
                "SELECT 1 FROM item WHERE id = ? AND status = 'done'", (body["item"],)).fetchone() is not None
        named = [number for closing in (body.get("closing"), (body.get("pending") or {}).get("closing"))
                 if isinstance(closing, dict) for number in closing["items"]]
        items = {*([body["item"]] if body.get("deliver") else []), *named}
        if not all(type(item) is int for item in items):
            return False
    except (TypeError, ValueError, KeyError, AttributeError):
        return False
    if not items:
        return True
    marks = ",".join("?" * len(items))
    found = connection.execute(f"SELECT COUNT(*) FROM item WHERE status = 'done' AND id IN ({marks})",
                               sorted(items)).fetchone()[0]
    return found == len(items)


def _still_due(connection, chunk: list[int]):
    """Rows `chunk` as (id, timestamp, resolved_at, key's first id, key's newest id), read under the lock.

    Each row is a rowid lookup and each bound an index-only read of
    `state_by_kind_key`, so no row outside `chunk` is read from the table.
    `resolved_at` is read for the chunk's rows only, whose overflow pages
    the delete frees anyway.
    """
    bound = "(SELECT {}(id) FROM state AS other WHERE other.kind = 'checkpoint' AND other.key = row.key)"
    return connection.execute(
        f"SELECT id, timestamp, resolved_at, {bound.format('MIN')} AS first, {bound.format('MAX')} AS last"
        f" FROM state AS row WHERE id IN ({','.join('?' * len(chunk))})", chunk)


def _chunks(values: list, size: int | None = None):
    size = size or CHUNK  # read at the call, so a test's patched CHUNK reaches it
    for start in range(0, len(values), size):
        yield values[start:start + size]


def compact_checkpoints(connection, *, now: datetime) -> int:
    """Delete each `checkpoint_victims` row outright; return how many went.

    The victims are read before the write lock, since that read walks
    every checkpoint body. The delete is one transaction that re-checks
    each victim by `_still_due`: a key written or cut since that read, or
    a row resolved since, keeps its rows. A newest row asks `_delivered`
    again there too: an item reopened since that read keeps its receipt.
    """
    victims = {row[0]: row[1:] for row in _victims(connection, now=now)}
    if not victims:
        return 0
    deleted = 0
    with transaction(connection):
        # Every bound is read before the first delete: a delete moves its key's MIN(id) (pack sd:8665).
        same = [row["id"] for chunk in _chunks(sorted(victims)) for row in _still_due(connection, chunk)
                if (row["first"], row["last"], row["timestamp"], row["resolved_at"]) == victims[row["id"]]
                and (row["id"] != row["last"] or _delivered(connection, row["id"]))]
        for chunk in _chunks(same):
            deleted += connection.execute(
                f"DELETE FROM state WHERE id IN ({','.join('?' * len(chunk))})", chunk).rowcount
    return deleted


def _key_range(prefix: str) -> tuple[str, str]:
    """The bounds of the keys that start with `prefix`, which ends in `:`: `;` sorts right after `:`, so the
    range is exact and reads the `state_by_kind_key` index."""
    return prefix, prefix[:-1] + ";"


def _lane_closed(entry: object) -> bool:
    """Whether a lane entry's newest body is closed for good: merged or cancelled (`LANE_CLOSED`), no delivery
    owed, no release owed or under way, and no post-merge pass owed, claimed or unsettled
    (`sd_lane_land.owes_post_merge`, `unsettled`). Age proves no work finished (ruling #137011)."""
    if not isinstance(entry, dict) or entry.get("status") not in LANE_CLOSED or entry.get("delivery_pending"):
        return False
    mark = entry.get("post_merge")
    if mark == LANE_OWED or (isinstance(mark, dict) and ("token" in mark or "settle" in mark)):
        return False
    release = entry.get("release")
    if isinstance(release, dict):
        return release.get("step") in LANE_DONE_RELEASE
    return release != LANE_OWED


def _closed_lanes(connection, cutoff: str) -> list[str]:
    """The lane keys that go: closed, idle since `cutoff`, every item they deliver done or cancelled, no
    kept entry delivering one of those items (sd:13584 class pass), and not their repository's newest.

    Readers walk an item's entries together (`build_base`'s hold walk reads a member's failed entry against
    its lead's merges), so an item's entries go all at once or not at all. A body that does not read, or an
    item with no row, keeps every entry that names it. `metrics_screen.person_merged` reads the repositories
    the lane serves from the entries, each `repository` without case, so the entry written last for each
    stays at any age: without one, that repository's manual merges leave the share. By row id, not by
    stamp: a skewed clock orders nothing here. Read under the caller's write lock.
    """
    from .reads import lane_carried

    rows = connection.execute(
        "SELECT newest.key, newest.timestamp, newest.body FROM state AS newest WHERE newest.id IN ("
        " SELECT MAX(id) FROM state WHERE kind = 'checkpoint' AND key >= ? AND key < ? GROUP BY key)"
        " ORDER BY newest.id", _key_range(FIRST_AND_NEWEST_CHECKPOINTS[0])).fetchall()
    ended = {row[0] for row in connection.execute("SELECT id FROM item WHERE status IN ('done', 'cancelled')")}
    names: dict[str, set] = {}
    candidates: set[str] = set()
    kept: set = set()
    serving: dict[str, str] = {}  # each repository's entry written last: rows come oldest first
    for key, stamp, body in rows:
        try:
            entry = json.loads(body)
        except (TypeError, ValueError, RecursionError):
            entry = None
        if isinstance(entry, dict) and isinstance(entry.get("repository"), str):
            serving[entry["repository"].lower()] = key
        try:
            named = {item for item in lane_carried(entry) if item is not None} if isinstance(entry, dict) else None
        except TypeError:  # a `closes` or `slices` that is not a list
            named = None
        if named is None:
            continue  # names nothing readable: it keeps nothing and goes nowhere
        names[key] = named
        if str(stamp) < cutoff and _lane_closed(entry) and named <= ended:
            candidates.add(key)
        else:
            kept |= named
    for key in candidates.intersection(serving.values()):
        candidates.discard(key)
        kept |= names[key]
    # A kept entry keeps every entry naming one of its items, and those keep theirs in turn.
    changed = True
    while changed:
        changed = False
        for key in sorted(candidates):
            if names[key] & kept:
                candidates.discard(key)
                kept |= names[key]
                changed = True
    return sorted(candidates)


def drop_closed_keys(connection, *, now: datetime) -> int:
    """Delete each closed `CLOSED_CHECKPOINTS` key idle `CLOSED_KEY_AGE`, every `RETIRED_CHECKPOINTS` row, and
    each old, successful `OBSERVE_HEARTBEAT` key whose contribution key is gone; how many rows went.

    One transaction, each rule one statement that reads the newest row and deletes under the write lock, so a
    key written since is seen and kept. A newest body that is not JSON keeps its key: `CASE` evaluates the
    predicate only on valid JSON, where `AND` may evaluate both sides.
    """
    cutoff = _cutoff(now, CLOSED_KEY_AGE)
    deleted = 0
    with transaction(connection):
        for prefix, closed in CLOSED_CHECKPOINTS:
            deleted += connection.execute(
                "DELETE FROM state WHERE kind = 'checkpoint' AND key IN (SELECT newest.key FROM state AS newest"
                " WHERE newest.id IN (SELECT MAX(id) FROM state WHERE kind = 'checkpoint' AND key >= ? AND key < ?"
                "  GROUP BY key)"
                f" AND newest.timestamp < ? AND CASE WHEN json_valid(newest.body) THEN ({closed}) ELSE 0 END)",
                (*_key_range(prefix), cutoff)).rowcount
        for chunk in _chunks(_closed_lanes(connection, _cutoff(now, LANE_KEY_AGE))):
            deleted += connection.execute(
                f"DELETE FROM state WHERE kind = 'checkpoint' AND key IN ({','.join('?' * len(chunk))})",
                chunk).rowcount
        for prefix in RETIRED_CHECKPOINTS:
            deleted += connection.execute(
                "DELETE FROM state WHERE kind = 'checkpoint' AND key >= ? AND key < ?", _key_range(prefix)).rowcount
        # A heartbeat whose key still has a checkpoint stays at any age: with no observation and no heartbeat
        # `contribution_sync` reads the key as never tried. A failed one stays with no checkpoint too: a key that
        # never completed a read has none, and `contributions._freshness` shows its reason (sd:14902).
        deleted += connection.execute(
            "DELETE FROM state WHERE kind = 'heartbeat' AND key IN (SELECT beat.key FROM state AS beat"
            " WHERE beat.kind = 'heartbeat' AND beat.key >= ? AND beat.key < ? GROUP BY beat.key"
            " HAVING MAX(beat.timestamp) < ?"
            " AND MIN(CASE WHEN json_valid(beat.body) THEN json_extract(beat.body, '$.ok') ELSE 0 END) = 1"
            " AND NOT EXISTS (SELECT 1 FROM state AS kept"
            "  WHERE kept.kind = 'checkpoint' AND kept.key = 'contribution:' || substr(beat.key, ?)))",
            (*_key_range(OBSERVE_HEARTBEAT), cutoff, len(OBSERVE_HEARTBEAT) + 1)).rowcount
    return deleted


def age_rows(connection, *, now: datetime) -> dict[str, int]:
    """Delete the table rows past `ROW_AGE`; how many went, by table (sd:13584).

    `judgment`: by `timestamp`, but for the ancestors of a kept row, which its `parent` key names.
    `request_outcome`: by `committed_at`, past `OUTCOME_AGE`; a client asks for an outcome for a minute
    (`remote.OUTCOME_BOUND`).
    `shadow`: a closed or merged row the sync has not seen since, unless any item names its url, a task-ref
    item names its issue (Tasks' `shadow_people`), a contribution key names its url (`_shadow_facts`), a
    contribution's title, branch or text names its Jira key (`_with_shadow`, `_named_jira`), or it is filed by the operator (`reason` or `filed`: `repos` and `filed_view` read those); one the sync still sees would come back.
    `runner_run`: released, with its released lease, once every run of its build was released that long ago
    and the build is `done` with no member left to retry: a later run, and Retry, read the earlier ones; and only
    once every item the bundle built is done (Fix, Drop, the claim check), never an item's newest design run. An
    unreleased lease keeps its run, as does one whose retained clone or stray journal entry `removal` I6 and P4
    still refuse, or cannot check. A `build`-scope run stays (`reads.review_costs`, Metrics' all-time reviews),
    as does one a cost row cites (`cost.pass`) or whose stem an open note or lane entry cites (`_cited`, the
    build logs `expire_build_logs` keeps); a lane entry that does not read keeps every run. A labelled `judgment` row and its pair stay too. The build, its cost and its item
    stay, and the run's journal file stays: the backup checks a file for each row, not a row for each file.
    One transaction: a stop leaves every table as it was, and the next night takes them.
    """
    cutoff = _cutoff(now, ROW_AGE)
    # A run goes only when its build is `done` and no member of it waits to be retried: `build_queue.retry` reads
    # a blocked or cancelled lead's latest run, and a bundle drop's new lead the ended run its note names, whose
    # builds the drop cancelled (sd:13584 class pass).
    old_run = ("SELECT run.* FROM runner_run AS run JOIN build AS lead ON lead.id = run.build"
               " WHERE run.released_at IS NOT NULL AND run.released_at < ? AND lead.status = 'done'"
               # `reads.review_costs` reads every `build`-scope run, all time; cost rows name their run.
               " AND lead.scope != 'build' AND NOT EXISTS (SELECT 1 FROM cost WHERE cost.pass = run.id)"
               " AND NOT EXISTS (SELECT 1 FROM build AS member WHERE member.parent = lead.id AND member.status != 'done')"
               " AND NOT EXISTS (SELECT 1 FROM runner_run AS other WHERE other.build = run.build"
               "  AND (other.released_at IS NULL OR other.released_at >= ?))"
               # Fix, Drop and the claim check read a bundle's latest run while an item in it is open (ruling
               # #134761); every item done, none does, and a reopened one builds as one never built.
               # ponytail: an item reopened with a kept older bundle reads that one as its last
               # (`_last_builds`); whole-history-per-item pruning if that is ever seen.
               " AND NOT EXISTS (SELECT 1 FROM build AS rider JOIN item AS work ON work.id = rider.item"
               "  WHERE (rider.id = lead.id OR rider.parent = lead.id) AND work.status != 'done')"
               # `draft.design` reads the repository of each item's newest design run. NOT EXISTS, not NOT IN:
               # a draft with no run yet put a NULL in the list, and `NOT IN` a NULL kept every run.
               " AND NOT EXISTS (SELECT 1 FROM build AS drafted WHERE drafted.id = run.build"
               "  AND drafted.scope = 'draft'"
               "  AND drafted.id = (SELECT max(id) FROM build WHERE item = drafted.item AND scope = 'draft')"
               "  AND run.run = (SELECT max(run) FROM runner_run WHERE build = drafted.id))")
    # An item names a shadow row by `external_id` or its contribution url; readers match it lowered, less a
    # trailing slash (`contributions._shadow_times`), so the keep set is spelled the same way, for any status.
    named = ("SELECT lower(rtrim(value, '/')) FROM (SELECT external_id AS value FROM item"
             " UNION ALL SELECT json_extract(fields, '$.contribution.pull_url') FROM item WHERE json_valid(fields)"
             " UNION ALL SELECT json_extract(fields, '$.contribution.issue_url') FROM item WHERE json_valid(fields))"
             " WHERE value IS NOT NULL")
    with transaction(connection):
        cited, unread = _cited(connection)
        linked = json.dumps(_named_jira(connection))
        aged = [] if unread else [dict(row) for row in connection.execute(old_run, (cutoff, cutoff))
                                  if str(row["id"]).casefold() not in cited]
        # `removal` I6 and P4 read a run's retained clone and journal on disk before an item or repository goes;
        # a run they would refuse stays, so its clone is not hidden from them (sd:13584 blocker 1).
        # Only with a run to check: `_run_refusals` reads the store's file, which a remote connection refuses.
        held = {refusal["key"] for refusal in removal._run_refusals(connection, "I6", aged, [])} if aged else set()
        runs = [run["id"] for run in aged if run["id"] not in held]
        return {
            "judgment": connection.execute(
                # The CTE sits in the subquery: Python's `rowcount` reads -1 for a statement opening with WITH.
                # A labelled row is the operator's answer (`override`), and `compare` reads it on its pair's jev
                # row: both stay, with their ancestors.
                "DELETE FROM judgment WHERE timestamp < ? AND id NOT IN (WITH RECURSIVE kept(id) AS ("
                " SELECT parent FROM judgment WHERE (timestamp >= ? OR override IS NOT NULL"
                "  OR pair IN (SELECT pair FROM judgment WHERE override IS NOT NULL AND pair IS NOT NULL))"
                "  AND parent IS NOT NULL"
                " UNION SELECT judgment.parent FROM judgment JOIN kept ON judgment.id = kept.id"
                "  WHERE judgment.parent IS NOT NULL) SELECT id FROM kept)"
                " AND override IS NULL"
                " AND (pair IS NULL OR pair NOT IN (SELECT pair FROM judgment WHERE override IS NOT NULL"
                "  AND pair IS NOT NULL))",
                (cutoff, cutoff)).rowcount,
            "request_outcome": connection.execute(
                "DELETE FROM request_outcome WHERE committed_at < ?", (_cutoff(now, OUTCOME_AGE),)).rowcount,
            "shadow": connection.execute(
                "DELETE FROM shadow WHERE state IN ('closed', 'merged') AND last_seen < ?"
                f" AND lower(rtrim(url, '/')) NOT IN ({named}) AND reason IS NOT 'filed' AND filed IS NOT 1"
                " AND NOT EXISTS (SELECT 1 FROM state WHERE kind = 'checkpoint' AND key IN ("
                "  'contribution:github:' || lower(rtrim(shadow.url, '/')),"
                "  'contribution:issue:' || lower(rtrim(shadow.url, '/'))))"
                # `issue_filing.ref_of`: `github:owner/repo#N` by repository and number, `jira:KEY-N` by the
                # url's `/browse/KEY-N`, matched whole.
                # `contributions._with_shadow`: a Jira row a contribution's title or branch names.
                " AND id NOT IN (SELECT value FROM json_each(?))"
                " AND NOT EXISTS (SELECT 1 FROM item WHERE item.source = 'task-ref' AND (("
                "  shadow.tracker = 'github' AND lower(item.external_id)"
                "   = 'github:' || lower(shadow.repo) || '#' || shadow.number)"
                "  OR (shadow.tracker = 'jira' AND substr(item.external_id, 1, 5) = 'jira:'"
                "   AND substr(rtrim(shadow.url, '/'), -(length(item.external_id) + 3))"
                "    = '/browse/' || substr(item.external_id, 6))))",
                (cutoff, linked)).rowcount,
            "runner_lease": sum(connection.execute(
                f"DELETE FROM runner_lease WHERE released_at IS NOT NULL AND run IN ({','.join('?' * len(chunk))})",
                chunk).rowcount for chunk in _chunks(runs)),
            "runner_run": sum(connection.execute(
                f"DELETE FROM runner_run WHERE id IN ({','.join('?' * len(chunk))})"
                " AND NOT EXISTS (SELECT 1 FROM runner_lease WHERE runner_lease.run = runner_run.id)",
                chunk).rowcount for chunk in _chunks(runs)),
        }


def _named_jira(connection) -> list[int]:
    """The ids of the Jira shadow rows a contribution still names (sd:13584 blocker, ruling #139799).

    `contributions._with_shadow` links the Jira rows whose key a contribution's titles or branches name, by
    `shadow_sync.jira_keys`: a pull's shadow title, branch and text keys, an item's title and `local_branch`, a
    contribution key's observed title. Every such text is read here, the item's fields and the newest body
    of each contribution key whole, so a key in any of them keeps its row; the key is the url's last
    `/browse/` segment, as `shadow_sync.jira_rows` reads it. The JSON columns are read decoded, as the
    reader sees them: their stored text escapes `—` as `\\u2014`, whose last digit hides the key after it.
    """
    low, high = _key_range("contribution:")
    texts = [text for query, args in (
        ("SELECT title, branch, body_keys FROM shadow WHERE tracker != 'jira'", ()),
        ("SELECT title, fields FROM item", ()),
        ("SELECT body FROM state WHERE id IN (SELECT max(id) FROM state WHERE kind = 'checkpoint'"
         " AND key >= ? AND key < ? GROUP BY key)", (low, high)))
        for row in connection.execute(query, args) for value in row for text in _decoded(value)]
    named = {*shadow_sync.jira_keys(*texts), *shadow_sync.text_keys(*texts)}
    return [ident for ident, url in connection.execute("SELECT id, url FROM shadow WHERE tracker = 'jira'")
            if isinstance(url, str) and url.rsplit("/browse/", 1)[-1] in named]


def _decoded(value: object) -> list[str]:
    """Every string a column's JSON text holds, decoded; a text that is not JSON, as written."""
    if not isinstance(value, str):
        return []
    try:
        return [value, *_strings(json.loads(value))]
    except (ValueError, RecursionError):
        return [value]


@dataclass(frozen=True)
class Vacuumed:
    """The database's logical size, `page_count * page_size`, before and after, and its WAL file after."""

    before: int
    after: int
    ran: bool
    #: The WAL checkpoint finished: False while a reader still held an older snapshot.
    checkpointed: bool = True
    wal: int = 0
    why: str = ""

    def __str__(self) -> str:
        done = f"vacuumed {self.before} bytes to {self.after} bytes" if self.ran else f"vacuum not run: {self.why}"
        if not self.checkpointed:
            done += f"; a reader held the WAL at {self.wal} bytes, so the next night checkpoints it"
        return done


def _size(connection) -> tuple[int, int]:
    """The database's logical bytes and its free bytes."""
    refuse_hub_only(connection, "the vacuum")
    page = connection.execute("PRAGMA page_size").fetchone()[0]
    return (connection.execute("PRAGMA page_count").fetchone()[0] * page,
            connection.execute("PRAGMA freelist_count").fetchone()[0] * page)


def _wal(connection) -> int:
    """The bytes of the database's WAL file; 0 when it has none."""
    refuse_hub_only(connection, "the vacuum")
    path = next((row[2] for row in connection.execute("PRAGMA database_list") if row[1] == "main"), "")
    try:
        return os.stat(f"{path}-wal").st_size if path else 0
    except FileNotFoundError:
        return 0


def vacuum(connection, *, threshold: int = VACUUM_FREE_BYTES, busy_ms: int = VACUUM_BUSY_MS) -> Vacuumed:
    """VACUUM once `threshold` bytes of pages are free, waiting `busy_ms` for another writer's transaction.

    It reads the free pages, not what tonight's prune freed, so a VACUUM a
    held lock stopped runs the next night. VACUUM is all or nothing: a lock
    it never got changed nothing, and `sqlite3.OperationalError` says so to
    the caller. The WAL is then checkpointed and truncated, with the
    connection's own `busy_timeout`, since a waiting checkpoint holds off
    every writer; a reader on an older snapshot leaves it, and a WAL file
    still past `threshold` the next night is checkpointed then. A fault in
    that checkpoint or the size read after it raises `VacuumStageFailed`,
    which names the stage: the VACUUM itself did run.
    """
    refuse_hub_only(connection, "the vacuum")
    if connection.in_transaction:
        raise RetentionRefused("VACUUM cannot run inside a transaction")
    before, free = _size(connection)
    ran, wal = free >= threshold, _wal(connection)
    why = "" if ran else f"{free} free bytes, under the {threshold} that start one"
    if not ran and wal < threshold:
        return Vacuumed(before=before, after=before, ran=False, wal=wal, why=why)
    if ran:
        held = connection.execute("PRAGMA busy_timeout").fetchone()[0]
        connection.execute(f"PRAGMA busy_timeout = {int(busy_ms)}")
        try:
            connection.execute("VACUUM")
        finally:
            connection.execute(f"PRAGMA busy_timeout = {int(held)}")
    else:
        why += f"; the WAL held {wal} bytes, so it was checkpointed"
    stage = "WAL checkpoint"
    try:
        busy = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        stage = "size read"
        after, wal = _size(connection)[0], _wal(connection)
    except (sqlite3.Error, OSError) as error:
        done = "the VACUUM ran" if ran else f"the VACUUM was not due ({why})"
        raise VacuumStageFailed(f"{done}, then the {stage} failed: {type(error).__name__}: {error}") from error
    return Vacuumed(before=before, after=after, ran=ran, checkpointed=not busy, wal=wal, why=why)


def settle_clean_reports(connection, *, now: datetime) -> int:
    """Move a clean run report nobody acknowledged to `done` after seven days.

    A clean report is `kind='report'` with `fields.attention` false and no
    *open* followup on it, so `reporting.acknowledge` -- the operator's
    verb -- is the only thing that ever moved one, and the operator has
    nothing left to review on it. A resolved followup does not hold the row:
    it was reviewed, and the review is what `resolved_at` records. An
    attention report, or any report with an open followup, is never touched
    however old: those wait for a person.
    The write is the same `transition` `acknowledge` makes, so the history
    reads `planning -> done by retention` and the row itself stays.

    The candidate read sits inside the transaction, which is `BEGIN
    IMMEDIATE`: a followup landing between the read and the write would
    otherwise be settled over, so the read takes the write lock first and a
    followup either arrives before it and is seen, or waits behind the sweep.
    `json_extract` answers NULL for a row with no `attention` key, and NULL
    `= 0` is not true: a report that never said it was clean is not settled.
    A report whose `fields` is not valid JSON is not settled either, and the
    prune report names it.

    The rule is `reporting.clean_candidates`, which the bulk acknowledge
    starts from too, so the two read one predicate.
    """
    cutoff = _cutoff(now, CLEAN_REPORT_AGE)
    with transaction(connection):
        rows = reporting.clean_candidates(connection, before=cutoff)
        for row in rows:
            transition(connection, row, "done", who=RETENTION)
    return len(rows)


#: An item's last touch: its own `updated_at` or its newest note, whichever is later. A row in a
#: Documents view is not work that went stale (pack sd:6262), so it is never parked. An item with an open
#: question or action waits on someone, and Decisions and Followups (`reads.open_notes`) skip parked items, so it
#: is never parked either (sd:11319). Nor is a planning item with a done draft: Decide's Drafts group
#: (`draft.drafted`) lists it for the operator, parked or not.
_UNTOUCHED = """
SELECT id FROM item
 WHERE status NOT IN ('done', 'parked') AND piece IS NULL AND due IS NULL AND recurrence IS NULL
   AND NOT EXISTS (SELECT 1 FROM note AS asked
                    WHERE asked.item = item.id AND asked.kind IN ('question', 'action') AND asked.resolved_at IS NULL)
   AND NOT (status = 'planning' AND EXISTS (SELECT 1 FROM build AS drafted
             WHERE drafted.item = item.id AND drafted.scope = 'draft' AND drafted.status = 'done'))
   AND max(updated_at, coalesce((SELECT max(timestamp) FROM note WHERE note.item = item.id), '')) < ?
   AND """ + NOT_A_DOCUMENT + """ AND {rule}
 ORDER BY id
"""

#: Each park rule: its age, its extra predicate and its note, P4 first.
_PARK_RULES = (
    (P4_PARK_AGE, "priority = 4", "Parked: P4 untouched for {days} days"),
    (PLANNING_PARK_AGE,
     "status = 'planning' AND kind NOT IN ('report', 'followup')",
     "Parked: stale: untouched {days} days"),
)


def park_untouched(connection, *, now: datetime) -> list[int]:
    """Park every open item a `_PARK_RULES` rule finds untouched; return their ids.

    Touched means the item row changed (`updated_at`) or a note landed on it.
    An item with a due date or a recurrence is waiting on its date, not
    stale, so it is never parked: parking would hide it from Today. The
    rules run in order in one transaction, so an item both find is parked
    once, by the first, with its note. The reads sit inside the `BEGIN
    IMMEDIATE` transaction, as in `settle_clean_reports`, so a note landing
    mid-sweep is seen or waits.
    """
    ids: list[int] = []
    with transaction(connection):
        for age, rule, note in _PARK_RULES:
            found = [row[0] for row in connection.execute(_UNTOUCHED.format(rule=rule), (_cutoff(now, age),))]
            for item in found:
                # One row whose fields do not read is left for a person, not the whole night's sweep (lead review).
                try:
                    park(connection, item, who=RETENTION)
                except TransitionRefused:
                    continue
                add_note(connection, item, "comment", note.format(days=age.days), session=RETENTION)
                ids.append(item)
    return ids


def _unreadable(refs: list[str], limit: int) -> str:
    """The unreadable reports, each named as `item_ref` names it (sd:5124), the first `limit` of them."""
    named = ", ".join(refs[:limit])
    more = f" and {len(refs) - limit} more" if len(refs) > limit else ""
    return f"{len(refs)} report(s) in planning have unreadable fields: {named}{more}"


def prune(connection, backup: Snapshot, *, now: datetime | None = None,
          build_roots: Sequence[Path] = (), lane_root: Path | None = None) -> Pruned:
    """Run the retention table against this database, after `backup` passed; `build_roots` are where build
    logs age out (`build_log_roots`) and `lane_root` where lane logs do (`lane_log_root`), none unless the
    caller names them."""
    refuse_hub_only(connection, "the retention prune")
    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        raise RetentionRefused("the prune needs an aware time; a naive one read as UTC is wrong by the offset")
    if not isinstance(backup, Snapshot) or not passed(connection, backup):
        raise RetentionRefused(
            "the prune refuses to run: the night's backup did not pass, or is not this database's; nothing was removed")
    # The report is the last write and `ingest` refuses a second one for the
    # same run id with different evidence -- so without this the second prune
    # against one snapshot expired outputs, compacted heartbeats and settled
    # reports in three committed transactions, and only then failed. Each of
    # those is irreversible and none of them is the report the operator reads.
    # One backup is one prune, so the identity is checked while nothing has
    # been removed rather than after.
    if connection.execute(
            "SELECT 1 FROM item WHERE source = 'cron-report' AND external_id = ?",
            (f"{JOB}:{backup.run_id}",)).fetchone():
        raise RetentionRefused(
            f"the prune refuses to run: backup {backup.directory.name} ({backup.run_id}) already has its "
            f"prune report; one backup is one prune, and nothing was removed")
    stamp = now.astimezone(UTC).isoformat(timespec="seconds")
    exec_outputs = expire_exec_outputs(connection, now=now)
    heartbeats = compact_heartbeats(connection, now=now)
    checkpoints = compact_checkpoints(connection, now=now) + drop_closed_keys(connection, now=now)
    clean_reports = settle_clean_reports(connection, now=now)
    parked = park_untouched(connection, now=now)
    build_logs, unread = expire_build_logs(connection, build_roots, now=now)
    lane_logs, lane_problems = expire_lane_logs(connection, lane_root, now=now)
    unread = [*unread, *lane_problems]
    journals = runner_journal.refresh_released(Path(connection.execute("PRAGMA database_list").fetchone()[2]))
    skill_uses = drop_path_skill_uses(connection)
    # After the build logs: `build_run._released` reads a log's runs, and a log whose runs are gone stays.
    rows = sum(age_rows(connection, now=now).values())
    result = Pruned(exec_outputs=exec_outputs, heartbeats=heartbeats, clean_reports=clean_reports, report=0,
                    parked=len(parked), checkpoints=checkpoints, build_logs=build_logs, journals=journals,
                    lane_logs=lane_logs, skill_uses=skill_uses, rows=rows)
    text = (f"sd db prune after backup {backup.directory.name} ({backup.run_id}): {result}; "
            f"cost rows and exec notes are never pruned.\n")
    if parked:
        named = item_refs(connection, parked)
        text += "Parked: " + ", ".join(named[item] for item in parked) + "\n"
    # A report the settle cannot read would otherwise sit in `planning`
    # silently, where before the guard it failed the whole prune. So the
    # prune report names it and asks for a person. The predicate is the dry
    # run's own, `reporting.UNREADABLE_FIELDS`, so NULL, '' and text that is
    # not JSON are one case here as they are there (sd:873).
    unreadable = [row[0] for row in connection.execute(
        "SELECT id FROM item WHERE kind='report' AND status='planning'"
        f" AND {reporting.UNREADABLE_FIELDS} ORDER BY id")]
    bases: list[str] = [problem[:200] for problem in unread]
    text += "".join(problem + "\n" for problem in unread)
    if unreadable:
        named = item_refs(connection, unreadable)
        refs = [named[item] for item in unreadable]
        text += _unreadable(refs, UNREADABLE_TEXT_IDS) + "\n"
        bases.append(_unreadable(refs, UNREADABLE_BASIS_IDS))
    # The backup's run id leads, ahead of the cut: `ingest` folds a run into an open report of the same basis, and
    # a problem that lasts two nights would leave the second prune no report of its own, so its counts would be
    # lost and the guard above would admit its backup again (lead review of build/sd-3758).
    basis = f"backup {backup.run_id}: " + "; ".join(bases)
    if len(basis) > reporting.MAX_BASIS:  # every line is in the text; the basis keeps what fits
        basis = basis[:reporting.MAX_BASIS - 40] + " [cut: the report text holds the rest]"
    attention = {"attention": True, "attention_basis": basis} if bases else {}
    # One backup, one prune, one report: the row's identity is the backup's
    # run id, so a second prune against the same snapshot is refused by
    # `ingest` as a report that already exists with different evidence.
    state = reporting.ingest(connection, job=JOB, run_id=backup.run_id, started=stamp, ended=stamp,
                             exit_code=0, text=text, source_path=str(backup.directory), removed=result.counts,
                             **attention)
    return Pruned(exec_outputs=exec_outputs, heartbeats=heartbeats, clean_reports=clean_reports,
                  report=state["item"]["id"], parked=len(parked), checkpoints=checkpoints, build_logs=build_logs,
                  journals=journals, lane_logs=lane_logs, skill_uses=skill_uses, rows=rows)
