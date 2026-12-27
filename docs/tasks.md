---
title: Tasks and contributions
nav_order: 8
---

# Tasks and contributions

The task commands in detail, and the contribution records behind a pull request or an issue.

## Daily workflow in detail

A task a commit delivered closes with that commit named:
`sd task status 42 done --delivered-by <full-sha>`. The SHA is verified —
reachable from the checkout's default branch and carrying a
`Delivers: sd:42` trailer in the block `git interpret-trailers` reads — and
is recorded on the transition, so the history answers "what delivered this".
A `Closes: sd:42` trailer counts the same on the branch's first-parent line,
unless the merge was held for a moved base.
A fix that landed in another registered checkout adds
`--delivered-in <path>`: the commit is verified there, the transition names
that checkout, and the task keeps the checkout it was filed in.
A commit that states the trailer outside that block is refused by name rather
than reported as carrying none. An item that belongs to no checkout has no
default branch to verify a commit against, so `--delivered-by` on a
`followup` filed off every checkout is refused for
that reason and the item closes without it. A `followup` filed in a
registered checkout carries that checkout, but only a task's
move to done records a delivering commit, so the flag is refused there too,
on that second reason, and the item closes without it just the same.
A row worked on its own branch, as the build records it,
does not close plainly while no merge of that branch is recorded.
Name the merge with `--delivered-by`, or say why no pull request is needed
with `--reason`, which the transition records. A merge `sd-ship` recorded,
or a row on `main` or `master`, closes as before.

A task that repeats carries a rule:
`sd task add "File the weekly report" --due 2026-01-01 --recur FREQ=WEEKLY`.
The rule is an RRULE subset (`FREQ`, `INTERVAL`, `BYMONTH`, `BYMONTHDAY`, and
`BYDAY` weekdays on `WEEKLY`, or ordinal weekdays such as `2TH` or `-1FR` on
`MONTHLY` and `YEARLY`) and needs a due date. `--recur-anchor schedule`, the default, dates the next
occurrence from the last due date; `completion` dates it from the day the task
was done. Completing the task creates the next row and moves the rule to it,
and `sd task status` prints `next occurrence: #N · due D`, or `recurrence
ended:` with the reason when no next occurrence exists. The next row stays
out of `sd today` until its due date; `--recur-lead DAYS` brings it back that
many days earlier. Until then `sd store items` prints `opens D` on it, and its
read rows carry `scheduled` and `opens_on`. `sd task edit` takes the same three flags, and `--clear-recur`
stops the series. `sd_db` owns every refusal: the grammar, the anchor, the
lead, the due date and the kinds that may recur.

A row another source raises carries a reference to the occurrence that raised it:
`sd task add "repo-sync failed" --kind followup --ref job:repo-sync:42`.
A second add with the same reference refuses, names the row and its status,
and leaves the row as it was, done or open; `sd task edit` changes a row, and
the next run's failure names a new reference and files a new row.
`sd task show` prints the reference as `ref:`, and
`sd today --json` and every `--json` row carry it as `ref`. Only a task or a
followup takes `--ref`, and not with `--recur`.

`sd store items --open` lists the backlog, and `--here` narrows it to this registered checkout; `sd store item 42 --json` includes
history and a revision that edits can require with `--if-revision`.
Each `sd store items --json` row carries `status_reason`, the reason its latest status change gave, or null.
`sd task show 42` is an alias that prints the same thing.
`sd task cancel 42 --reason TEXT` closes a task or followup nobody will do,
with the `cancelled` receipt `sd work cancel` writes. Notes,
priorities, due dates and task status save directly to the database. GitHub
issues are optional external references, with their last successful sync shown
separately from local progress.

A planning folder names its task row with `item: sd:<id>` in its
`design.md`; the `work` kind is gone (migration 060 made each row a task).
`sd work deliver ID SHA --associated --reason TEXT` closes a task or
followup whose merge carried `Item:` without `Delivers:`; `sd work cancel`
cancels a writing piece. Neither writes a status file or opens a
bookkeeping pull request.

From the writing checkout, `sd writing list`, `sd writing readiness --piece
YEAR/slug`, and `sd writing stage` share the dashboard's writing controls.
Rows own every piece's stage; `sd writing verify` checks no file carries a
status line again. `list` and `verify` refuse a checkout with no `content/`
folder.
`sd writing promote ID` turns an idea row into a registered piece in the
current writing checkout, from its piece template. `sd writing adversarial`
runs the shared adversarial gate on a draft, and `sd writing reconcile` marks
`adversarial.md` or `research.md` current after a small revision. Once the
repository uses rows, routine stage, parking and metadata changes leave content
files untouched. See the writing pack's `.claude/reference/database-workflow.md`
for review evidence and recovery commands.

