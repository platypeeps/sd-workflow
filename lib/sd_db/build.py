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

Split by verb into sibling `build_*` modules (pack sd:11310): `build_base` holds the
constants and the item, host and run reads and writes. This module imports, by name,
only what it and callers outside the family read; a sibling never imports it.
"""

from __future__ import annotations

import os as os
from datetime import UTC as UTC

from . import paths as paths
from . import reads as reads
from .build_asked import BUILT as BUILT
from .build_asked import bundle_asked as bundle_asked
from .build_asked import cap_asked as cap_asked
from .build_asked import cap_question as cap_question
from .build_asked import carried_rulings as carried_rulings
from .build_asked import delivered_since as delivered_since
from .build_asked import design_asked as design_asked
from .build_asked import design_rulings as design_rulings
from .build_asked import note_brief as note_brief
from .build_asked import own_asked as own_asked
from .build_asked import waits_on_operator as waits_on_operator
from .build_base import _REPO as _REPO
from .build_base import ACTIVE as ACTIVE
from .build_base import AUTO_PICKUP as AUTO_PICKUP
from .build_base import BUDGET_MINUTES as BUDGET_MINUTES
from .build_base import BUNDLE_MAX as BUNDLE_MAX
from .build_base import BUNDLE_MAX_LOW as BUNDLE_MAX_LOW
from .build_base import CANCEL_PARKED as CANCEL_PARKED
from .build_base import CANCELLABLE as CANCELLABLE
from .build_base import CONFLICT_REBUILDS as CONFLICT_REBUILDS
from .build_base import DESIGN_KIND as DESIGN_KIND
from .build_base import DRAFT as DRAFT
from .build_base import DRAFT_PULL as DRAFT_PULL
from .build_base import DRAFT_STEPS as DRAFT_STEPS
from .build_base import DROP_HOW as DROP_HOW
from .build_base import DROPPED as DROPPED
from .build_base import EVERY as EVERY
from .build_base import FINDING as FINDING
from .build_base import FINDING_MAX as FINDING_MAX
from .build_base import HEALTH as HEALTH
from .build_base import HEARTBEAT as HEARTBEAT
from .build_base import HOLD_MAX_SECONDS as HOLD_MAX_SECONDS
from .build_base import IN_LANE as IN_LANE
from .build_base import LANE_STEPS as LANE_STEPS
from .build_base import LEFT_OUT as LEFT_OUT
from .build_base import LOSSES as LOSSES
from .build_base import MACHINE_CAP as MACHINE_CAP
from .build_base import MISMATCH_SECONDS as MISMATCH_SECONDS
from .build_base import NEEDS_ANSWER as NEEDS_ANSWER
from .build_base import NO_CHANGE as NO_CHANGE
from .build_base import OPUS as OPUS
from .build_base import PARKED as PARKED
from .build_base import PAUSED as PAUSED
from .build_base import PICKUP as PICKUP
from .build_base import PICKUP_GUARD as PICKUP_GUARD
from .build_base import QUEUED_AGAIN as QUEUED_AGAIN
from .build_base import RATE_LIMITED as RATE_LIMITED
from .build_base import REAP_READS as REAP_READS
from .build_base import REBUILD as REBUILD
from .build_base import REPO_CAP as REPO_CAP
from .build_base import RESTORING as RESTORING
from .build_base import RETRIES as RETRIES
from .build_base import REVIEWED as REVIEWED
from .build_base import RISK_DAYS as RISK_DAYS
from .build_base import ROUND_BLOCKERS as ROUND_BLOCKERS
from .build_base import SCOPE as SCOPE
from .build_base import SKIPPED_ALONE as SKIPPED_ALONE
from .build_base import SPLIT as SPLIT
from .build_base import STALE_SECONDS as STALE_SECONDS
from .build_base import STOPPABLE as STOPPABLE
from .build_base import STOPPED as STOPPED
from .build_base import STUCK_TICKS as STUCK_TICKS
from .build_base import UNREAD as UNREAD
from .build_base import WAS as WAS
from .build_base import BuildRefused as BuildRefused
from .build_base import _block as _block
from .build_base import _free as _free
from .build_base import _hand_back as _hand_back
from .build_base import _held as _held
from .build_base import _holding as _holding
from .build_base import _inside as _inside
from .build_base import _kept_host as _kept_host
from .build_base import _lead_age as _lead_age
from .build_base import _leave as _leave
from .build_base import _members as _members
from .build_base import _open_run as _open_run
from .build_base import _pull_url as _pull_url
from .build_base import _pull_waits as _pull_waits
from .build_base import _ran_on as _ran_on
from .build_base import _refuse_in_lane as _refuse_in_lane
from .build_base import _repo_refusal as _repo_refusal
from .build_base import _resumes as _resumes
from .build_base import _rides as _rides
from .build_base import _riding as _riding
from .build_base import _route as _route
from .build_base import aboard as aboard
from .build_base import beat as beat
from .build_base import beside as beside
from .build_base import branch as branch
from .build_base import branch_run as branch_run
from .build_base import briefed as briefed
from .build_base import design_left as design_left
from .build_base import design_waits as design_waits
from .build_base import dispatcher_beat as dispatcher_beat
from .build_base import dispatcher_gone as dispatcher_gone
from .build_base import dispatcher_refusal as dispatcher_refusal
from .build_base import dispatcher_why as dispatcher_why
from .build_base import draft_design as draft_design
from .build_base import finished_seconds as finished_seconds
from .build_base import github_repository as github_repository
from .build_base import hand_park as hand_park
from .build_base import held as held
from .build_base import hub_host as hub_host
from .build_base import item_host as item_host
from .build_base import kin as kin
from .build_base import lane_hosts as lane_hosts
from .build_base import lane_of as lane_of
from .build_base import lane_waits as lane_waits
from .build_base import mine as mine
from .build_base import mismatched_build as mismatched_build
from .build_base import open_question as open_question
from .build_base import open_runs as open_runs
from .build_base import park as park
from .build_base import parked_why as parked_why
from .build_base import parks as parks
from .build_base import paused as paused
from .build_base import picked as picked
from .build_base import pull_url as pull_url
from .build_base import register as register
from .build_base import riders as riders
from .build_base import rides as rides
from .build_base import run as run
from .build_base import run_host as run_host
from .build_base import run_spent as run_spent
from .build_base import stop_step as stop_step
from .build_base import unmanaged as unmanaged
from .build_base import unpark as unpark
from .build_base import waiting_on as waiting_on
from .build_base import waits as waits
from .build_base import worded as worded
from .build_base import work_elsewhere as work_elsewhere
from .build_base import work_kind as work_kind
from .build_base import write as write
from .build_claim import _BEAT_RESULT as _BEAT_RESULT
from .build_claim import LOAD_FACTOR as LOAD_FACTOR
from .build_claim import MACHINE_CLAIMANTS as MACHINE_CLAIMANTS
from .build_claim import _bundle as _bundle
from .build_claim import _model as _model
from .build_claim import _refuse as _refuse
from .build_claim import _requeue_beat_blocked as _requeue_beat_blocked
from .build_claim import _slots as _slots
from .build_claim import _stranded as _stranded
from .build_claim import area_rounds as area_rounds
from .build_claim import budget_minutes as budget_minutes
from .build_claim import build_model as build_model
from .build_claim import builder_load as builder_load
from .build_claim import bundle_max as bundle_max
from .build_claim import bundle_max_low as bundle_max_low
from .build_claim import bundle_of as bundle_of
from .build_claim import bundle_plan as bundle_plan
from .build_claim import bundled as bundled
from .build_claim import claim as claim
from .build_claim import designs as designs
from .build_claim import eligible as eligible
from .build_claim import health_failed as health_failed
from .build_claim import hold_key as hold_key
from .build_claim import hold_until as hold_until
from .build_claim import load_cap as load_cap
from .build_claim import machine_cap as machine_cap
from .build_claim import mechanical as mechanical
from .build_claim import mechanism as mechanism
from .build_claim import named_files as named_files
from .build_claim import over_load as over_load
from .build_claim import overload_fallback as overload_fallback
from .build_claim import pickup as pickup
from .build_claim import pickup_off as pickup_off
from .build_claim import pickup_state as pickup_state
from .build_claim import rate_hold as rate_hold
from .build_claim import release_stale_claims as release_stale_claims
from .build_claim import repo_cap as repo_cap
from .build_claim import risk as risk
from .build_claim import room as room
from .build_claim import room_for as room_for
from .build_claim import set_pickup as set_pickup
from .build_claim import shared_files as shared_files
from .build_claim import stop_on_blocks as stop_on_blocks
from .build_claim import unclaimed as unclaimed
from .build_claim import unread as unread
from .build_closed import CLOSED as CLOSED
from .build_closed import closed_items as closed_items
from .build_closed import closed_with as closed_with
from .build_closed import press_items as press_items
from .build_closed import queued_fresh as queued_fresh
from .build_lane import BOUND as BOUND
from .build_lane import LANE_PENDING_CAP as LANE_PENDING_CAP
from .build_lane import _last_builds as _last_builds
from .build_lane import _rebuild as _rebuild
from .build_lane import _sent_back as _sent_back
from .build_lane import _waiting as _waiting
from .build_lane import branch_slices as branch_slices
from .build_lane import changed_paths as changed_paths
from .build_lane import crowded_lane as crowded_lane
from .build_lane import delivery_hold as delivery_hold
from .build_lane import draft_pull as draft_pull
from .build_lane import enqueued as enqueued
from .build_lane import enqueuing as enqueuing
from .build_lane import lane_failed as lane_failed
from .build_lane import lane_failed_start as lane_failed_start
from .build_lane import lane_fix as lane_fix
from .build_lane import lane_fix_check as lane_fix_check
from .build_lane import lane_holds as lane_holds
from .build_lane import merged as merged
from .build_lane import names_path as names_path
from .build_lane import outside_rebuild as outside_rebuild
from .build_lane import pull_merged as pull_merged
from .build_lane import queue_again as queue_again
from .build_lane import ready_slices as ready_slices
from .build_lane import reattach as reattach
from .build_lane import take_over as take_over
from .build_paused import STOP_MARK as STOP_MARK
from .build_paused import hold_unstarted as hold_unstarted
from .build_paused import is_paused as is_paused
from .build_paused import lifted_pauses as lifted_pauses
from .build_paused import limit_said as limit_said
from .build_paused import paused_repos as paused_repos
from .build_paused import set_paused as set_paused
from .build_paused import still_running as still_running
from .build_paused import stop_marked as stop_marked
from .build_paused import stop_of as stop_of
from .build_paused import stop_said as stop_said
from .build_queue import _blocking_run as _blocking_run
from .build_queue import _build_blocked as _build_blocked
from .build_queue import _item as _item
from .build_queue import _part as _part
from .build_queue import _pressed_rides as _pressed_rides
from .build_queue import _queue_members as _queue_members
from .build_queue import _rebuild_since as _rebuild_since
from .build_queue import _retry_row as _retry_row
from .build_queue import _retry_takes as _retry_takes
from .build_queue import _send_back as _send_back
from .build_queue import _split_holds as _split_holds
from .build_queue import blocked_members as blocked_members
from .build_queue import drop_committed as drop_committed
from .build_queue import drop_plan as drop_plan
from .build_queue import drop_release as drop_release
from .build_queue import drop_reserve as drop_reserve
from .build_queue import drop_writes as drop_writes
from .build_queue import lane_said as lane_said
from .build_queue import left as left
from .build_queue import left_mark as left_mark
from .build_queue import left_out as left_out
from .build_queue import parked_finding as parked_finding
from .build_queue import queue as queue
from .build_queue import queue_row as queue_row
from .build_queue import queued_members as queued_members
from .build_queue import retry as retry
from .build_queue import retry_state as retry_state
from .build_queue import split as split
from .build_queue import split_held as split_held
from .build_queue import split_left as split_left
from .build_reap import DOUBTS as DOUBTS
from .build_reap import GONE as GONE
from .build_reap import HELD as HELD
from .build_reap import UNSURE as UNSURE
from .build_reap import Probe as Probe
from .build_reap import _blocked as _blocked
from .build_reap import _reap as _reap
from .build_reap import _release as _release
from .build_reap import _settle as _settle
from .build_reap import abandon as abandon
from .build_reap import alive as alive
from .build_reap import descendant_groups as descendant_groups
from .build_reap import end as end
from .build_reap import kill_group as kill_group
from .build_reap import reap as reap
from .build_reap import verdict as verdict
from .runner import ALONE as ALONE
from .runner import OWNING as OWNING
from .runner import restoration_pending as restoration_pending
from .ship import this_host as this_host
from .writes import now as clock  # noqa: F401 -- callers outside the family read build.clock
from .writes import set_attributed_setting as set_attributed_setting
from .writes import set_setting as set_setting
