# Triage

Run when the operator says "triage" or "park review".
Triage every stalled, suggested or advisory item in this repo and its companion repos, then queue a build for each one that ends up ready.
Budget: about 45 minutes. Follow `references/decide-ask-record.md` to decide, ask, record and report; this run's tag is `triage`.
With no operator present, file each question as that file says and answer none; run no lane retry and no adjudication: note the exact next action on that item, leave it as it is, and list it in the report under "needs a session".

0. Report what the previous triage's items became, as that file says.
   The press, not this run, picks what a build queues: a Retry takes a whole bundle of the item's repository, and not always the bundle of the item's last build. So name no bundle: step 1 reads the open question notes of every planning, ready, blocked or parked item of each repository, and one open question on any of them holds every press in that repository until the operator answers it. A repository whose read failed is held too. This holds for every press below, park review included.

1. Collect
   - every planning, ready or blocked item, each with its open question notes;
   - every open followup, with its due date and its `waits on:` line: `sd store items --open --kind followup --belongs-to <repo>` for each repo, every row;
   - every suggested item, the dashboard Queue's Suggested rows: in `sd today --here --all`, the `Queues` rows whose Queue is `ready`, the items due today or before, `Planned` and `Unscheduled`;
   - every parked item, with its open question notes: `sd store items --parked --belongs-to <repo>` for each repo, plus blocked items whose reason says Parked.
     Read every row, never cut by `head`: one cut list hid parked items from a triage;
   - every build in `sd builds list` for these repos that is blocked, cancelled, or running with no recent beat;
     a build whose reason says `enqueued no commit with a` or `no commit carries` the item's `Closes: sd:N` trailer means the item left its bundle; a blocked one may ride an uncited commit, so rule it once that lane entry lands, and a cancelled one sets the item ready again: read its builder's report note and its last decision note, which often say it is already fixed, waits on another item, or holds an operator ruling;
   - every failed lane entry: in `sd today --here --all`, each `Queues` row with Queue `lane` and State `failed` or `skipped`, with its reason, code and step from `sd-ship lane list`, run in that repo's checkout.
     Read the Queues table and the lane, not each item's last note: the lane notes a stopped entry as a comment on a hub-hosted lane and as an open action note on any other, and either can sit behind a later note;
   - every open review advisory: the weekly "Open review advisories" items and any advisory finding a review report names but no item holds yet;
   - every filed advisory item, kind advisory: each open item whose ref starts with `advisory:`, in this repo and its companion repos.
     List them with `sd store items --open --belongs-to <repo> --json` for each repo and keep a row only when its `external_id` field starts with `advisory:`: that field holds the ref, and `--grep` reads titles, bodies and notes, not it.
     They also show as Unscheduled suggested rows, but two triages worked only the Blocked and question lists and skipped ten of them;
   - everything that waits on the operator: open question notes, the Decisions rows in `sd today --here`, and any question this run raises.
     Count the review questions and scores in its `+N review questions wait` line for the report, and leave them to the dashboard's Review page: a review batch's questions are labelled there, not answered by this run.

