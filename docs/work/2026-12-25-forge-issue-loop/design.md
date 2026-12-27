---
title: An outside issue becomes one planning item, and closing the item closes the issue
created: 2026-12-25
item: sd:15778
branch: feat/sd-15778
---

# Design — forge-issue-loop

The operator asked for this on 2026-12-24: a job that turns filed GitHub issues into sd items,
closes the issue with the relevant information when its item closes, and can take another repository provider.

## Problem

Issues are on for the public repositories, and the hourly `sd shadow sync` stores each open one.
Nothing turns a stored issue into work: the operator maps each by hand from Today's intake list.
Nothing tells the reporter what happened: a done item leaves its issue open until someone closes it by hand.
Every tracker call in the library names GitHub, so a second forge would mean a second copy of each caller.

## Approach

One module, `lib/sd_db/forge.py`, holds the loop and the one provider interface.

- **Provider.** A class per forge with `viewer`, `issue`, `comment`, `has_comment`, `close` and two url builders.
  `PROVIDERS` maps a remote kind (`repos.parse_remote`) to its class. `GitHub` is the one entry, over `gh api`.
  A second forge is one class, one `PROVIDERS` entry and a remote kind `parse_remote` names.
  Listing stays the collector's: the sync stores the open issues, and the loop reads `shadow`.
- **Policy.** A fourth `policy.issues` word, `file`, beside `off`, `read` and `ask`. It grants what `ask` grants,
  and the loop. The policy is read again before each issue's writes: a repository switched away from `file`
  during a run gets no further item, comment or close. A comment and its close are one issue's writes.
- **Intake.** For a `file` repository, each open third-party issue no item carries (`repos.intake_issues`, read
  unscoped: `issues_scope` is what a page lists and holds no issue back) becomes
  one `task` item: status `planning`, ref `github:<owner>/<repo>#N` under source `task-ref`, and one note that
  holds the issue's title and body between `untrusted.wrap`'s outside-text marks. The ref is what Queue's External
  filter reads, so the item stays out of the default queue. At most 20 issues a run; the rest wait and are counted.
  The operator's own issue is no intake: a `shadow` row marked `filed` is skipped before any read, and an issue the
  forge says the signed-in user opened is skipped after it. A failed read of who is signed in files nothing.
  A skip is remembered on the `shadow` row, in columns that exist: `filed = 1` for the operator's own issue,
  `state = 'closed'` for one the forge says is closed, `kind = 'pull'` for a pull request. Each takes the row out
  of the next run's selection, so twenty skipped rows cannot hold an outside issue back for more than one run.
  An issue that was transferred answers from its new repository, under the old number or a new one. The provider
  decides that first, from the answer's own url: an issue or pull-request url of another repository is `moved`,
  whatever else the answer says, and its old row is settled closed too. A url that is no such url, or the asked
  repository's with another number, is unknown. `reply_shapes` in `tests/sd_db/test_forge.py` is the table.
  A sweep that names no `filed` value keeps the mark (`upsert_shadow`). A failed read is unknown and is not
  remembered: it is reported each run until the collector settles the row.
- **Close-back.** For a done item that intake filed (`fields.forge.intake`), the loop posts one comment and
  closes the issue: `completed`, or `not_planned` for a cancelled item. The comment says the outcome, the item's
  hand-written reason, and the pull requests and commits of the item's own delivery record in that repository:
  the `Code delivery <pull request> at <commit>` note `sd-ship` writes for each verified merge, which
  `sd task show` prints as "delivered by", and the commit the move to done names. A pull request is linked when
  the forge's synced rows hold it as a merged one of that repository. While they do not hold it yet, the close
  waits for the next sync and the run names the pull request (sd:15831). A delivery older than 90 days holds
  nothing: the nightly prune drops such a row. No branch name and no closing reference is
  read. A train member's record names its own pull request, which GitHub merges when the train lands and which
  holds its review; the train's pull request is not linked. A delivery in another repository links nothing here.
  The issue is read first: one that moved to another repository gets no comment and no close, and the item
  records the move (`fields.forge.close.state` = `moved`, and a note). A number the forge says is a pull request
  gets none either, and the item records `pull` (sd:15834).
  The clauses the machine adds to a close reason (`resolved open notes 12`, `kept open notes 9`, `waived: ...`) are
  no part of it, with or without a reason before them. An item with no reason and no link gets the neutral line.
