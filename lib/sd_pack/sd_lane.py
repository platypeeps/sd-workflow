"""`sd-ship lane`: a serial ship queue per repository that outlives the session that filled it (sd:2524).

An integrator session used to chain `sd-ship prepare` and `merge` by hand, in
shell scripts kept in its scratchpad. The chain died with the session, and a
second chain started beside it raced it. This keeps the chain in the hub
database and runs it under one runner lock per repository:

  enqueue  check the item as prepare would (sd:3473), refuse a title over
           63 characters or a body or commit line over 72 (sd:5793), a
           title that is not a Conventional Commits header (sd:6059),
           a head the lane would skip as moved, or a docs lint failure
           (sd:5989), publish the head,
           then add a worktree, its item, branch and head, a title and the body text to the repository's queue;
           `--build N`, from any folder, reads all of it from build
           build N's record (sd:11250);
  list     print the queue, each body as its size, without the failed and
           skipped entries whose items are all done (sd:13889);
  cancel   mark a pending entry cancelled, or release a stuck running one,
           or clear a prepared entry merged by hand (sd:5743) or whose
           pull request closed unmerged (sd:12634), or the failed and skipped entries since the item's last merge
           (pack sd:5838);
           `--expected-claim <holder token>:<step>` releases only the
           running claim the caller read (sd:3330);
  retry    queue the item's last failed, skipped or prepared entry again, at
           its head with its texts; `--manual` grants the merge (sd:3254);
           `--expected-head` refuses, in the write's transaction, a last
           entry at another head (sd:3268); each refuses a head its
           worktree here or `origin/<branch>` moved past, as enqueue does
           (sd:6057); a cancelled one needs `--expected-head`, and refuses
           any move of the branch, a newer entry or a merged head (sd:3389);
  move     put a pending entry up, down, on top or at a position (sd:2584);
  hold     keep a pending entry in place but skip it; `release` ends that;
           these four take `--expected-revision`, the `revision` `list`
           prints, and refuse a queue that changed since (sd:2717, sd:3137);
  run      take the queue's first pending entry that is not held, read again
           before each item: head check, `prepare --catch-up` (once more
           with `--retry-review` after an incomplete review, sd:3037),
           then `merge`; a failed entry is marked and the runner goes on.
           A failed or skipped entry notes each item it carries with its
           step, reason and head (`note_ended`, sd:5963): a comment on a
           hub-hosted lane, an open followup on any other, which the
           next passing entry for that item resolves (sd:7357).
           While one entry ships, the next one's gate runs on its predicted
           landing (sd:2586, below). After a merge it deletes the remote
           branch, notes the item with the worktree's removal command and
           fast-forwards the main checkout (sd:2568, below). A run that
           merged runs that checkout's `make post-merge`, when its Makefile
           has one, once it released its runner lock (sd:3566). Under the
           runner lock it first reclaims a running entry whose holder here
           is gone, and lists it as `reclaimed` (sd:2821, below). An entry
           whose prepare or merge met a hub fault goes
           back to pending, at most `HUB_RETRIES` times, and the run stops
           (sd:3239, below); so does one whose prepare refused retryably
           and spent no review pass, once (sd:3478, below). It claims
           under any load: its gate waits in the gate queue's ticket
           order and load rule, at most the run's budget left, and a
           wait that ran out puts the entry back (pack sd:7412, below).
           It claims nothing inside the repository's freeze window
           (`freeze_stop`, sd:6879);
  watch    print each gate end a lane or builder log records, once; with
           `--item N`, repeated, wait until each item's newest entry that is
           not cancelled ends, print one line each, and exit 0 only when all
           merged (sd:3565); a merged item's kept worktree and branch go
           once its builder stopped (`reap`, sd:6727), as in `prune`; with
           `--mine`, every item this harness session built or enqueued
           here, new ones too, each to its newest entry (sd:11249);

The verbs are the queue's only writers, each in one hub database
transaction, so a terminal and a dashboard reorder it the same way. A change
takes effect at the next item boundary, never mid-merge; a running entry
refuses every edit.

The queue is in the hub database (sd:3282): each entry is the latest `state`
row, kind `checkpoint`, of its key `lane:v1:<owner/repo>:<id>`, and older
rows are its history. A write is one `BEGIN IMMEDIATE` transaction, local on
the hub and over the tailnet session on a satellite; with the hub down every
verb refuses `hub_unavailable`. A checkout whose origin names no GitHub
repository has no lane. The lane folder, `<lane root>/<repository>/lane/`,
keeps this machine's logs and runner lock, and under `review/` each review
`sd-ship prepare` finished but the hub has not yet recorded (sd:3340). The lane root is `SD_LANE_ROOT`,
else `sd.lane_root`, else `$XDG_STATE_HOME/sd/lanes`.

Another host runs an entry only from a commit on `origin`, so enqueue,
retry and the import of a pending entry publish its head first, by
`<head>:refs/heads/<branch>`, never the tip, never with force and never to
the default branch `origin` advertises (`publish_head`). A failed read,
fetch or push is an unknown answer, not a "no": nothing is queued.

A claim reads the lane host and takes the first pending entry in one
transaction, and refuses while another entry of the repository runs. The
lane host runs any entry, whichever host enqueued it (sd:3283): its own
worktree when it was enqueued here, any worktree here at its head, else a
lane worktree from the fetched `origin/<branch>`, which the runner removes
once the entry ends (`checkout_for`). A
running entry carries a `holder` (host, pid, a token per claim), its `step`
and `lease_until`. Every runner write checks the token, so a reclaimed or
released claim writes nothing more; a hub fault is tried again for
`WRITE_RETRY_SECONDS`, then the run stops, and a hub that refuses this
build stops it at once (sd:3359). Such a stop leaves a record beside the
runner lock, so the next run settles the entry as a hub fault and not as
a death (`record_hub_stop`, sd:4184). A holder on this machine is dead
when the runner lock is free and its pid is gone. One on another machine is
never judged dead here: a lease that passed may be a machine asleep, which
wakes and merges beside the lane host (sd:4660). Its own host settles it by
the same pid rule, or the operator releases it. In prepare its
entry goes back to pending, failing at the `RECLAIMS`th time; in merge it
fails, since a merge may have landed. `lane cancel` on a running entry
releases it by the same rule, unless its holder here is alive.

What the hand-run chains taught, kept here:

  - The runner holds the repository's lane lock from before the catch-up
    merge to after the merge. A merge of the base done before the lock went
    stale when another chain landed first, and prepare refused it as behind.
  - The runner never waits for a lock. A runner that finds the lane lock held
    exits at once, and `sd-ship` refuses a locked repository rather than
    queueing behind it, so no process holds one lock while it waits on another
    (a 28-minute stall on 2026-10-03).
  - Every prepare and merge keeps its whole output in a log beside the queue,
    so a failure can be read without running the step again.

The merge needs authority (sd:3132): `repo.runner_merge` `auto` for the
repository, or `--manual` on the entry, the operator's explicit grant on a
`manual` repository. The runner then merges with `--manual`. Otherwise, or
when the setting cannot be read, it stops at a prepared head, marks the entry
`prepared` and says why in its `code` and `reason` (`merge_refusal`).

An entry that stops short of a merge (`failed`, `skipped` or `prepared`)
keeps its texts as every row does (sd:3254), so `retry` needs no body file.
The runner writes them to private temporary files for prepare. A cancelled
entry keeps them too, and `retry` queues it again only at the head the caller
read (sd:3389).

The next entry's gate runs early (sd:2586). Its prepare used to start only
after the entry ahead merged, then catch up and gate for 10 to 20 minutes.
When the runner claims an entry that may merge, it predicts the landing: the
entry's catch-up merge of the fetched base branch, as a commit on that base.
It merges the next entry onto that commit as prepare's catch-up would, in a
scratch worktree, and runs `sd gate check`'s gate there in the background. The real landing is another commit with the
same tree, so the next entry's catch-up makes the gated tree, and its prepare
reuses the receipt. That needs the repository's tree key
(`sd_gate_receipts`), which names the merge base by its tree; without it, or
on a conflict, nothing is gated. After a merge the runner waits for that gate
before the next prepare. A wrong prediction costs only the machine time: the
receipt names a tree that prepare never gates, and prepare runs its own check.
The next entry records what happened as its `speculation`.

The speculation goes two deep (`DEPTH`, pack sd:7412). The entry after next
is gated on both landings, the second a commit on the first's predicted
landing, so its gate runs while two prepares go ahead of it. No entry is
gated twice. After a merge the runner waits only for the next entry's gate;
the one two ahead runs on. An entry that does not merge cancels each gate
whose prediction ran through it, and the next claim gates those entries
again. A stop, a TERM or the deadline cancels every gate.

A train stacks up to `sd.lane_train` entries (sd:9899; unset 6, 1 is no
train). The claimed entry and the pending ones after it, each with its
worktree here, stack in a scratch worktree as `landings` predicts them; a
member that conflicts drops to the next train and stays pending. The top
is gated on the landings below it, as its prepare will gate it, beside the
claimed entry's prepare and the speculation, which skips the top. Its
receipt is the gate's own. Each member below gates its own tree: a pass
above does not show that a lower tree passes. Each member still reviews
alone.

A ready train lands as one train pull request (sd:9923). Once the
claimed entry is prepared, it and each pending member after it join in
turn (`sd-ship merge --train-onto`), each a merge commit onto the
landing before it; `land_train` gates the tip once and merges the train
PR with a merge commit, so GitHub marks each member merged at its own
merge and each reconciles. A train that does not land lands nothing:
each entry merges alone (`land_as_train`).

After a merge the runner lands the entry (sd:2568). It deletes the remote
branch with `--force-with-lease` while the worktree's tip is the merged head.
It never removes a builder's worktree: no lock excludes its builder, and a
write through a handle opened before removal is lost. The entry's `remove`
holds the command that removes the worktree and its branch once the builder
stops, and the note names the host that holds it. `watch --item` and
`prune` run it once the tree is clean, no session holds it and the build
dispatcher's run ended (`reap`, sd:6727).
It notes the item with the merge commit, what the cleanup did, a `git
branch` recover command and that command. `sd-ship merge` keeps the
checkout it runs in (sd:3477); a worktree already gone, as an older
`sd-ship merge` removed it (sd:3006), is noted as such, from the lane's own
checkout (sd:3096). Then it fast-forwards the main
checkout. When that checkout holds the running `sd-ship`, as the pack's does
for every lane, it tries each other lane's runner lock once and skips if one
is held: a lane mid-prepare must not have its tools change under it, and no
lane waits on another's lock. The next landing retries. Once a run that
merged released its runner lock, and the last landing fast-forwarded the
checkout, a `post-merge:` rule in its Makefile runs there once as `make
post-merge`, bounded by `POST_MERGE_SECONDS` (sd:3566). Each merged item
gets a note: a comment when it passed, else a followup. A failure never
fails a merged entry. It holds the lane
root folder's lock meanwhile, and a runner that starts then runs nothing
(sd:3273): a lane with no runner lock yet has none to try. A merge marks
its entry `post_merge: owed` before the landing, and a run runs the target
once for every owed entry, so a run killed in between leaves the target
to the next run, not to nobody (`post_merge`, sd:4630).

Only a repository's lane host drains its queue (sd:3003): the machine
`repo.lane_host` names, or the hub when it is NULL. Elsewhere `run` refuses
with `lane_elsewhere`, and a host that cannot be read refuses with
`lane_unknown`; every other verb edits the shared queue from any host
(sd:3283). An enqueue off the lane host forwards: the entry names that
host in `forwarded_to` (sd:6884). Each claim reads the host in its own
transaction, and so does
the before-merge write: after a move the entry in flight goes back to
pending at its place, with `moved_off`, and the run stops; a merge that
answers `lane_elsewhere` counts as the same move. Such a put-back moves
`expected_head` only to a catch-up merge or a rebase prepare pushed
(`pushed_catch_up`, sd:10223). The same scheduled job runs on every machine: `lane
run --hosted` starts each lane this machine hosts, side by side, and
skips one whose runner is busy; a lane that gets work while the run lasts
starts then (sd:5809). Each lane runs in its own session, so the run
ends once every lane started, and the next tick starts a lane that got
work since, whatever the slowest lane does (sd:13467). For every other checkout here it reclaims dead
holders. The lane host gates and merges on its own
machine; the entry's commits reach it through `origin`.

A hub fault is retried (sd:3239). A hub upgrade broke a satellite's sessions
mid-prepare, and the entries failed for good. When `sd-ship` names the
blocker `hub_unavailable` (`sd_ship_workflow.is_hub_fault`), the runner puts the
entry back as pending with its `hub_retries` count and stops: the next entry
would meet the same hub. The next run starts after the satellite's
self-install, in a new process. A catch-up merge prepare made is accepted
as the entry's head; any other move still skips the entry. A hub fault is
never the entry's, so past `HUB_RETRIES` the entry is held, not failed, and
`lane release` runs it again (sd:4184). When the hub refuses the put-back
too, as it refuses a build it moved past, the runner records the stop in
its lane folder (`record_hub_stop`) and the next run's reclaim reads it:
eight prepares spent a reclaim as a dead runner's, and a merge failed,
in one day of hub upgrades. A hub that starts refusing this build while
`sd-ship` runs ends it at the next probe (`ship_process`, sd:12064), so a
satellite's gate does not run on for a result the hub will refuse.
The retry's prepare reuses a review that cleared before the fault, as at any
head the ship receipt records reviewed; a review whose report the fault kept
from the receipt is incomplete, and spends the one `--retry-review`.

A retryable prepare refusal that spent no review pass is retried once
(sd:3478): an invalid timing plan failed five entries in 10 to 13 s each,
and a rerun by hand passed every time. `sd-ship prepare` says what a
refusal spent (`passes_spent`); when it says 0 and the blocker is
`retryable`, the runner puts the entry back with its `retryable_retries`
count and stops, as after a hub fault. A refusal that does not say spent an
unknown count and fails the entry, and so does `gate_failed`
(`NOT_PUT_BACK`): a failed gate runs again only when asked.

The lane claims under load (pack sd:7412). It used to claim nothing while
load5 stood at the gate's load limit (sd:3479), and builders' gates, holding
tickets in the gate queue, took every slot each time load fell: the pack lane
sat idle 25.6 h in one week with work pending. The gate queue's admission
(`sd_gate_slots`, sd:2262, in ticket order, sd:5409) is now the one load
bound. Prepare's gate waits for its slot at most the run's budget left
(`slot_wait_seconds`, `sd-ship prepare --slot-timeout`), and never less than
five minutes (`SLOT_WAIT_FLOOR`, sd:15701), so the wait ends
before the job's TERM, which would spend a reclaim. A wait that ran out ran
no gate: `sd-ship` refuses `gate_slot_wait`, and the runner puts the entry
back, counts `slot_waits` on it, spends no reclaim and no retry, and stops.
The review that cleared is kept (sd:2721) and serves the next prepare. A
speculative gate still waiting at the run's deadline is cancelled. A
speculative gate's slot ticket queues behind every other waiter, so it no
longer stands ahead of the claimed entry's prepare (sd:13046).
Two of them admitted before that prepare queued still held both slots
through the entry's review, so while an entry runs one slot stays free of
speculation (`sd_slot_pool.entry_runs`, sd:16560).

The verbs live in the `sd_lane_*` modules beside this one, split by verb (pack sd:11310);
this module keeps the command line and imports each name its callers read.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import pathlib
import signal
import subprocess as subprocess
import time as time
from typing import Any, Iterator

import sd_lib
import sd_ship_workflow as sd_ship_workflow
from sd_lane_base import (
    ALREADY_MERGED,
    CLAIMS,
    HEAD_MOVED,
    JOB_SECONDS,
    STALE_CLAIM,
    STALE_HEAD,
    STALE_REVISION,
    SUPERSEDED,
    WATCH_PAUSE,
    LaneError,
    enqueue_order,
    lane_root,
    on_hub,
    queue_for,
    queue_path,
    require_sd_db,
    shown,
    stored,
)
from sd_lane_base import BIN as BIN
from sd_lane_base import BLOCKED as BLOCKED
from sd_lane_base import BRANCH_BUSY as BRANCH_BUSY
from sd_lane_base import BRANCH_DIVERGED as BRANCH_DIVERGED
from sd_lane_base import BREAKER_ROUND as BREAKER_ROUND
from sd_lane_base import BUILDS_STOPPED as BUILDS_STOPPED
from sd_lane_base import CANCEL_SECONDS as CANCEL_SECONDS
from sd_lane_base import CATCH_UPS as CATCH_UPS
from sd_lane_base import CLAIM_LOST as CLAIM_LOST
from sd_lane_base import DEFAULT_BRANCH as DEFAULT_BRANCH
from sd_lane_base import DEPTH as DEPTH
from sd_lane_base import HEAD_GONE as HEAD_GONE
from sd_lane_base import HUB_PROBE_SECONDS as HUB_PROBE_SECONDS
from sd_lane_base import HUB_RETRIES as HUB_RETRIES
from sd_lane_base import HUB_UNAVAILABLE as HUB_UNAVAILABLE
from sd_lane_base import KEY_PREFIX as KEY_PREFIX
from sd_lane_base import LANE_CHILD as LANE_CHILD
from sd_lane_base import LANE_SESSION as LANE_SESSION
from sd_lane_base import MERGE_CONFLICT as MERGE_CONFLICT
from sd_lane_base import MERGE_RETRY_PAUSES as MERGE_RETRY_PAUSES
from sd_lane_base import MERGE_SECONDS as MERGE_SECONDS
from sd_lane_base import NOT_STARTED as NOT_STARTED
from sd_lane_base import POST_MERGE_OWED as POST_MERGE_OWED
from sd_lane_base import POST_MERGE_SECONDS as POST_MERGE_SECONDS
from sd_lane_base import PREPARE_SECONDS as PREPARE_SECONDS
from sd_lane_base import PUBLISH_UNKNOWN as PUBLISH_UNKNOWN
from sd_lane_base import REASON_CHARS as REASON_CHARS
from sd_lane_base import RECLAIMS as RECLAIMS
from sd_lane_base import RETRYABLE_RETRIES as RETRYABLE_RETRIES
from sd_lane_base import ROOT_VARIABLE as ROOT_VARIABLE
from sd_lane_base import RUNNER_MERGE_MANUAL as RUNNER_MERGE_MANUAL
from sd_lane_base import SHOTS_SECONDS as SHOTS_SECONDS
from sd_lane_base import STACKED as STACKED
from sd_lane_base import TRAIN as TRAIN
from sd_lane_base import TRAIN_SENT as TRAIN_SENT
from sd_lane_base import UNRULED as UNRULED
from sd_lane_base import WRITE_PAUSE as WRITE_PAUSE
from sd_lane_base import WRITE_RETRY_SECONDS as WRITE_RETRY_SECONDS
from sd_lane_base import BuildRefused as BuildRefused
from sd_lane_base import Queue as Queue
from sd_lane_base import Stop as Stop
from sd_lane_base import add_entry as add_entry
from sd_lane_base import breaker_holds as breaker_holds
from sd_lane_base import entry_id as entry_id
from sd_lane_base import entry_seconds as entry_seconds
from sd_lane_base import gate_red as gate_red
from sd_lane_base import hub_database as hub_database
from sd_lane_base import lane_dir as lane_dir
from sd_lane_base import lane_git as lane_git
from sd_lane_base import lane_note as lane_note
from sd_lane_base import publish_git as publish_git
from sd_lane_base import publish_head as publish_head
from sd_lane_base import read_queue as read_queue
from sd_lane_base import refuse_live as refuse_live
from sd_lane_base import require_published as require_published
from sd_lane_base import run_budget_seconds as run_budget_seconds
from sd_lane_base import runnable as runnable
from sd_lane_base import runner_lock as runner_lock
from sd_lane_base import runner_write as runner_write
from sd_lane_base import stamp_now as stamp_now
from sd_lane_base import stopped_now as stopped_now
from sd_lane_base import store as store
from sd_lane_base import this_host as this_host
from sd_lane_base import trip_breaker as trip_breaker
from sd_lane_base import update as update
from sd_lane_checks import TRAIN_MERGING as TRAIN_MERGING
from sd_lane_checks import branch_commits as branch_commits
from sd_lane_checks import branch_parents as branch_parents
from sd_lane_checks import check_convention as check_convention
from sd_lane_checks import check_docs as check_docs
from sd_lane_checks import check_item as check_item
from sd_lane_checks import check_lines as check_lines
from sd_lane_checks import cited_closes as cited_closes
from sd_lane_checks import enqueue_entry, from_build, queue_revision
from sd_lane_checks import imported as imported
from sd_lane_checks import left_stop as left_stop
from sd_lane_checks import newest_entry as newest_entry
from sd_lane_checks import refuse_ran as refuse_ran
from sd_lane_checks import ruled as ruled
from sd_lane_checks import session_field as session_field
from sd_lane_checks import unreverted as unreverted
from sd_lane_git import at_head as at_head
from sd_lane_git import catch_up_of as catch_up_of
from sd_lane_git import caught_up as caught_up
from sd_lane_git import origin_default as origin_default
from sd_lane_git import prepared_rebase as prepared_rebase
from sd_lane_git import pushed_catch_up as pushed_catch_up
from sd_lane_git import read_git as read_git
from sd_lane_land import WOULD_REMOVE, prune_landed, reap
from sd_lane_land import ReleaseWorld as ReleaseWorld
from sd_lane_land import advance as advance
from sd_lane_land import back_to_pending as back_to_pending
from sd_lane_land import builder_busy as builder_busy
from sd_lane_land import claim_entry as claim_entry
from sd_lane_land import delete_branch as delete_branch
from sd_lane_land import drop_hub_stops as drop_hub_stops
from sd_lane_land import finish_entry as finish_entry
from sd_lane_land import held_branches as held_branches
from sd_lane_land import land as land
from sd_lane_land import land_note as land_note
from sd_lane_land import local_data as local_data
from sd_lane_land import make_post_merge as make_post_merge
from sd_lane_land import merges_from_a_base as merges_from_a_base
from sd_lane_land import note_post_merge as note_post_merge
from sd_lane_land import other_lanes_idle as other_lanes_idle
from sd_lane_land import owe_post_merge as owe_post_merge
from sd_lane_land import post_merge_stamp as post_merge_stamp
from sd_lane_land import reclaim_dead as reclaim_dead
from sd_lane_land import refuse_elsewhere as refuse_elsewhere
from sd_lane_land import release_chain as release_chain
from sd_lane_land import release_ruling as release_ruling
from sd_lane_land import renew as renew
from sd_lane_land import resolve_ended as resolve_ended
from sd_lane_land import resume_stopped as resume_stopped
from sd_lane_land import unsettled as unsettled
from sd_lane_owners import default_ownership as default_ownership
from sd_lane_owners import refuse_unowned_manual as refuse_unowned_manual
from sd_lane_process import build_refused as build_refused
from sd_lane_process import draw_shots as draw_shots
from sd_lane_process import merge_step as merge_step
from sd_lane_process import only_shots as only_shots
from sd_lane_process import origin_tip as origin_tip
from sd_lane_process import prepared_by as prepared_by
from sd_lane_process import process as process
from sd_lane_process import ship_process as ship_process
from sd_lane_process import transient_github as transient_github
from sd_lane_process import with_shots as with_shots
from sd_lane_prune import checkout_for as checkout_for
from sd_lane_prune import put_back as put_back
from sd_lane_prune import requeue as requeue
from sd_lane_prune import settle_checkout as settle_checkout
from sd_lane_prune import train_may_have_landed as train_may_have_landed
from sd_lane_queue import GATE_PASSED as GATE_PASSED
from sd_lane_queue import TIMES_DAYS as TIMES_DAYS
from sd_lane_queue import TRAIN_LANDED as TRAIN_LANDED
from sd_lane_queue import ask_wait as ask_wait
from sd_lane_queue import cancel, move, position, retry, set_hold
from sd_lane_queue import check_successor as check_successor
from sd_lane_queue import default_note as default_note
from sd_lane_queue import ended_kind as ended_kind
from sd_lane_queue import entry_times as entry_times
from sd_lane_queue import file_flakes as file_flakes
from sd_lane_queue import flake_item as flake_item
from sd_lane_queue import flake_items as flake_items
from sd_lane_queue import lane_times as lane_times
from sd_lane_queue import note_ended as note_ended
from sd_lane_queue import prepare_spans as prepare_spans
from sd_lane_queue import reclaim as reclaim
from sd_lane_queue import train_marked as train_marked
from sd_lane_queue import train_spans as train_spans
from sd_lane_queue import wait_question as wait_question
from sd_lane_run import MAX_PARALLEL_LANES as MAX_PARALLEL_LANES
from sd_lane_run import RESCAN_SECONDS as RESCAN_SECONDS
from sd_lane_run import RUNNER_ANSWERS as RUNNER_ANSWERS
from sd_lane_run import START_POLL_SECONDS as START_POLL_SECONDS
from sd_lane_run import TAKEN as TAKEN
from sd_lane_run import StartedLane as StartedLane
from sd_lane_run import (
    child_lane,
    publish_hosted,
    refusal,
    run_hosted,
    run_lane,
    succeed,
)
from sd_lane_run import delivery_settled as delivery_settled
from sd_lane_run import earlier_answers as earlier_answers
from sd_lane_run import finish_speculation as finish_speculation
from sd_lane_run import gate_ends as gate_ends
from sd_lane_run import lane_parallel as lane_parallel
from sd_lane_run import lane_room as lane_room
from sd_lane_run import load_stop as load_stop
from sd_lane_run import merge_delivered as merge_delivered
from sd_lane_run import queue_rows as queue_rows
from sd_lane_run import run_entry as run_entry
from sd_lane_run import run_parallel as run_parallel
from sd_lane_run import settle_gates as settle_gates
from sd_lane_run import settle_others as settle_others
from sd_lane_run import train_reconciled as train_reconciled
from sd_lane_run import watch_pause as watch_pause
from sd_lane_train import TRAIN_PLACED as TRAIN_PLACED
from sd_lane_train import TRAIN_PREPARING as TRAIN_PREPARING
from sd_lane_train import SpeculativeGate as SpeculativeGate
from sd_lane_train import answered_hub_fault as answered_hub_fault
from sd_lane_train import base_moved as base_moved
from sd_lane_train import clock
from sd_lane_train import default_gate as default_gate
from sd_lane_train import default_runner_merge as default_runner_merge
from sd_lane_train import end_group as end_group
from sd_lane_train import follow_prepare as follow_prepare
from sd_lane_train import freeze_stop as freeze_stop
from sd_lane_train import gate_run as gate_run
from sd_lane_train import held as held
from sd_lane_train import land_joined as land_joined
from sd_lane_train import land_train as land_train
from sd_lane_train import lane_train as lane_train
from sd_lane_train import predict as predict
from sd_lane_train import prepared_head as prepared_head
from sd_lane_train import put_merge as put_merge
from sd_lane_train import read_back as read_back
from sd_lane_train import rebase_of as rebase_of
from sd_lane_train import scratch_git as scratch_git
from sd_lane_train import settle_mark as settle_mark
from sd_lane_train import slot_wait_seconds as slot_wait_seconds
from sd_lane_train import speculate as speculate
from sd_lane_train import start_train as start_train
from sd_lane_train import train_gate as train_gate
from sd_lane_train import train_message as train_message
from sd_lane_train import train_pull as train_pull
from sd_lane_train import train_stack as train_stack
from sd_lane_train import train_state as train_state
from sd_lane_watch import FOLLOW_READS as FOLLOW_READS
from sd_lane_watch import RIDES as RIDES
from sd_lane_watch import build_ended_last as build_ended_last
from sd_lane_watch import design_holds as design_holds
from sd_lane_watch import gate_watch, watch, watch_main
from sd_lane_watch import mine as mine
from sd_lane_watch import still_runs as still_runs
from sd_lane_watch import watch_items as watch_items
from sd_lane_watch import watch_mine as watch_mine


def add_lane_verbs(commands: Any) -> None:
    import sd_notes  # noqa: PLC0415 -- the one item id spelling, 234, sd:234 or item:234 (sd:3715)
    lane = commands.add_parser("lane", help="a serial ship queue per repository, run under one lock (sd:2524)")
    verbs = lane.add_subparsers(dest="lane_command", required=True)
    adder = verbs.add_parser("enqueue", help="queue this worktree's item for prepare and merge")
    adder.add_argument("--build", type=int, metavar="N",
                       help="an ended build's lead build: its items, worktree, title, body and lead-pass "
                            "head, with --deliver, in place of the long form's flags (sd:11280); "
                            "--expected-head names a lead fix commit past that pass (sd:12115)")
    adder.add_argument("--item", type=int, action="append", dest="items",
                       help="the claimed item; repeat it to name each other item a --deliver merge closes (sd:3704)")
    adder.add_argument("--title", help="the squash subject, a Conventional Commits header such as "
                       "`fix(lane): ...`; refused otherwise (sd:6059) or over 63 characters (sd:5793)")
    adder.add_argument("--body-file", type=pathlib.Path,
                       help="the body; refused with a line, or a branch commit line, over 72 characters, "
                            "outside a code fence or a bare URL (sd:5793)")
    adder.add_argument("--expected-head", help="the head the worktree must still be at (default: HEAD now)")
    adder.add_argument("--manual", action="store_true",
                       help="authorize the runner to merge when repo.runner_merge is manual; auto needs no flag")
    choice = adder.add_mutually_exclusive_group()
    for claim, text in zip(CLAIMS, ("the item's last pull request, as prepare --deliver",
                                    "an earlier pull request of the item, as prepare --associate-only"), strict=True):
        choice.add_argument(f"--{claim}", dest="claim", action="store_const", const=claim, help=text)
    adder.add_argument("--acceptance-file", type=pathlib.Path, help="forwarded to prepare unchanged")
    lister = verbs.add_parser("list", help="print this repository's queue")
    lister.add_argument("--json", action="store_true", help="print one JSON object, as without it (sd:11541)")
    retrier = verbs.add_parser("retry", help="queue the item's newest entry again, by enqueue order whatever a move "
                                             "did (sd:3412), when it failed, skipped or stopped prepared, at its "
                                             "head with its body text (sd:3254); a cancelled one needs "
                                             "--expected-head (sd:3389)")
    retrier.add_argument("item", type=sd_notes.item_id, help=sd_notes.ITEM_HELP)
    retrier.add_argument("--manual", action="store_true",
                         help="authorize the runner to merge when repo.runner_merge is manual, as enqueue --manual")
    retrier.add_argument("--expected-head", help=f"refuse with {STALE_HEAD} unless the item's newest entry is at "
                                                 "this full commit id, checked in the write's transaction (sd:3268), "
                                                 f"and {SUPERSEDED} after a newer entry; a cancelled entry needs it, "
                                                 f"and refuses {HEAD_MOVED} when its branch moved and "
                                                 f"{ALREADY_MERGED} at a merged head (sd:3389)")
    retrier.add_argument("--expected-branch", help=f"refuse with {STALE_HEAD} unless the item's newest entry is on "
                                                   "this branch, checked in the write's transaction (sd:10897)")
    canceller = verbs.add_parser("cancel", help="mark a pending entry cancelled, release a stuck running one, "
                                                    "clear a prepared one a ship receipt shows merged, or clear "
                                                    "the newest failed or skipped ones, else the failed bundle "
                                                    "entries that name it a close (sd:14949)")
    canceller.add_argument("item", type=sd_notes.item_id, help=sd_notes.ITEM_HELP)
    canceller.add_argument("--expected-claim", metavar="TOKEN:STEP",
                           help=f"release only the running claim `lane list` printed, its holder.token and step; "
                                f"else refuse with {STALE_CLAIM}, checked in the write's transaction (sd:3330)")
    mover = verbs.add_parser("move", help="move a pending entry; the runner reads the new order at the next item")
    mover.add_argument("item", type=sd_notes.item_id, help=sd_notes.ITEM_HELP)
    mover.add_argument("where", type=position, help="up, down, top, or a position from 1 among the pending entries")
    editors = [canceller, mover]
    for name, text in (("hold", "skip a pending entry, keeping its place, until it is released"),
                       ("release", "let a held entry run again")):
        editors.append(verbs.add_parser(name, help=text))
        editors[-1].add_argument("item", type=sd_notes.item_id, help=sd_notes.ITEM_HELP)
    for editor in editors:
        editor.add_argument("--expected-revision", help=f"refuse with {STALE_REVISION} unless `lane list` still prints "
                                                        "this revision, checked in the write's transaction")
    runner = verbs.add_parser("run", help="drain the queue in order; exits at once if another runner holds the lane")
    runner.add_argument("--hosted", action="store_true",
                        help="start the lane of each repository this machine hosts (sd:3003), each a runner in "
                             "its own session, several at once while the gate has a free slot and load is under its "
                             "limit (sd:5774); it ends once each started, not when each drained (sd:13467)")
    runner.add_argument("--skip", type=pathlib.Path, action="append", default=[], metavar="CHECKOUT",
                        help="with --hosted: leave this checkout's lane to its own `lane run -C` job; repeat it "
                             "(pack sd:9668). A hosted run passes it to each runner it starts, which yields to "
                             "no such lane; a run whose own lane it names, by any worktree, refuses (sd:14109)")
    runner.add_argument("--budget", type=float, metavar="SECONDS",
                        help="claim no entry after this many seconds; a hosted run passes what is left of its own")
    pruner = verbs.add_parser("prune", help="delete each local branch no worktree holds whose changes are on origin's "
                                            "default branch or in a merged lane head's tree (sd:5700), and each "
                                            "merged entry's kept worktree whose builder stopped (sd:6727)")
    pruner.add_argument("--dry-run", action="store_true", help="report what would go; delete nothing")
    pruner.add_argument("--json", action="store_true", help="print one JSON object")
    watcher = verbs.add_parser("watch", help="print each gate end a log under the lane root records, once")
    watcher.add_argument("--once", action="store_true", help="scan once and exit")
    watcher.add_argument("--item", type=int, action="append", dest="items",
                         help=f"instead wait until this item's running build and newest entry that is not "
                              f"cancelled end, reading every {WATCH_PAUSE}s; a line per item as it ends; the first "
                              f"end that is not a merge ends it, exit 1, at the first read too, so name only pending items "
                              f"(sd:10908, sd:11184); "
                              f"repeat it; exit 0 only when every one merged (sd:3565)")
    watcher.add_argument("--mine", action="store_true",
                         help="instead follow every item this harness session built or enqueued here, new "
                              "ones too, each to its newest entry, one line per item as it ends; exit 0 when every one merged, 1 at the first "
                              "that did not (sd:11249, sd:11184)")


def lane_main(args: Any) -> int:
    """The `sd-ship lane` verbs; prints JSON and exits 0, or 3 with the refusal."""
    environ = dict(os.environ)
    try:
        if gate_watch(args):
            return watch(lane_root(environ), once=args.once)
        if args.lane_command == "run" and args.hosted:  # from any folder: it reads the repo table, not the cwd
            return publish_hosted(run_hosted(environ, start=functools.partial(child_lane, skip=args.skip),
                                             skip=args.skip))
        root = sd_lib.repo_root(None)  # a git that gave no answer says why, as a ConfigError (sd:2986)
        if root is None:
            raise LaneError("cwd is not inside a Git repository")
        if args.lane_command == "watch":
            return watch_main(root, environ, args)
        if args.lane_command == "prune":
            return lane_prune(root, environ, dry_run=args.dry_run, as_json=args.json)
        if args.lane_command == "enqueue":
            root = enqueue_arguments(root, args, environ)
        if args.lane_command == "enqueue":
            result: Any = enqueue_entry(root, args.items[0], args.title, args.body_file, environ,
                                        expected_head=args.expected_head, manual=args.manual, claim=args.claim,
                                        acceptance_file=args.acceptance_file, closes=tuple(args.items[1:]))
        elif args.lane_command == "list":  # `enqueue_seq` orders an item's entries, as `newest_entry` does (sd:3419)
            queue = queue_for(root, environ)
            require_sd_db()
            from sd_db.reads import undelivered_lane  # noqa: PLC0415 - the line above found it

            entries, order, listed = on_hub(queue, lambda connection: (
                found := stored(connection, queue.repository), enqueue_order(connection, queue.repository),
                undelivered_lane(connection, found)), write=False)
            rounds = item_rounds(entries, order)
            result = {"queue": str(queue_path(root, environ)), "revision": queue_revision(entries),
                      "entries": [{**shown(row), "enqueue_seq": order[row["id"]], "round": rounds[row["id"]]}
                                  for row in listed]}
        elif args.lane_command == "retry":
            result = retry(root, args.item, environ, manual=args.manual, expected_head=args.expected_head,
                           expected_branch=args.expected_branch)
        elif args.lane_command == "cancel":
            result = cancel(root, args.item, environ, expected_revision=args.expected_revision,
                            expected_claim=args.expected_claim)
        elif args.lane_command == "move":
            result = move(root, args.item, args.where, environ, expected_revision=args.expected_revision)
        elif args.lane_command in ("hold", "release"):
            result = set_hold(root, args.item, environ, held=args.lane_command == "hold",
                              expected_revision=args.expected_revision)
        else:
            with term_at_job_limit():
                result = run_lane(root, environ, skip=args.skip,
                                  deadline=None if args.budget is None else clock() + args.budget)
    except (LaneError, sd_lib.ConfigError, OSError) as error:
        print(json.dumps({"ok": False, **refusal(error)}, indent=2, sort_keys=True))
        return 3
    return succeed(shown(result))


def enqueue_arguments(root: pathlib.Path, args: Any, environ: dict[str, str]) -> pathlib.Path:
    """The worktree `lane enqueue` queues from, with `args` filled from `--build` (`from_build`), or the long
    form's flags checked: `--build` names them all, so it refuses each of them beside it."""
    if args.build is None:
        missing = [flag for flag, value in (("--item", args.items), ("--title", args.title),
                                            ("--body-file", args.body_file)) if not value]
        if missing:
            raise LaneError(f"name {', '.join(missing)}, or --build N for an ended build")
        return root
    given = [flag for flag, value in (("--item", args.items), ("--title", args.title),
                                      ("--body-file", args.body_file),
                                      ("--associate-only", args.claim == "associate-only")) if value]
    if given:
        raise LaneError(f"--build reads its items, title and body from the build; drop {', '.join(given)}")
    found = from_build(root, args.build, environ, args.expected_head)
    args.items, args.title, args.body_file = found["items"], found["title"], found["body_file"]
    args.expected_head, args.claim = found["expected_head"], found["claim"]
    return found["worktree"]