`sd jobs list` and `sd builds list` show operational state. Job retry and
cancellation require a recognized installed job and a fresh state check;
unsupported controls explain why they are unavailable. Retry also starts an idle
job, such as one with no calendar; its `label` reads "Run now" then. Cancelling a queued
build does not claim to terminate an independently running process.

## Contributions

Contribution metadata belongs to a Task in the shared database. It can exist
before a pull request. Filing the contribution preserves that item's ID,
notes, local evidence, and workflow status.

- `sd task contribution add "Upstream contribution" --file contribution.json --json`
- `sd task contribution edit 42 --file changes.json --if-revision ITEM_REVISION --json`
- `sd task contribution list --json`
- `sd task contribution show item:42 --json`
- `sd task contribution ack item:42 --event EVENT_ID --if-revision CHECKPOINT_REVISION --json`
- `sd task contribution dismiss github:https://github.com/OWNER/REPO/pull/123 --if-revision CHECKPOINT_REVISION --json`

Use `edit` to attach metadata to an existing Task. Use `sd store item 42 --json`
for its current item revision. A changes file is a UTF-8 JSON object, limited
to 64 KiB. Unknown fields, invalid dependencies, stale revisions, and invalid
local evidence refuse the operation. Duplicate JSON keys also refuse.

A contribution row carries exactly one identity: a `pull_url`, an `issue_url`,
a local clone plus branch, or an issue draft. A row carrying both `pull_url`
and `issue_url` is refused.

Unfiled branch work requires the local clone and branch. Supply the tested
commit and evidence group to record verified test results. Missing evidence
remains explicitly unverified. A filed contribution supplies `pull_url` or
`issue_url` instead of the clone and branch, and never both of them.

A branch changes file names `local_clone` (an absolute path), `local_branch`,
`tested_commit` (a full SHA) and `evidence`, a list of runs, each with `argv`
(such as `["python", "-m", "unittest"]`), `cwd`, `exit_code`, `commit`, `artifact`
(the log's absolute path) and `sha256` (the log's digest). It may add
`blocked_on` (a reason), `depends_on` (such as `[{"kind": "item", "item": 43}]`)
and `blocking_labels`.

Replace placeholders with actual evidence. Registration checks the branch
commit and evidence file hashes. Stored command arguments are data; registration
never executes them. Nonzero test results remain recorded as failures.

Filing needs a changes file such as
`{"pull_url":"https://github.com/OWNER/REPO/pull/123"}`.

An upstream issue is the same row with `issue_url` instead:
`{"issue_url":"https://github.com/OWNER/REPO/issues/123"}`. An issue you have
written up but not filed anywhere supplies `target_repo` (`owner/repo`),
`draft_title`, and `draft_path` -- an absolute path to the draft body with its
SHA-256 digest, re-checked on read the way evidence artifacts are, so the draft
that was reviewed is the draft that gets filed. All three are required
together. Filing it later preserves the item ID, its notes and its status,
exactly as filing a branch does. The word for that state is `draft`: "unfiled"
already means a contribution with no `pull_url`, which demands a clone and a
branch an issue draft does not have.

`depends_on` also accepts a merge dependency with `kind` and the exact PR `url`.
A release dependency uses `kind: "release"`, `repo: "OWNER/REPO"`, `tag`,
and `contains_pull`. An optional `package` object binds its `name` and `version`.
Merge alone does not prove release inclusion or package publication.
An unknown release requirement remains unresolved.
An issue dependency uses `kind: "issue"` and the exact issue `url`; it resolves
when that issue is closed as completed, or when a referencing pull request
merges. A close as not planned resolves nothing, because not planned is a
refusal rather than an answer. All dependencies must resolve
before the contribution becomes newly unblocked.

Each row's `attention_sources` identifies its checkpoint key, revision, and
event IDs. PR attention uses `github:https://github.com/OWNER/REPO/pull/123`;
issue attention uses `issue:https://github.com/OWNER/REPO/issues/123`;
dependency attention uses `item:42`. An issue draft has no second key: an
unfiled row lives under `item:ID` alone until it is filed. These checkpoints
have separate revisions.
Inspect the matching key with `show`, then acknowledge its explicit event IDs.
Repeat `--event` for multiple events from that checkpoint. A stale checkpoint
revision refuses acknowledgement. Acknowledgement does not erase source history
or claim that a notification was delivered.
