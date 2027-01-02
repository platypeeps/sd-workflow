# Current architecture

This page owns the current repository topology.
Git history preserves the retired designs and completed work records.

## Repository model

The repository owns one payload copy under `skills/`.
Nothing renders into this checkout.
`skills/paths.json` defines the installed skill set.
The installer enforces the skill set and enumerates commands from `bin/` at runtime.

The executable entrypoints live under `bin/`.
Each installed command links back to the serving checkout.
The installation receipt records owned command links and digest-vouched rendered files.
Run `python3 bin/sd_install.py --status` to inspect the current installation.
Run `python3 bin/sd_install.py --verify --json` for strict, read-only verification.
The strict check rejects receipt, source, rendered-file, command-resolution, and help-probe failures.

Canonical payload and Claude output retain `disable-model-invocation`.
Codex skills translate only this field into `agents/openai.yaml` policy; their Markdown bodies remain byte-identical.
The generated companion records the inverse boolean as `policy.allow_implicit_invocation`.
Absent markers preserve the source invocation policy.
Source interface and dependency metadata remain unchanged.
The adapter accepts plain block-mapping keys and lowercase invocation booleans.
It refuses quoted keys, aliases, flow policy mappings, duplicates, and conflicting invocation controls before rendering.
Invocation booleans cannot have indented continuation lines.
Generated policy files belong to the installation receipt and keep drift protection during removal.
A failed installation restores every unchanged render, generated policies included; concurrent changes stay untouched.
This narrow exception does not adapt Claude agents or OpenCode commands.

Agents render from `agents/sd-*.md` to `~/.claude/agents` only.

The installer does not edit shell configuration.
Bare command names resolve only when the selected installation directory is on `PATH`.

## The lane and gates

- A builder works in its own worktree and reports its commits.
- An unattended builder, and each of its fix rounds, starts without the operator's connected services: no Slack, mail, Jira or other MCP server (sd:16871). An item that needs one gets a question and is skipped.
- An item that names a `docs/work/<date>-<slug>/` design in its title or body adds a new mechanism, with no mark to set (sd:15879): it builds alone, and its build reaches no review until it carries a failure table.
  `sd-ship lane enqueue` refuses it the same way, for a lead's own branch and for `--build`: nothing is queued or pushed until the body or each design.md it names holds the table (sd:15858).
- Before the first build of a design its repository already holds, a fresh read-only agent reads it once (sd:16453). Its reading is a note on the build's lead item. Each question that would change the build is a question note there, all in one round, and the items go back to ready until you answer. An open question holds each fresh build of an item that names the design, and its answer reaches each such builder (sd:16479). A check with no answer says so in its note, and the build goes on. An item with no design, a later build of the same design and a branch that already holds work run no check.
- The lead reviews the branch with `sd-review`. The builder fixes each blocker, test first.
- A full review of a branch also reads the acceptance criteria of the items its commits name: the list, or with no list the table rows, in the item's design page, else the item text after `Done when:`, `Check:` or `Acceptance criteria:`. A criterion the code plainly misses blocks when a `Closes:` trailer finishes the item, and is advisory on a `Refs:` slice, unless it loses data or leaks a secret. A `Waive:` line in a decision note takes a criterion out. The report's `criteria` line says how many were sent (sd:16533).
- A research repository whose review declaration names a lens has the lane review a branch of markdown prose through that lens. The lead names it by hand, `sd-review --scope branch --lens research-brief`: a plain lead pass of such a branch does not stand for the lane's. No branch there is skipped as docs-only: a branch with code, an agent-steering file (one under an `agents` folder too), a skill, design or spec file, a `never_skip` path or any file that is not markdown gets the plain review. While the review declaration does not read, or git cannot list the branch, the review kind is unknown: prepare refuses, names the fault and spends no pass, and no recorded pass clears the merge.
  To set it, print the current declaration with `sd db repo declare PATH review`, add `"lens": "research-brief"` to that object, and declare the whole object back: the command replaces the declaration, so a key you leave out, such as `never_skip`, is dropped.
- The lead's next `sd-review` checks only the fix when the fix changes only the files the blockers name, tests or prose. Any other change, a merge of main, or a lane review since gets the full review again.
- When the commits since the lead's review change only design records, docs pages (`docs/**/*.md`) and READMEs, the lane reviews those commits alone, from the lead's pass and with its open blockers (sd:15846). An agent file (`CLAUDE.md`, `AGENTS.md`, a rule, a skill, an agent definition), a `never_skip` path, any other file, a rebase, a merge, a `--restart-review`, a no-item receipt or no lead review gets the full review. So does a lead review that selects a Copilot review, and that full review still carries its open blockers.
- Each reviewer's prompt lists the findings already rebutted, filed or parked on the branch, newest first, at most 10 of each kind, so a tracked one is not raised again; one whose item is done, or closes with this branch's merge, is listed nowhere, and a repeat of it blocks again.
- Each attempt's input ends with a fresh random word, and the answer must return it as `read_word` (sd:16534). An answer without it, or with another word, counts as no review; a blocker it names still blocks.
  The word proves that the reviewer received its input to the end. It does not prove that the reviewer opened each changed file or read with care. Codex gets the prompt alone and reads the diff itself, so there it proves the prompt.