def term_self(_number: int, _frame: Any) -> None:
    """SIGALRM's handler in a runner: SIGTERM to itself, which `run_lane` ends its groups on (sd:13467)."""
    os.kill(os.getpid(), signal.SIGTERM)


@contextlib.contextmanager
def term_at_job_limit() -> Iterator[None]:
    """For the block, SIGTERM this process at `JOB_SECONDS`: the job's own limit, which no longer reaches
    a runner the hosted run started in its own session (sd:13467). The alarm and handler go when it ends."""
    previous = signal.signal(signal.SIGALRM, term_self)
    signal.alarm(JOB_SECONDS)
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def lane_prune(root: pathlib.Path, environ: dict[str, str], *, dry_run: bool, as_json: bool) -> int:
    """`lane prune`: `prune_landed` against every merged lane head of the repository; a hub that does not answer
    refuses, so nothing goes on a partial list. A dry run answers as if its worktrees were gone (sd:16174)."""
    queue = queue_for(root, environ)
    entries = on_hub(queue, lambda connection: stored(connection, queue.repository), write=False)
    heads = [str(row.get("head") or row.get("expected_head") or "") for row in entries if row.get("status") == "merged"]
    main = sd_lib.main_worktree_root(root).resolve()
    worktrees: list[str] = []
    going: dict[str, str] = {}  # each worktree a dry run would remove, with its branch
    for row in entries:  # sd:6727, before the branches
        tree = os.path.realpath(str(row.get("worktree") or ""))
        if tree in going or not (said := reap(queue, row, dry_run=dry_run)):
            continue
        worktrees.append(said)
        if said.startswith(WOULD_REMOVE):
            going[tree] = row["branch"]
    result = {**prune_landed(main, heads, dry_run=dry_run), "worktrees": worktrees}
    result["kept"] = [row for row in result["kept"] if row["branch"] not in going.values()]
    if as_json:
        return succeed(result)
    for line in worktrees:
        print(line)
    verb = "would delete" if dry_run else "deleted"
    for row in result["landed"] if dry_run else result["deleted"]:
        print(f"{verb} {row['branch']} at {row['tip']}")
    for row in result["kept"]:
        print(f"kept {row['branch']}: {row['reason']}")
    return 0


def item_rounds(entries: list[dict[str, Any]], order: dict[str, int]) -> dict[str, int]:
    """Each entry id's round: its place among its item's entries by `enqueue_order`, from 1 (sd:3483)."""
    rounds: dict[str, int] = {}
    seen: dict[Any, int] = {}
    for row in sorted(entries, key=lambda row: order.get(row["id"], 0)):
        seen[row.get("item")] = rounds[row["id"]] = seen.get(row.get("item"), 0) + 1
    return rounds