2. Decide, for each one. Read why it stopped and what it waits on.
   A repository with an open question waits for step 4: queue no build in it until the operator answers,
   then decide its items here as below: an answered item that failed review or a build is still retried, never set ready.
   - Nothing it needs is missing (the item it waits on is done, the date has passed, the measurement now passes), and no operator keep-parked ruling in its notes and no operator pause of its repository (`sd builds pickup` lists them) holds it: unpark it if parked (`sd task edit N --unpark`), and set it ready (`sd task status N ready`).
     Add `--if-revision <revision>` to the item's first write, the `revision:` line of the `sd task show N` you decided from:
     a refusal means the item changed since, so read it again and decide again.
   - Every planning item a build can finish unattended, suggested or not, with no failed review or build and no hold its notes or fields name (a future date, a measurement, a waits-on item it lacks, an operator ruling to wait): set it ready (`sd task status N ready`), with `--if-revision` as above, so step 3 builds it.
     Record its holds first: a waits-on item that a note names, or a lane or building branch its change touches, goes on with `--blocked-by` before the ready move, or auto-pickup can take it in between; name every item `sd task show N` lists under `waits on:` plus the new one, as `--blocked-by` replaces the set.
     Each write moves the revision: take `--if-revision` from the `revision:` line the last write printed.
     In a repository step 0 holds, set nothing ready until step 4's answers: auto-pickup takes a ready item without that hold.
     A build can finish it when it has a concrete acceptance check, a runnable kind (code or docs in a repository, not a chore or an outside party's step), no open question and no new spend,
     and its repository runs on this machine's lanes, is not paused by the operator, and its `runner_merge` is not `manual` (`sd db repo list`).
     One that lacks only the acceptance check: draft one from its title, its notes and the code it names, a falsifiable test a builder can write fail-first,
     record it with `sd task note N 'Check: <the check>. Reason: <reason>' --kind decision` as a routine ruling for the report's veto table, then set it ready.
     The note moves the item's revision: take `--if-revision` from the `revision:` line the note write prints, not the earlier read.
     The note is where the check lives, as the builder reads it with `sd task show N`: a body edit refuses every kind but task and followup.
     One whose only hold is an unfinished waits-on item is set ready too, its `waits on:` line kept: no press or auto-pickup builds it before that item is done, and auto-pickup takes it once it is; the one exception is a queued written design, which rides the item's bundle, so the two build together.
     Leave planning only an item with an open question, new spend, an operator-only step, a date or measurement hold, or no runnable kind, with a note naming which; auto-pickup takes ready items only.
   - It failed review or a build: fix it or split it, then retry it with `sd builds build N`, the dashboard's Retry.
     Setting it ready first starts no fresh build: while its last build kept a worktree, the press resumes that build on its old branch, and `--closed` refuses it.
     To drop the old work, press it with a finding: `sd builds build N --finding "drop the old work, start from main"`.
     Past round 3, or parked or blocked by the round cap, record fix, file or reject for each build or review blocker with `sd task note N "<fix, file or reject: reason>" --kind decision`; a fix covers the instance reported.
     A note alone does not reach the next review: for each reject, ask in that note that the builder record it with `sd-ship adjudicate` at the reviewed head.
     A build past round 3, counted over all its runs and lane passes, files a round-cap question and Retry refuses until it is answered: record the ruling as that question's answer, as `references/decide-ask-record.md` says, one line per blocker, `N: fix|file|reject - reason`; any other form is refused.
     A lane blocker, found by the lane's prepare review, is yours to fix or reject: never file it or retry the build, as the next prepare finds it again.
     Reject it with `sd-ship adjudicate` at the head the lane reviewed, as `skills/sd-ship/references/adjudication.md` in the sd-workflow checkout says, then run `sd-ship lane retry N`:
     the lane reads that record, not a note, and refuses `unruled_blockers` until each blocker has one.
     `sd-ship -C <worktree> adjudicate --item N --json`, with no flag, returns the open blockers with their digests, for a lead review and a lane review alike.
     A lead review's blocker is rejected the same way, at that review's head, before the branch is queued: `lane enqueue --build` refuses a build with no passing lead review.
     A lane retry merges main first, so the head moves and the same finding returns with a new digest: reject it again at the new head, citing the first rejection.
     Before you fix or reject a blocker, write its failing test: a test that passes with no fix is the evidence for a reject.
     Fix it as a commit on a new head, pass `sd-review` there, then queue it again with `sd-ship lane enqueue --build <build>` for a build, which reads its items, worktree, title, body and lead-pass head and refuses `head_moved` past that pass (add `--expected-head <sha>` for a lead fix commit), or `sd-ship lane enqueue --item N --item M ... --title "<title>" --body-file <file> --expected-head <sha> --deliver` for a hand branch.
     In the long form, give one `--item` per member the lane still delivers: the entry's `item` first, then each of its `closes`, as `lane list` shows the entry; a missing one refuses `closing_set_incomplete`.
     A member cancelled on its own out of the bundle stays in `closes`, but the lane refuses it with code `member_cancelled_alone`, its reason "sd:N was cancelled on its own out of the build bundle":
     leave it out, and never `lane retry` such an entry, as retry checks the saved `closes` again; build that member again to deliver it on its own branch.
     enqueue refuses a command with no delivery claim, and an earlier pull request of the item takes `--associate-only` in place of `--deliver`.
     After a lead fix commit, pass `sd-review` at the new head first: `--build` then queues that head. When `--build` still refuses, fix what its refusal names: the long form is for hand branches only, and skips a build's delivery holds.
   - A skipped lane entry, State `skipped`, stopped before any review, so it has no lane blocker to rule or adjudicate: read its code and reason in `lane list`.
     For `head_moved`, the worktree moved past the queued head: pass `sd-review` at the worktree's head, then queue it again with `sd-ship lane enqueue --build <build>`, or the long form for a hand branch.
     For any other code, do the fix its reason names.
   - A failed lane entry: read its reason and step in `lane list` for what stopped it, then handle it as a lane blocker, the rule above.
     A gate or merge failure with no review blocker: fix it as a commit on a new head and queue it again as above, or run `sd-ship lane retry N` when nothing in the branch needs to change.
     A failure with code `member_cancelled_alone` is the exception: never `sd-ship lane retry N`, which checks the saved `closes` again and refuses.
     Queue it again with `sd-ship lane enqueue --build <build>`, which leaves that member out, or the long form without it.
   - A build whose item left its bundle: act on what its notes say. Close an item a builder found fixed only once the fix is on the default branch, citing the squash commit there (`sd task status N done --reason "<fix and where it landed>"`).
     The lane squashes, so a branch commit's sha never reaches the default branch, and a satellite lane may have merged it: fetch the default branch first (`git fetch origin`); if the fetch fails, set the item planning as below and decide it on the next run, as Build queues every ready item; then read the change itself there, the lines or the test the builder's note names (`git show origin/main:<path>`), and find its squash with `git log origin/main -- <path>`; never look for the branch sha.
     A fix still on a bundle branch, in the lane or building, is not landed: that bundle may fail or drop it, so set the item planning (`sd task status N planning`) with a note naming the bundle's lead: auto-pickup takes ready items only, and a wait would clear and build it the moment that lead is done, or never, as a merge can leave the lead out and a cancel never finishes it.
     Once that bundle has left the lane and stopped building, merged, failed or cancelled (`lane list`, `sd builds list`), close the item only once the default branch holds the fix itself, read the same way, and set it ready to build only when it does not: a later triage decides it by this rule, not as a suggested planning item.
     When its notes name another wait, add it with `--blocked-by`, naming every item `sd task show N` lists under `waits on:` plus the new one, as `--blocked-by` replaces the set; press it again once its ruling allows a build; cancel the build once its item is closed or rides another bundle.
   - An item that waits on an unfinished item with no `waits on:` line: add it with `--blocked-by`, so no press builds it early.
     An item whose `waits on:` items are all done builds as it is: no edit needed.
   - A stale build: retry it with `sd builds build N` if its item is still wanted; if the item is done or superseded, cancel it with `sd builds cancel <build> --if-revision <revision>` and put the reason in `sd task note N "<reason>"`.
     `<revision>` is the build's `revision` in the `sd builds list --json` you decided from: a refusal means it changed since, so read it again.
     Cancel only a build whose run has ended or lost its beat: cancelling one member of a running bundle stops and parks the whole run.
     A member of a live bundle waits for its run to end, with a note naming that run.
   - A filed advisory item: if it touches a branch still in the lane or building, it waits on that item: `sd task edit N --blocked-by K ... --blocked-by M`,
     naming every item `sd task show N` lists under `waits on:` plus M, as `--blocked-by` replaces the set.
     One that waits on nothing is decided as a planning item above: set ready and built in step 3, or left planning with a note naming what it lacks.
   - An advisory finding no item holds yet: file it as an item for the repo's next PR, with that file's filing command and `--ref advisory:<date>:<slug>`, or close it with a reason a reader can check. Never treat one as a blocker.
   - It waits on a reply to a nudge (a Slack DM or channel, a mail thread): read every message since the nudge, top-level and in threads, before you call it unanswered.
     In Slack, read the conversation with `slack_read_channel`, `oldest` set to the nudge's timestamp, then each thread it shows: a top-level DM reply sat unread 14 days while two triages read only the nudge's thread.
     A reply found: note it on the item with its link, then decide the item again.
   - A ruling that starts `Taken unasked:` was reversed and its question has a new answer: carry out the ruling's `Undo:` line first, then act on the new answer. The ruling was recorded before its step, so before the Undo, check that the state its line names is the state now; if it is not, the step never ran or something changed it since: note that on the item and skip the Undo.
   - It waits on the operator: add it to the questions for step 4.
     A step only the operator can do (an interactive login, a password, a TTY, credentials only they hold) is no build:
     make it a followup (`sd task edit N --kind followup`), which neither a press nor auto-pickup builds.
   - An open followup, one this run made included: one a builder can do becomes a task (`sd task edit N --kind task`), then is decided as a planning item above.
     First set a ready one to planning (`sd task status N planning`), or auto-pickup takes the new task before its holds are read. Bind the first write with `--if-revision` as above.
     Any other followup says who does the step, and has a due date or a waits-on item; one with neither a date nor a wait gets one or is closed: `sd task edit N --due <YYYY-MM-DD>`, `sd task edit N --blocked-by K`, or `sd task cancel N --reason "<reason>"`.
   - Otherwise: leave it as it is, with a note naming what it still waits on: an item, a date, a measurement, or the operator.

3. Build
   Run `sd builds build N` for every ready item, including items that were ready before this run.
   A ready item whose last build left it out of its bundle is decided by step 2 first: its builder may have found it fixed.
   Press nothing in a repository that step 0 holds: step 4 asks first, then builds there.
   Filter on no list of builds first: the press refuses an item it cannot build, such as one already building, and writes nothing.
   Press each item alone, one `sd builds build N` per item: a press that names several refuses them all when one waits, and builds none.
   Report a refusal as that item's state.
   A load over the limit does not stop a press: the build queues and starts when the load drops.

4. Ask
   Ask the open question notes and Decisions rows, oldest first, as that file says; the review questions stay on the dashboard's Review page.
   When the answers leave a repository no open question, decide its waiting items again as in step 2, so a failed item is retried and never set ready, then build them as in step 3.
   Before that, read its open question notes again: the read before the asking is older than the answers, and only a question whose answer is recorded, as that file says, stops holding.
   A repository with a question still open, or filed for the dashboard with no operator present, gets no build in this run: report each of its ready items as waiting on that question.

5. Report
   Open with one summary line before the table: `Advisories: <n> open; scheduled <n> (built or ready: sd:A, sd:B); waiting <n> (sd:C on sd:D); left <n>`.
   Then one table: item, kind (item, parked, build, lane entry, advisory, question), old state, park reason, new state, build, reason.
   Then an unstick table for every item of these repos that will not build tonight: item, holds on (a lane entry, an item, a round cap, a ruling, the load, the operator), the next action, who does it (lane, auto-pickup, this session, operator) and when, in the local zone.
   Order it so the lane entries that free the most waiting items come first.
   Under it, put the veto table, naming each advisory item left planning and why and each acceptance check this run drafted, and the line `RESULT: filed <n>, built <n>, asked <n>`.

## Park review

"park review" runs only the parked part of the triage above, for this repo and its companion repos, with the same tag, budget and shared file.
List them with `sd store items --parked --belongs-to <repo>` for each repo, plus blocked items whose reason says Parked; read every row, never cut by `head`.
Before any press, read the open question notes of every planning, ready, blocked or parked item of each repository, as step 1 does: step 0's hold needs them, parked or not.
For each, read why it was parked and what it waits on.

- If that item is done, that date has passed, or that measurement now passes, and no operator keep-parked ruling in its notes and no operator pause of its repository (`sd builds pickup` lists them) holds it: unpark it (`sd task edit N --unpark`), set it ready (`sd task status N ready`), and run `sd builds build N`; the press refuses an item already building, as in step 3.
  Bind the first write with `--if-revision <revision>`, as in step 2.
- If it was parked by a failed review or build: fix or split it, then retry its build with `sd builds build N`, the dashboard's Retry.
  Parked by the round cap: rule each build or review blocker as step 2 says, then retry it.
  A lane blocker among them: never file it or retry the build for it. Reject it with `sd-ship adjudicate`, then `sd-ship lane retry N`; or fix it on a new head, then queue it again with `sd-ship lane enqueue --build <build>`, or the long form for a hand branch, one `--item` per member the lane still delivers, as step 2 says.
- If it waits on a reply to a nudge: read every message since the nudge, top-level and in threads, as step 2 says, before you call it unanswered.
- If it waits on the operator: ask, as that file says, and build it only after the answer, decided again as in step 2.
- A repository that step 0 holds is asked first in every case, then built in. Before that, read its open question notes again: the read before the asking is older than the answers, and only a question whose answer is recorded, as that file says, stops holding.
- Otherwise: leave it parked, with a note naming what it still waits on.

End with a table: item, park reason, new state, build, reason; then the veto table and the line `RESULT: filed <n>, built <n>, asked <n>`.