- **Public-safety check.** The caller passes `check(slug, text)`. The pack's verb passes the dashboard's
  `issue_filing.comment_findings`: File issue's rules, with the branch, worktree and folder names of every
  registered checkout of the repository, and the leak guard's scan. A remote may have several checkouts, and a
  name private in any of them is private. No registered checkout, or a branch or worktree listing that fails in
  any of them, is a finding, not a pass. File issue's own preview says so beside the text and blocks nothing: that
  text is the operator's to read. The repository's own public name is the one name that is never private, as a
  folder or a branch: its pull-request and commit links carry it. A main checkout in a folder of another name
  keeps that name private. Names and text are compared in one form (`_fold`): NFKC, the form `normalized` gives
  the text so a full-width or decomposed spelling reads as what a reader sees, then full case folding, then NFKC
  again, since a fold can leave a sequence that composes. `straße` and `STRASSE` are one name. Unicode's default
  folding keeps the Turkish dotted and dotless i apart from the plain one; no locale rule is added. Where the
  sanitizer strips, a match is mapped back to its span in the text as given and removed whole. A plain name's
  ASCII boundary (`github` keeps its tail) is read in the text as given, so `ß` beside a name is no letter of a
  word though it folds to `ss`. The comment is
  checked as a reader sees it and as written, and is posted as written.
  Nothing changes the text between the check and the post. A reason over 1,000 characters is checked complete,
  then as shortened, and is said only when both pass: a cut can leave the first part of a private name. The text
  posted is the last string the check read, plus the loop's own mark, a comment line with a random token.
  The whole comment is checked, then the comment without the reason. What still fails, or a missing check, posts
  one neutral line with no item text. The issue closes either way. What was held back and why is recorded in
  `fields.forge.close.held`, in the item's closing note and in a `held:` line of the run; none of them quote the text.
- **Verb and job.** `sd shadow sync` runs one pass after its per-tracker syncs, under the shadow-sync lock.
  `--max-requests` and `--max-seconds` bound the pass's own forge calls, as they bound each tracker's (sd:15827).
  They are read before each issue but the first, not inside one: a close cut short would be cut at the same call by
  each retry, and so would the read of who is signed in. Each pass starts at a random entry, of the two phases and
  of the issues in each, so one that fails each time keeps no other waiting for ever. No cursor is stored.
  A recovery run (`--since`, `--until`) skips it. The existing hourly hub job therefore runs it:
  no new verb, no new job, no change in the system repository. `shadow_sync.sync` still closes nothing.

This reverses two recorded rulings, on the operator's request of 2026-12-24.
Note #34749 said an agent never writes an issue unasked: `file` now writes a comment and a close with no approval,
only on an issue the loop itself filed an item for. `auto` stays refused.
"Managed repositories use no GitHub issues" still holds for the `channels` issue source, which this leaves alone;
it no longer holds for intake, since a managed repository set to `file` takes its outside issues as items.

Rejected: a new `sd issues` verb with its own cron job. It adds a command, a job file, a machine-setup line and a
second lock for a step that must follow the sync anyway.
Rejected: a library that imports the dashboard's sanitizer. The library cannot depend on the dashboard package,
so the check is an argument, and no argument means the neutral line.
Rejected: a new state kind for the close steps. The item's own `fields.forge` holds them, beside its close receipt.

## Non-goals