- A reviewer whose last 3 answers were unusable sits out for an hour: `sd-review` reads it last while another is ready, then tries it again. Machines' Services view shows each reviewer's failure rate over 14 days.
- Gate and review slots share one lock pool per machine. Each slot taken or given back copies its holders to Machines' Services view, one row per host: a hint, since the local lock decides.
- A reviewer can be a model server on this machine: see [Local models](configuration.md#local-models), under Configuration.
- On a clean pass the lead enqueues the item. The lane merges main, runs the local gate (`sd/local-gate`), then pushes and merges.
- When main changed a file the branch changes too, the lane reviews the merge in full. A blocker on lines the merge left as the lead's clean review read them becomes a "Review follow-up" item and the branch lands. It still blocks when it can lose data, leak a secret or cross a trust boundary, when the merge changed a cited line, when git cannot compare, or when any other blocker stands. A lead review that rests on rulings, a branch with a newer commit of its own, or no lead review files nothing (sd:15149).
- Past an item's 3 blocking review rounds, builder and lane together, the lane files each later blocker as a "Review follow-up" item too, and the branch lands. One that can lose data, leak a secret or cross a trust boundary still blocks (sd:15146).
- A branch that changes only tests and prose gets one review round. Fix each blocker once and prepare again: that head runs the gate alone, with no reviewer, and prints each blocker no ruling answered as a warning (sd:15772).
  Never such a branch, so reviewed each round: one with a make file, a shell script or CI configuration (under `docs/` too), a dot path, a test module that checks the whole tree (its `# select-tests: always-run` line), a design record or a file that steers agents. Another script kind under `docs/` (a `.py`, a `.js`) still reads as prose where the repository's `docs_skip` holds it.
  A blocker the lead must rule is no warning: a loss or a leak, a trust boundary, a trigger missing or unknown. With one unanswered, the later head is reviewed (sd:15844).
  The cost: a later head that changes nothing still clears, its plain blockers as warnings. The rule is in `skills/sd-ship/references/lane-rules.md`; which findings block is in `skills/sd-review/references/procedure.md`.
- The lane lands one item at a time per repository. Watch it on Today and Activity.
- While every build is stopped (`sd builds pickup stop --reason TEXT`, or Stop all builds on the Queue), no runner claims an entry, starts a train or gates ahead. An entry already claimed finishes and lands alone; the rest stay pending until Resume (sd:16451). With `--now`, or Stop everything now, the runner also ends the check that runs, within a minute, and puts its entry back at its place with no retry spent; a merge that began finishes (sd:16550).
- A pack merge that moves the hub to another build does not stop a satellite's running prepare. Its gate ends, and a pass is handed to the next prepare, which takes it after the follow when the head and main have not moved, for 30 minutes. The satellite's follow waits for that gate (sd:16630).
- In a repository that merges by rebase, has local CI and does not require strict checks, main can move after the approval. The lane then pushes nothing, so the approval stays: merge gates the branch merged into the new main and posts `sd/local-gate` on the approved head (sd:13039).
- A prepare that meets a conflict with main sends the build back to its builder for one fix run, the conflicting files in its finding. A second conflict fails the entry; an entry no build enqueued fails at the first (sd:16343).
- While an entry waits, up to two deep, the lane gates its predicted landing and then reviews it. The Queue row shows that verdict as `review`. A passing one stands at the entry's turn when the catch-up holds the same trees; a wrong prediction gets the full review. While an entry runs, an early gate starts only when it leaves one gate slot free for the entry's own gate, whoever holds the others; under a cap of 1 none runs early until the entry ends (sd:16560).
- Up to six queued items of one repository land as one train: one gate at its tip, one pull request (`sd.lane_train`). A red tip is split in halves until the first failing item is found; the items before it land, and it is gated alone on its own turn.
- A fix to the lane itself can jump the queue. Set Hotfix to Hot on the item's Details, or on its bundle's row in the Queue, or run `sd task edit N --hotfix hot`. The mark is for pack and system items only. Its entry then goes first, behind earlier hot entries. A retry that only merges main again keeps the review that passed, and the gate still runs. Super also pins the hub to the fix before it merges: in the item's worktree, run `sd-ship hotfix pin --item N`. It needs a passing `sd-review --scope branch` at the head and a passing gate there, refuses a change to `lib/sd_db`, and marks the item Super once the hub moved. The hub goes back to main when the entry merges or is cancelled, or after 24 h.
- A gate that failed only in tests is remembered for 6 h. When the next head changes only `test_*.py` files under `tests/` or `dashboard/tests/`, its gate runs the precheck, then `make test` on the failed and touched test files and the tests that import them, as a scoped lane gate selects them, and reuses the shards that passed. It needs a passing nightly full run, and an installer test always takes the full gate. Its receipt names what ran and what it reused. Any other change runs the full gate (sd:14153).
- A builder runs the repository's `make precheck` at its final head, where the Makefile has one, before its report (sd:13824). Here that includes the house-rule tests: vocabulary, file ceilings, skill shape, hub-only marks, suite shape, help text (sd:15149) and the dashboard's own rules, retired links and feedback among them (sd:16200, sd:16619). It runs a module too long for one call in the gate's shards, with `make test SUITE=<module>` (sd:16620).
- At the builder's report the run checks what enqueue would refuse: line lengths, the title, the leak guard, the failure table and the body lint. A refusal goes back to the builder before any review (sd:13230).
- A builder that leaves no commit on purpose ends its run done, not blocked. Its report closes an item with the line `No change needed: sd:N - <reason>`; an item with an open question goes back to ready, where the question holds each fresh build (sd:16345).
- At the review cap, an item whose last three rounds each left a blocker in one file that only its commits touch leaves its bundle, parked on one design question. The others go on without a question (sd:16342).
- A fresh build whose item waited on a done item of another repository stays queued until that repository's checkout holds the merge; its note names the commit. A written design waits so too, and with it the code that waits on that design (sd:16344).
- An item with a Jira key opens its pull-request body with one line that names the key, its epic and its plan step. The run checks the key at the same point.
- A lead that runs a builder itself opens a teammate run: `sd builds beat --start ITEM --worktree PATH --branch NAME --budget MINUTES`. While it is open, `lane enqueue` refuses that item (`teammate_held`); `sd builds beat ITEM --end` closes it once the builder reported.
- After a merge, `sd builds prune`, run in the merged repository's checkout, removes its merged worktrees, as Checkouts' Remove merged does, and names each one it keeps and why. A live session on this machine keeps a tree for a day after its folder was in it or a file tool wrote there; one it only named, in a command or a read, for 2 hours after the last naming. `lane watch` keeps no tree: it waits outside the worktree it started in.

![The lane: builder, lead review, enqueue, gate, merge](images/lane-gates.svg)

## Where artifacts live

- Item state, notes, rulings and reports: the workflow database. Read them with `sd task show N` or on Tasks.
- A work item's design: `docs/work/<item>/design.md` in its repository.
- Generated HTML reports: `docs/dashboard/` in each repository, ignored by git. Documents lists them.
- Large run output and logs: the bulk storage root, one folder per repository.

## The path for a change

Small change: branch, commit, local review, push, pull request, CI, merge.
Use the ship workflow without inventing a planning artifact.
After review, take a newer default branch with `git merge origin/<base>`, never a rebase:
a rebase rewrites the reviewed commits, and the next push no longer fast-forwards
the branch `sd-ship` pushed. `sd-ship prepare --catch-up` makes that merge.
One exception: a branch stacked on another branch whose pull request
squash-merged. Move it with `git rebase --onto origin/<base> <old base head>`,
the base branch's head before the squash: a merge there takes the squash
commit's lines over the stacked branch's deletions, since the merge base holds
neither side, and restores them without a conflict. The lane's
stacked-branch refusal names that command with the head filled in.

Change that earns a work item: `sd task add` adds the row; write `design.md`
from the pack's `templates/design.md` only for a change that moves state in steps. Then the small-change
path runs with the applicable review points. An item can span several pull
requests. `Item: <item>` associates a merge without closing the item;
`Delivers: <item>` declares the delivering merge. Changes without an associated
item omit those trailers and create no placeholder record. `sd-ship` writes the
trailers as the last paragraph of the squash message, since git reads trailers
only from the final paragraph.

A criterion only the operator can observe, such as a command running unprompted
on their machine, is not a checklist box. Record it in the item's `## Log` with
its date when it is observed; the delivering pull request never ticks it in
advance.

`sd-ship` owns the lines `sd_lib.OWNED_TRAILERS` names: `Item:`, `Work:`, `Delivers:` and `Closes:`.
`prepare` writes `Work:` into the body it publishes; `merge` writes `Item:`, `Delivers:` and any owed
`Closes:` into the squash message. Each later `--item` on the enqueue names an item the
merge co-delivers; the merge adds `Delivers:` for each. A body `Closes:` line is refused, and the title and
commit `Delivers:` lines close nothing. Co-delivery needs `--deliver`: an `--associate-only` claim closes nothing. A build enqueues
`--deliver` for the items its commits' `Closes:` trailers name, or `--associate-only` when they carry `Refs:` trailers
alone. The entry lists each item only a `Refs:` trailer names in `slices` and holds it as it holds `closes`; the
merge returns it to ready, on the next hub tick when the build was blocked and `lane enqueue --build` took its
branch (`build.ready_slices`). A reverted commit's trailers name nothing. `prepare` strips any other owned line from the
supplied body and lists it in the result's `normalized`. `Refs:` is not owned; its items stay open.
Without `--body-file`, `prepare` reads the open pull request's live body; `body_source` names the source.
`sd-ship body --item <item> [--body-file <file>] [--pr <n>]` prints the body `prepare` would publish
and runs the body lint on it. A merge made without `sd-ship` writes `Item:` or `Delivers:` by hand.

A delivering merge `sd-ship` did not record closes by hand with
`sd task status <row-id> done --delivered-by <full-commit-sha>`, which
verifies the commit, default branch and delivery trailer. A missing trailer
or unavailable remote leaves the claim unverified and reports the missing
evidence; a bare merged branch or stale issue status cannot close the item.

A whole-item merge prepared without `--deliver` carries `Item:` and no
`Delivers:`. `sd work deliver <row-id> <full-commit-sha> --associated
--reason TEXT` closes that task or followup. It runs the same reachability
check, accepts the `Item:` trailer instead, and its move to done records the
delivery sentence and the reason. It refuses a missing reason.

A `--deliver` squash GitHub lands on a base its review did not cover is held:
reconcile records the merge and not the delivery, and no git reader takes its
`Delivers:`. Once the combined tree passes and the operator closes the row by
hand, reconcile clears the hold and records `closing_owed` on the receipt. The
next `sd-ship merge` in the same repository then writes `Closes: <item>` into
its squash's trailer block, at most 10 per squash, and its result names each
in `carried_closes`. Its reconcile marks them paid only if that squash is not
held itself. Accepted gap: until that merge lands, a reader with no
database still sees the item open; `closes_left` names debts past the cap.

`sd work cancel <row-id> --reason TEXT` records cancellation immediately,
without a status-file change or another pull request. It does not claim the
work shipped. A later associated merge may carry `Closes: <item>` for context;
that merge is not a prerequisite for database completion. Readers with no
database can use explicit `Delivers:` or `Closes:` evidence to see that work is
closed, while only `Delivers:` says it shipped. A shallow clone that cannot
establish the evidence reports uncertainty.

`sd task cancel <row-id> --reason TEXT` closes a task or followup nobody will
do. It writes the same `done` status and `cancelled` receipt, through the same
library call with the task guard. `sd task status <row-id> done`
writes no receipt, so the row reads as finished work.
The guard refuses a recurring task and a row with an active build.
An `sd_db` older than the guard refuses the verb by name.

The item directory stays in place. No command automatically deletes or
archives a completed item directory.

## Reviews

Adversarial review runs at four points, each with a cap on automatic passes.
The points, the caps and the stop rule are in
.claude/rules/sd-planning-adversarial-review.md; this page does not copy them.

The code pass reads a head. Under `repo.ci = local` a gate pass at that head
comes first; see Parallel work. A fix that changes the head
gets a further verification pass over the diff since the reviewed head, up
to the cap; `sd-ship` pushes only the reviewed head or a verified fix
of it, and merges naming that head with
`gh pr merge --squash --match-head-commit <the reviewed sha>` —
equivalently `PUT /repos/{owner}/{repo}/pulls/{n}/merge`
with `sha=` — so a head that moved after the review is refused at GitHub with
a 405. The flag is what does the refusing: a merge that carries only a title
and a body refuses nothing, whatever head moved under it.

The reviewer order gives independence: Codex reviews first by config, and
commits carry no attribution trailer. When Codex is down, a Claude
reviewer may review Claude's code. Skills name the roles `author` and
`reviewer`; [the provider registry](providers.md) maps them.

No post-merge external review runs.

## Advisory

- Copilot is an optional second review after local review; `sd.copilot_review` under
  [Standing authorization](configuration.md#standing-authorization) decides when `sd-ship` requests one.
  `sd-ship` requests at most three per pull request. Read and disposition every posted finding.

## Mutation checks

A mutation check edits the code a test covers, runs the test, and restores the
edit; a test that passes on the mutation has not earned its place.
Run a Python mutation check with `PYTHONDONTWRITEBYTECODE=1`, and delete the
`__pycache__` folders first. Python reuses a `.pyc` whose recorded
source size and whole-second mtime still match, so a same-size edit restored
within a second runs stale bytecode: a mutation reads as killed or survived by
timing, and a restored file can fail its own test. The variable stops writes,
not reads, so a cache left from an earlier run still answers.

## Parallel work

The harness fans work out only when a `CLAUDE.md` or a skill asks for it.
These rules say when to ask. They hold wherever a pack skill runs.
A skill that dispatches workers cites this section and restates nothing.
The pack ships a writer for multi-file code: the `sd-slice-builder` agent, which the installer places in `~/.claude/agents`.

This section holds rules. The mechanism is in the tools: `sd-ship lane --help`, `sd gate --help`, `sd-check --help`,
docs/sd-db.md and `skills/sd-ship/references/recovery.md`.

Four roles share the work:

- The lead plans and lands. One lead session per machine plans, starts builders, runs the merge lane and records state in `sd task note`.
- A builder writes code in its own worktree. It runs only the suites its change touches, never `make check`,
  and ends with commits, a pull-request body file and a report. The lane's prepare runs the one full gate.
- A reader is read-only and unlimited. Investigation, review, planning and audits fan out across readers; a reader needs no worktree.
- An integrator is a builder that merges several builders' work on one branch, so the lane lands one pull request, not several that conflict.

Workers:

- Run at most 6 code-writing builders per machine, and one build bundle building per repository at a time. A machine's `sd.machine_cap` and `sd.repo_cap` raise them only by the operator's ruling. More starve the gates and reviews they wait on,
  and one serial lane lands about 3 at a time: the rest only queue and go stale against main.
  A repository's later items wait, and the next bundle takes them.
  An urgent item (`sd task edit N --urgent`) does not wait: it builds beside that bundle, alone or with the queued items of its own area, under the machine cap only.
  Priority orders claims and lists only; it grants no second branch.
  `sd.run_limit`, unset by default, also caps the builder runs all machines start in any 24 hours; see [Settings](configuration.md).
  A bundle in the lane frees its repository's slot: the lane stays serial, so the next bundle builds while it lands.
  An item that names a file that bundle changes, or shares a member's area, waits in the queue for that merge, with one note.
- Split a parked bundle by Retry, then build fresh. A Retry naming two or more of its items, the lead among them,
  retries those alone; each item left out leaves the bundle, parked. The next run blocks if its branch or
  worktree holds any earlier work: no commit message proves which change is whose, and a rebase gives a change new ids.
  That bundle stays held: Retry refuses it, and Build takes its items fresh on a new branch from `origin/main`.
  Its old branch and worktree keep the earlier work for reference; remove them by hand once the items land.
- Start no builder while load5 is above 40.
- A writer runs alone in its checkout. Any agent or session that changes files works in its own git worktree or clone.
  Never start a second writer in a checkout that already has one.
- Make worktrees outside the repositories folder, such as `~/worktrees/<repository>-<branch>`:
  a tool that reads every folder there as a checkout takes a worktree for one.
- No worker fails silently. Every worker gets a budget and reports the moment its last step ends, pass or fail.
  No report by the deadline is a failure, and so is a worker gone idle without one. Do not poll; do not assume success.
  Cancel a silent writer and confirm it stopped before starting a replacement; if you cannot confirm, escalate.
  Then write one `sd task note` on each of its items: what stopped, its head and what is left.
  Only a read-only worker may be replaced on the deadline alone.
- Register each in-session builder so Today lists it: on spawn run
  `sd builds beat <items> --start --worktree <path> --branch <branch> --budget <minutes>`; on its final report, `--end` before the lane enqueue, which refuses a held item. Only `--end` ends a run: silence and a done item do not.
- Fan out only when the targets are independent, share no mutable state, and are cheap to verify.
- Keep one open bundle branch per repository, one commit per row; rows that change the same files always group.
  Open a second pull request only for a change that moves state in steps, when the bundle is already in the lane, or for an urgent item, alone or with items of its own area.
  `--start` refuses a second open branch of the repository, naming the open one; `--into <branch>` starts a side branch that merges into it, and `--reason state-move|in-lane|urgent` opens a second one and notes why; `urgent` takes an urgent item first and only items of its area after it.
  Exception: an item naming dashboard state or lane code (`build.STATE_CODE`: `v2/static/*.js`, `lib/sd_db/build*.py`, `retention.py`, `writing.py`, `lib/sd_pack/sd_lane.py`) builds alone, as its own bundle under the same repository slot; docs, skills and simple changes still bundle.
  Why: bundles of 2-4 such items gave reviewers a large surface and failed 3-8 rounds each.
  Name every grouped row in the pull request. Where goldens exist, bless them once per bundle.
  Add a bundle's shadow columns in one schema migration, not one per feature.
  Bundling comes before parallel lanes: revisit them only when Metrics' Lane times median wait passes 30 min.
- Repository work uses the existing `ready` status. A second status would split one queue in two.
  A ruling with a clear spec moves its item to `ready`: nothing is left to ask before a build.
  The lane brief and "pick up open items" take `ready` items first: a builder can finish them without a question.
  Rank `ready` items by value per hour: one developer's hours are the budget.
  No intake cap: the ranking orders the work, and a cap would only hide rows (grill Q45; Q1 ruled no rate limit).
- Large uncommitted data goes under `sd.bulk_storage_root`, as `<root>/<repository>/`. Build output and owner-sensitive data stay on the system disk.
- Test one version per language, the latest stable (Python 3.15, Node 26); no version matrices.

Gates and reviews:

- Shift lane failures left: review and test before enqueue. 17 of 40 prepares on 2026-10-20 and 21 were redone:
  10 review blocks, 3 gate failures after review and 3 conflicts with main, all visible before enqueue.
  The builder merges `origin/main` and reports, with no review of its own (the `sd-slice-builder` flow, step 6).
  The lead runs `sd-review -C <worktree> --scope branch` in the background, with no time cap:
  a builder may run only foreground commands under 10 minutes, and design reviews overran that cap.
  The lead sends blocking findings to the idle builder, which fixes them fail-first; the lead reviews again.
  `sd-review` records no pass the lane reuses, so the lane reviews the branch once more at prepare.
  For a UI change the lead also looks at the builder's page shots, dark and light at desktop and phone width:
  misaligned dropdowns, missing help icons, a missing Park and counts in labels passed review and tests.
  Then the lead runs the tests the change touches
  (`make check CHANGED=<paths>`, or a repo's `make test SUITE=<name>`) and enqueues on a pass; the lane's prepare gate is
  the one gate run. In the pack it runs the tests the changed paths need, and the whole suite on shared
  code (`lib/`, `lib/sd_pack/sd_lib.py`, the Makefile, `.github/`); a nightly full run at main catches the rest. A pre-enqueue pass is reused only when main has not moved, so it doubled gate load;
  3 of the 17 redone prepares were gate failures. A failure goes back to the builder, not into the lane.

- Iterate on the fast path; gate once before the push. `make check CHANGED="<paths>"` runs the tests those paths need.
  Only the lane gate counts as evidence.
- A change that moves state in steps carries a failure table before review round 1:
  each step, the state it moved, the failure, the recovery and the test.
  A parser, a journal, or event and protocol matching needs one too: a parser without one took nine rounds.
  A build refuses to start review on a branch whose `docs/work` design.md lacks one, in it or the body.
- A fix covers the blocker reported, and an item ships at round 3 (operator ruling, fleet sd:14514).
  Round 3, builder and lane rounds together, is the ruling round: a data-loss, secret-leak or normal-path
  blocker gets one fix, fail-first; every other blocker is filed as a follow-up item.
  Past round 3 a build files each blocker whose review trigger names no data-loss, secret-leak or
  trust-boundary path, and enqueues; any other, or one with no trigger, asks the lead to rule it.
  A build files one finding once: its repeat, with the evidence a review first gave, goes on the item while that is open,
  however many rounds carried it (sd:16832, sd:16867), in the Retry after the cap question too (sd:16865).
  That Retry reads the saved blockers before its builder starts. When they do not read, it ends blocked there and names
  the file and the error: Retry once the disk answers (sd:16946).
- A cleared review's gate that failed only in unittest tests reruns those tests once, alone.
  A pass notes a flake on the item and on its suite's `flake:` item, and prepare goes on; the merge still runs its own gate.
  It runs once per head, never for a test that failed a rerun in the last 7 days.
- Gates share the machine through slots (`sd.gate_slots`). Every `sd-check` run and every gate `sd-ship` runs queues in one machine-wide order.
  Wrap any other gate as `sd gate run -- make check`. Use no per-repository `lockf` and do not wait on the load average. `sd gate status` shows holders and waiters.
- Gates start in the order they queued. Every `sd-check` run is a lane gate; a builder's `sd gate run` waits its turn beside it.
  No later lane gate overtakes a waiting run, and a run that holds a slot keeps it. `--max-wait` bounds the wait: exit 75, the command not run. `sd gate status --json` lists the lane gates in `lane_gates`.
- A repository's `precheck` target runs before the slot wait. A failure stops the run there.
  A build run's review runs it at each head, and a builder runs it before its report: keep every fast leg of the gate in it.
- Reviews take their own slots (`sd.review_slots`) before the first reviewer starts.

The merge lane:

- The lead ships only through the lane. `sd-ship lane enqueue` adds an item; `sd-ship lane run` drains the queue in order.
  A hand-run prepare-and-merge chain jumps the queue and leaves no log. Verbs: `enqueue|list|retry|cancel|move|hold|release|run|watch|prune`.
- `lane retry <item>` queues a failed, skipped or prepared entry again at its head; a cancelled one needs `--expected-head`.
  It refuses `head_moved` for a branch that moved past the head, as enqueue does: enqueue the new head instead.
- An entry that stopped at its merge resumes there: the retry merges the pull request's head and runs no prepare,
  so an approval keeps its head. It prepares again only when that head cannot merge as it is, such as a moved base.
  Queue and Today show that head; `--expected-head` still takes the queued head, as `sd-ship lane list` prints it.
- `waits on PR`: the merge waits on an approval or on a check that still runs. It did not fail; retry once it is done.
- Enqueue a parked build whose blockers a lead decision note rejected, each one, at the reviewed head, not retry it:
  a retry reruns review at the same head and pays a full round. A blocker a moved head left open still needs a fix.
- A plain Retry refuses a run parked at the round cap whose last two review rounds left the same blockers at one
  head: its fix round changed nothing. Send to builder with a ruling on each blocker, or cancel it.
- `lane cancel <item>` clears a prepared entry merged by hand, once a `merged` ship receipt of the item holds its head.
  It also clears the item's newest failed or skipped entries, back to its last merged or prepared one: their work landed in another bundle.
  With none of its own, it clears the failed bundle entries that name the item a close, once their own item moved past them and every other member they hold is done or parked: they held its work, so a bundle drop of it refused.
  A parked or cancelled item's prepared entry clears without that receipt; its branch stays, so `lane retry --manual` queues it again.
- Keep one `sd-ship lane watch --item A --item B ...` naming every item the lead has pending in that lane.
  It also waits on each item's queued or running build, and ends on one that blocks, naming its result: one watch covers a build and its lane entry.
  It prints each item's line as it ends, and the first end that is not a merge ends the watch: handle it,
  then restart it naming the items still pending; name the failed item again once it is queued again.
  A failed entry ends a watch at its first read, so a watch that names it never polls the others.
  `sd-ship lane watch --mine` follows every item this session built or enqueued in the repository, new ones too, each to its newest entry whoever retried it, so an enqueue needs no restart;
  it too ends on its first end that is not a merge, but an operator's cancel and an item done by hand finish an item without a failure.
  A watch exits 0 once every item merged, 1 at the first end that is not a delivered merge,
  and 3 with `ok: false` when the hub refuses it (`hub_unavailable`: a hub build mismatch); a bare `lane watch` never exits.
  Restart it after each enqueue, after an sd outage and after an `ok: false` exit.
  `--mine` reports what ended before it started, so after a failure it exits 1 again at once
  until the failed item is queued again, cancelled or done: watch with `--item` until then.
- Wait on builds with `sd builds watch ID ...` or `--item N`, not a poll script.
  It prints each state change and ends once each build ended, with each one's state, worktree and report as JSON.
- Stop an item's queued ship before its builder merges main. Run `sd-ship lane cancel <item>`: the ship merges in the same worktree, and its abort can discard the builder's merge.
- Stop a running ship chain by its process group (`kill -- -<pgid>`). A killed shell alone leaves its children holding a gate slot.
- Metadata that orders landings (a session number, a ledger entry, a changelog position) is allocated when the work lands, never when the branch is cut.
  An item id is not that kind of metadata. Run `sd-ship prepare` and `merge` back to back for one item.
- After a lane merge, clean up once the builder has stopped. The runner deletes the remote branch and each local branch proven landed, and notes the item with the command that removes the worktree.
  A branch is proven landed when no worktree holds it and merging it into origin's default branch, or into a merged lane head from where it forked, changes nothing: content, not history, since a bundle may revert a commit before its squash.
  It never removes a worktree: a live builder holds it open, and a removal loses its writes. Remove the clean worktree and its build output by hand; keep unpushed unmerged work.
  `sd-ship lane prune [--dry-run] [--json]` removes each merged worktree whose builder stopped, deletes the older proven-landed branches of one repository and names each one it keeps with its reason. The dry run makes the same checks and names what would go.
- Each lane runs on its lane host (`repo.lane_host`; NULL is the hub). Off that host the ship verbs refuse `lane_elsewhere`.
  docs/sd-db-reference.md § Lane host covers the move.
- One hub holds the workflow database; a satellite reaches it over the network.
  A verb that needs a lock or a directory beside the database refuses with `HubOnly` off the hub: run it on the hub.
  The list and the refusals are in docs/sd-db-reference.md § Hub-only verbs.

A session writes on its own branch in its own worktree, one writer per worktree: `git worktree add` makes one.
Before writing a fix, look on the remote for a branch or pull request that already claims it, by the item id or by the changed path.

## Never in a shared repository

A shared repository resolves to `guest` mode. Detection never produces
`minimal`; only an operator writes it, and the refusals below that name
`guest` do not apply to it.
`full` requires administration, a non-fork remote, and exclusive push access.
In a shared repository:

- No `Work:` line in a pull request body unless the pull request resolves a
  work item that lives in that repository.
- No `docs/work/`, `docs/spec/`, or `docs/decisions/` commits. `mode: guest`
  already carries this: planning artifacts stay out of the repository, on
  every branch and every remote, a fork's included; no integration branch
  holds them.
  Two machines enforce that refusal. `sd-review --scope planning` calls
  `sd_lib.guest_artifact_refusal`, which resolves the mode and names refused
  paths. `sd-ship` checks the
  same list, `sd_lib.guest_refused_dirs`, before a guest push.
  A `guest_allow: docs/decisions` line in the local block takes decision
  records out of both checks for that repository.
  `docs/work/` and `docs/spec/` stay refused; naming either is an error.
  Nothing yet refuses a `docs/spec/` or
  `docs/decisions/` write at the moment it happens; the push gate is where
  those are caught.
- No labels, review comments, reviewer requests, or bot posts from any pack
  surface. `sd-review` never posts.
- No workflow files or repository settings unless the owner of that
  repository asked for them.
- No merge without `runner_merge: auto` on the row or an operator request for that merge;
  see [Standing authorization](configuration.md#standing-authorization). No permission covers a merge that skips
  the review lane. Ownership and protection gates still decide whether `sd-ship` can execute it;
  a refusal is a stop. Push permission on a non-fork stands in for admin at merge time
  only under `runner_merge: auto`; any other merge still needs admin.
  GitHub allows that merge, subject to branch protection. Such a token cannot read
  classic protection or a ruleset's bypass list, so the gate reads what it can: each gating
  ruleset must say this token can never bypass it. Classic protection alone counts only when the
  branch read names a required check it enforces; then every check at the head must pass on a
  fresh base. GitHub enforces the rules it hides.
- No issue filed. `sd task add` files an sd item; no pack surface files a GitHub issue.

## Authority and review

Task completion requires no commit, pull request or GitHub issue. Repository
work has separate cancellation and delivery operations. Delivery checks the
full commit, delivery trailer and current default branch before recording its
receipt and shipment time together. An outdated external issue or branch name
cannot authorize completion or hold ordinary tasks open.

Suggestions default to local database rows. Publishing one as an sd item of
its own is an explicit action; no pack surface files a GitHub issue. External tracker snapshots carry their sync freshness
and remain context; they do not become the local progress authority.

Planning artifacts remain optional for small changes. Local code review stays
bounded by the existing review policy; status-only commits and bookkeeping
pull requests are not required to finish ordinary work. A stale review or a
blocking finding still requires evidence or a recorded disposition.

Writing readiness binds research and review evidence to the current draft and
review generation. Corrections invalidate prior readiness. An unstamped report
requires the digest actually reviewed; recording a verdict cannot silently
bless a changed draft. Publication is not a generic dashboard action.

## Governing references

The [work-item guide](https://github.com/platypeeps/sd-workflow/blob/main/docs/work/README.md) owns planning layout, status, registration, and archive rules.
The [contributor guide](https://github.com/platypeeps/sd-workflow/blob/main/CONTRIBUTING.md) owns documentation, validation, and delivery rules.
The [archive index](https://github.com/platypeeps/sd-workflow/blob/main/docs/work/archive/README.md) records cleanup boundaries and recovery instructions.

The pre-commit hook has an 8-second wall-time budget for a one-file diff.
It takes its interpreter from this worktree's `.venv`, then from the clone's
main checkout, the way `make hooks` installs one hook per clone, and failing
both from `python3` on `PATH`, which on a machine that installed the dev
requirements globally runs the gates perfectly well. Only when the interpreter
it settled on cannot import them does it refuse the commit as `unchecked`,
which is `bin/sd-status`'s word for a check that could not run, rather than as
a lint verdict on the staged code. The clone's checkout is borrowed only where
`root` is a linked worktree of it, which its own `--git-dir` shows by sitting
under that `.git`'s `worktrees/`; a separated git directory, a submodule and a
bare clone fall back rather than reach into an unrelated tree. The name of the
common directory does not settle this on its own, because
`git init --separate-git-dir` can be pointed at a path named `.git`.

## Historical design

The artifacts-as-product design created the current machine-scope model.
Its documents remain in the historical snapshot:

- [Design record](https://github.com/platypeeps/sd-workflow/blob/8ba8fa7a15fcd4783b42cbe580a04e89149be08d/docs/work/archive/2026-09/2026-08-29-artifacts-as-product/design.md)
- [Implementation record](https://github.com/platypeeps/sd-workflow/blob/8ba8fa7a15fcd4783b42cbe580a04e89149be08d/docs/work/archive/2026-09/2026-08-29-artifacts-as-product/implement.md)

Treat those files as historical evidence.
This page and current code define present behaviour.