- No GitLab or other provider now, and no new remote kind in `parse_remote`.
- No label, assignee, milestone or reopen sync. A reopened issue is a new sighting only once its item is gone.
- No close-back for an item the operator mapped by hand: only items intake filed carry the mark.
- No second close when a closed item is reopened and done again.
- No change to any repository's policy row. The operator turns `file` on per repository.

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| Intake read | Nothing | The issue read fails or answers another issue | Reported; no item; the next run reads it again | `TheIntake.test_a_failed_read_files_nothing_and_the_next_run_files_it` |
| Intake file | Item, its outside-text note and `fields.forge.intake`, one transaction | The process stops before the commit | The transaction rolls back; the next run files it once; the unique `(source, external_id)` index refuses a second item | `TheIntake.test_a_run_stopped_between_the_read_and_the_write_leaves_nothing_and_the_next_files_once` |
| Intake viewer | Nothing | The read of who is signed in fails | Reported; no issue is filed this run; close-back still runs; the next run reads it again | `TheIntake.test_an_unknown_signed_in_user_files_nothing` |
| Intake skip | The `shadow` row's `filed`, `state` or `kind`, one statement | The write fails | Intake stops and the error is reported beside the items it filed; close-back still runs; exits 1 under `--strict`; the row is read again next run (sd:15832) | `TheIntake.test_a_database_failure_during_intake_reports_the_items_filed_and_runs_close_back` |
| Close read | Nothing, or `close.state` = `moved` or `pull` and a note, one transaction | The read of the issue, or of the item's own rows, fails | Reported under that read's name; no comment and no close; the next run reads again | `TheCloseBack.test_a_failed_read_before_the_comment_posts_nothing`, `test_a_failed_database_read_is_named_as_that_read_and_posts_nothing`, `test_a_transferred_issue_gets_no_comment_and_no_close`, `test_a_pull_request_gets_no_comment_and_no_close` |
| Close wait | Nothing: the delivery's pull request is not stored as merged | The sync never stores it | The run names it each time under `skipped:`; `sd shadow sync --since <before the merge>` stores it; the next run closes | `TheCloseBack.test_a_delivery_whose_pull_request_is_not_stored_waits_for_the_next_sync` |
| Read of an issue or the viewer | Nothing | The pass spent its request or time budget | No call; the pass stops and says so, exits 1 under `--strict`; the next run goes on. The first issue is always read, and an issue already read finishes: at most four calls over | `TheGitHubProvider.test_a_pass_that_spends_its_budget_stops_and_the_next_goes_on`, `test_the_smallest_budget_files_one_issue_and_closes_one_in_a_pass`, `test_no_row_that_fails_each_time_keeps_the_rest_waiting_for_ever` |
| Any close record | `fields.forge.close`, read and written in one write transaction | Another writer commits an edit of the item's `fields`, an area say, while the loop records a step | The edit lands before the loop's read or after its write, never between: both stand | `TheCloseBack.test_an_edit_committed_while_the_close_is_recorded_is_not_lost` |
| Close intent | `fields.forge.close` = `commenting` with the comment's token, and the outcome and hold of the comment about to post, written before each post | The process stops before the post | The next run finds no comment with the token and posts under the same token; the close says the outcome of the comment that landed (`test_a_comment_posted_again_and_its_close_say_the_same_outcome`) | `TheCloseBackResumes.test_a_run_stopped_before_the_comment_posts_it_under_the_recorded_token` |
| Comment | The forge's comment, marked with the token | The post fails, or its answer is lost | Unknown, so the next run searches the issue's comments for the token before it posts; a failed search posts nothing | `test_a_failed_comment_is_reported_not_recorded_closed_and_retried`, `test_a_comment_whose_answer_was_lost_is_found_by_its_token_and_not_posted_twice`, `test_a_failed_search_for_the_comment_posts_nothing` |
| Commented | `close.state` = `commented` | The process stops after the post, before the record | The next run finds the token and posts none | `test_a_run_stopped_after_the_comment_finds_it_and_posts_none_again` |
| Close | The forge's issue state | The close fails, or its answer is lost | Reported; never recorded closed; the next run closes again with the first attempt's reason and no second comment | `test_a_failed_close_is_reported_not_recorded_closed_and_retried_without_a_second_comment`, `test_a_close_whose_answer_was_lost_is_closed_again_and_then_recorded` |
| Closed | `close.state` = `closed` and a note, one transaction | The process stops before the commit | The next run closes the closed issue again, which changes nothing, then records | `test_a_close_whose_answer_was_lost_is_closed_again_and_then_recorded` |

The resume tests are in `tests/sd_db/test_forge.py`, class `TheCloseBackResumes` unless named.

## Acceptance criteria

- [ ] `make test SUITE="tests.sd_db.test_forge tests.test_sd_shadow"` passes with 0 failures.
- [ ] A `file` repository's open issue becomes one `planning` item; a second run files none.
- [ ] A `read` or `ask` repository gets no item and no forge call.
- [ ] A done item closes its issue as completed with one comment; a cancelled one as not planned.
- [ ] A comment that fails the check holds the neutral line and none of the item's text, and the item says so.
- [ ] An issue the operator opened is never filed, and a `file` repository asks about an agent's issue update.
- [ ] A failed comment or close exits 1 under `--strict`, records nothing closed and is retried.

## Risks

- A stranger's text enters the work queue. Accepted: the item is `planning`, never `ready`, never built without the
  operator; the text sits in a note between outside-text marks; the title is cut to one line of 200 characters.
- A comment publishes text. The check is the one File issue uses; a failed, missing or raising check posts the
  neutral line. What ties a pass to its subject: the check reads the exact text posted, for the repository it is
  posted to, and names the other registered repositories and that checkout's branches and worktrees as private.
- A renamed repository whose registered remote still holds the old name reads every issue as `moved`. Accepted:
  it fails closed, and the remote is the operator's to update.
- A second registered checkout of a `file` repository that this machine does not hold cannot be listed, so every
  automatic comment there is held to the neutral line. Accepted: it fails closed, and the hold names the cause.
- Who the operator is comes from the forge's signed-in user, per run. A run under another login would file the
  operator's issues. Accepted: the hub's `gh` is the operator's, and the `filed` mark covers the issues it knows.
- A close is tied to its issue by the item's own row: `fields.forge.intake`, which only intake writes, and the ref,
  whose repository must be a `file` repository now. A done item with the same kind of ref and no mark is left alone.
- The hourly job runs `--strict`, so a forge outage fails the job's run until the forge answers. Accepted: that is
  the report the operator asked for, and the sync's own rows and cursor are written before the pass.
- Two machines cannot both run it: the pass holds the shadow-sync lock, which is the hub's alone.
- A reason the operator writes can name private things the rules do not know. Accepted, as for File issue: the
  privacy-pattern file is the operator's list, and the scan must pass.
