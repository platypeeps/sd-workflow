---
title: Preview mode, one item per large change, landed dark in daily slices behind one switch
created: 2026-12-26
item: sd:15925
branch: docs/preview-mode
---

# Design: preview-mode

This page designs preview mode for any managed repository (pack sd:15925). It holds no code.
The operator ruled the shape on 2026-12-26: "do daily dark landings behind a switch".
Seven questions stay open for the operator. They are in one table at the end.

## Problem

The first large change steered on a preview felt fast for two days. Its landing then cost a day.

| What happened | Figure |
| --- | --- |
| One pack branch waited for one merge | 290 commits, 23,479 lines, 280 paths |
| Each full review pass named new blockers | five passes |
| The pull request text was kept by hand | about 1,300 lines |
| Follow-up items were filed after the fact | about 45 |
| Repositories landed by hand in a fixed order | three |
| The preview shared the live database | no agent could press a control on it |
| A scratch script copied the branch onto the preview | one, in no repository |

The same days show what a small change costs. The system branch of that train had 1,830 lines and cleared review in two passes.

The code already has most of the parts, and nothing joins them.

- The lane lands a slice and leaves its item open: `sd-ship lane enqueue --item N --associate-only` (`skills/sd-ship/references/procedure.md`, The sequence).
- A setting row serves every machine (`source:lib/sd_pack/sd_lib.py::FLEET_KEYS`), and Settings lists each one (`source:dashboard/sd_dashboard/settings_screen.py::FLEET`).
- A repository row holds declarations by kind (`source:lib/sd_db/repos.py::DECLARATION_KINDS`). No kind says how a preview runs.
- The dashboard serves on any port from any database: `dashboard/dashboard.sh serve --config`, `--port` and `--database`.
- A server started with `--config` restarts itself when its checkout moves (`dashboard/RUNTIME.md`).
- `sd db backup` writes a verified snapshot each night (`lib/sd_db/backup.py`).

## Terms

| Term | Meaning |
| --- | --- |
| Train | One large change, tracked as one item from the first ruling to the last slice. |
| Slice | One small pull request of a train. It lands on main through the lane and leaves the item open. |
| Switch | The train's item id. Code that is not ready runs only where the switch names that id. |
| Preview | A second process of main's own code, started with the switch on. |

"Train" is also the lane's word for entries it gates as a stack (`sd.lane_train`, `lib/sd_pack/sd_lane_train.py`). Question 4 rules the name the operator sees.

## Approach

Work lands on main at least daily. Unfinished work sits on main, switched off. The preview runs main with the switch on.
No long-lived branch exists, so nothing is copied to a preview and nothing waits for one big review.

Rejected: review and gate as you go on a train branch, with a generated landing. It keeps the branch, and the branch is what drifted.

### The operator's path

| Moment | What the operator does | Where | What records it |
| --- | --- | --- | --- |
| Start | Files one item and says what the change is | Tasks, or `sd task add` | The item. Slice 1 is its `design.md`. |
| Open the preview | Presses Start preview on the item's page | The item's page | The repository's `preview` declaration names the item |
| Steer | Says a ruling in chat, or writes a note on the item's page | Chat, the item's page | `sd task note N "<the words>" --kind decision` |
| Look | Opens the preview's address | A link on the item's page | Nothing |
| Watch size | Reads one state and one recommendation | The item's page, and Today when not fine | Nothing |
| Answer | Rules a question a slice raised | Decide | `sd task note N --kind decision --answers <note>` |
| End | Presses Turn on for everyone | The item's page | The `sd.preview` row gains the item id |
| After | Nothing. The last slice removes the switch from the code | The lane | That merge closes the item with `--deliver` |

No item is filed per change. A session records each ruling on the train's item with the operator's own words.
A follow-up found during a slice becomes a line in that slice's pull request or the next slice. It is not a new item.

The dashboard gains one panel and no page.

| Surface | Shows | Controls |
| --- | --- | --- |
| The item's page (`dashboard/sd_dashboard/v2/item.html`), a Preview panel | Switch state, the preview's address, the data mode, slices landed, building and waiting, the size state with its figures | Start preview, Stop preview, Turn on for everyone, Turn off |
| Today (`dashboard/sd_dashboard/v2/pages/today.py`) | One row for a train that is getting big or too big | A link to the item's page |
| Today's Queue view | Each slice as a lane entry of the item. This exists. | The lane controls that exist |
| Settings, Fleet | The `sd.preview` row. It appears once the key is declared. | The row's own edit |
| Health, Services | The preview's service, as each eligible LaunchAgent. This exists. | Start and stop |
| The shell, on the preview only | One strip that says this is the preview, of which train, on which data | None |

### The switch

One declared setting, `sd.preview`: a comma list of train item ids that are on for everyone.
It joins `CORE_CONFIG` and `FLEET_KEYS`, so its value is a row in the workflow database and every machine reads the same one.
Unset names no train. That is the state of main for the whole train.

One environment variable, `SD_PREVIEW`, holds the same list for one process. It adds to the row and never removes from it.
The preview's service starts with it set. `SD_GATE_SLOTS` overrides `sd.gate_slots` for one run the same way.
A row alone cannot do this. The preview and the live server may read one database, and a row has one value there.

| Reader | How it reads the switch |
| --- | --- |
| Pack Python | One function in `lib/sd_pack/sd_lib.py`, `preview_on(item)`: the variable first, then the row |
| A dashboard page | One new field on `Page` (`dashboard/sd_dashboard/v2/pages/__init__.py`), `preview`. The page registers only where the switch names it. |
| A route, a job, a command | The same function at its entry. Off answers as if the code were absent: 404, exit 0 with no work, or usage. |
| A plugin, or another repository | The variable in its process, or `sd config get sd.preview` |
| The operator's own repository with no `sd` at run time | The variable alone, read by its own build or start. A team repository never reads it. |

Pages register when the server starts, so a new value shows after one restart.
A change of the switch alone needs a restart outside Settings (`launchctl kickstart -k` on the service). Settings' Restart answers 409 unless a plugin changed (`source:dashboard/sd_dashboard/settings_screen.py::request_restart`).
Ruled: read at the start. A per-request read would cost a database read on every page. Wrong costs one restart per change of the switch.

A failed read of the row is unknown. `fleet_setting` raises `DatabaseUnreadable`, and `preview_on` does not turn that into off.

A switch id that no code reads any more does nothing. So the removal slice and the row need no order between them.

### What cannot hide behind the switch

Four kinds of change reach every machine the moment they land. Each follows one rule: add first, switch the reader, remove later.
A slice of these kinds says so in its title and carries its own failure table rows. The four rows below are the pattern.

| Kind | Add first | Switch the reader | Remove later |
| --- | --- | --- | --- |
| Schema step | A migration that only adds: a table, a column with a default, an index | The new code reads the new shape behind the switch | The follow-up drops the old shape after the switch is removed |
| Renamed setting | Declare the new key beside the old one | The reader takes the new key, then the old | The follow-up unsets and undeclares the old key |
| Moved file | Add the new path. The old path stays and still works. | Callers move behind the switch | The follow-up deletes the old path once `git grep` finds no caller |
| Plugin registry change | The pack accepts the new manifest key or root before any plugin uses it | Each machine's registry moves with `sd plugin add`, `update` and `remove` | The follow-up refuses the old key |

A registry change is per machine. The preview's service takes its own `XDG_CONFIG_HOME`, so its registry differs from the live one (`source:lib/sd_pack/sd_lib.py::machine_config_path`).

### Any repository

A repository says how its preview runs in one new declaration kind, `preview`, written with `sd db repo declare PATH preview JSON`.
The value lives in the database, so no address or port enters a public repository.

| Field | Meaning |
| --- | --- |
| `kind` | `served`, `static`, `command` or `none` |
| `start` | The argument list that serves the preview. `served` and `static` only. |
| `build` | The argument list that builds the site first. `static` only. |
| `address` | Where the operator opens it. The item's page links it. |
| `trains` | An object: train item id, then the item of this repository that its slices name |

| Kind of repository | What the preview is | Covered by |
| --- | --- | --- |
| Served web app | A second service of main's checkout with `SD_PREVIEW` set. The dashboard is the first. | The first slices |
| No preview | Nothing runs. The repository still gets the switch, the small landings and the size check. | The first slices |
| Built static site | `build` with the variable set, then `start` serves the output folder | Later. No train needs it yet. |
| Command-line tool | No service. The item's page shows the line to run: the variable, then the command. | Later. The switch works from slice 2. |

Two limits apply. A `static` build bakes the switch in at build time, so each landing needs a rebuild.
A `command` preview runs in the operator's own shell against real state, so it has no data mode.

### Team and upstream repositories

Everything above holds for one class: a repository the operator owns, that the lane lands, and whose main reaches the operator alone.
`sd db repo list` held about 50 managed repositories and about 160 others on 2026-12-26.
Three facts decide what a train may do in a repository.

| Fact | Values | Read today from |
| --- | --- | --- |
| Who merges | The lane, or a person's approval on the forge | `policy.merge`, which `sd db repo runner-merge` writes, and `policy.review.human`, the count of people who approve |
| Who owns it | The operator, the operator's team, or an upstream project | `policy.mode`: `managed`, `org` or `external` (`source:lib/sd_pack/sd_repo_policy.py::MODES`), and the row's `managed` flag |
| Who gets main | The operator alone, or a team and its customers through a deploy | No field. `policy.release` names only a deploy chain that `sd` runs itself. |

Ruled, with no new field: `policy.mode` answers the third fact. An `org` or `external` repository reads as one whose main reaches others.
Wrong costs a slow train in a team repository whose main reaches nobody. It never puts unfinished code in front of customers.
A `managed` repository whose main deploys to the public stays the operator's call for each train.

These facts set the class, whoever employs the operator. A work repository with a `managed` policy that the lane lands is the first row.

| Class | The switch | How slices land | The preview | What the size check reads | What the operator does differently |
| --- | --- | --- | --- | --- | --- |
| Own, lane-landed | `sd.preview` and `SD_PREVIEW` | The lane, `--associate-only`, at least daily | Main with the switch on | Open runs and lane entries of the item | Nothing beyond this page |
| Team repository the operator develops, with a flag service | The team's own flag, and only when the operator names it for the train (question 7) | One small pull request each, under that repository's rules: its ticket, its commit rules, a person's review | The repository's own dev run, declared like any other | Pull requests that wait for a person | Says go for each push and pull request. Keeps one slice open for review and the next one ready. |
| Team repository with no flag service | None. No dark landing. | A stack of small pull requests that land in order. The forge's stacked pull requests carry it. | The same dev run, on the top of the stack | The unlanded stack: its lines and its pull requests | The same, and rebases the stack as each one lands |
| A repository the operator does not develop, or an upstream project | None | No train. A finding or a drafted pull request for its owners. | A local branch, for the operator's own use | The local branch against its default branch | Posts the finding. Nothing is pushed unasked. |

What the code already enforces in the last three rows:

- An `org` or `external` policy refuses `auto` for `commit`, `push`, `pr` and `merge` (`lib/sd_pack/sd_repo_policy.py`). So the mode cannot push a slice there without the operator's word.
- The mode requests no reviewer. The repository's `policy.review` rules stand as they are.
- The lane blocks a stacked branch and says to land it by hand (`lib/sd_db/build_run_lane.py`). So the stack is the forge's, and the mode builds nothing for it.
- `contribution.via: fork` is declared and not acted on: prepare refuses it. So a pull request to an upstream project is drafted and opened by hand.

Product code that deploys from main cannot read a workflow setting and must not try. So in a team repository the mode never supplies the switch.

Where a person reviews, the cadence is the reviewer's. "At least daily" becomes one slice open for review at a time, with the next one ready.
The line seeds stay. A person reads less than a model, so the waiting seeds drop: 2 pull requests waiting is getting big, and 4 is too big.
No team train has run yet, so these two seeds rest on no evidence. Wrong costs an early recommendation, which blocks nothing.

### Preview data

A preview server knows its mode from its own config. No setting names it.
A `database` field that names a copy is copy mode. No such field is live mode.

| Mode | Presses | Cost |
| --- | --- | --- |
| Copy, refreshed nightly | A press that writes rows works, on the copy | The copy is up to a day old. It holds everything the live database holds, so it stays on the system disk beside it with the same permissions. |
| Live, read-only | The server refuses every POST at its one door (`dashboard/sd_dashboard/server.py`, `_post`) | Fresh data. No control can be tried. |

A copy protects rows only. A press that leaves the database is still real: a lane verb, a build, a service control, a publish, a merge.
So in both modes the preview refuses each POST that the execution journal records as a command, and each Run action (`Page.commands`, `Page.actions`).
Wrong costs one real side effect from a preview press. The risks name what is not yet verified here.

The refresh is one nightly job after the backup. It loads the newest verified snapshot into a temporary file, migrates it, and installs it over the copy in one SQLite transaction.
It renames no file: a running preview holds the copy open, and slice 5's test showed a renamed file keep the old rows.

### The size check

The check reads figures that exist. It recommends and never blocks.

| Figure | Source |
| --- | --- |
| Lines and paths not yet on main | `git diff --numstat` against the default branch in each open run's worktree of the item, as review reads it (`lib/sd_pack/sd_review_material.py`) |
| Commits not yet on main | `git rev-list --count` in the same worktrees |
| Time since the last landing | The newest merged lane entry of the item (`dashboard/sd_dashboard/lane_runs.py`) |
| Slices waiting for review | Ended runs of the item with no lane entry yet (`sd builds list`) |
| The last gate's time | That lane entry's seconds, from start to finish |

| State | Any of | Recommendation |
| --- | --- | --- |
| Fine | Under 2,000 lines, a landing in the last day, fewer than 3 slices waiting | None |
| Getting big | 2,000 lines, or 1 day with open work and no landing, or 3 slices waiting | Land what is reviewed now. Split what is left by area into slices that land in order. |
| Too big | 8,000 lines, or 3 days with no landing, or 6 slices waiting | Pause new work on the train until no slice waits for review |

The seeds come from the first train. 1,830 lines cleared review in two passes, and 23,479 needed five.
One day is the operator's "at least daily". 8,000 lines and 3 days are the lead's first proposal (note #157197).
Six waiting slices is what one lane run gates as a stack when `sd.lane_train` is unset.
Paths, commits and the gate's time show as figures with no threshold. One train gives no evidence for one.

"Split into a stack" means slices that land in order, each on main. The lane merges only into the default branch.

### Items and the lane

One item per train. Each slice is one teammate run on it, or one Build press.

| Step | Existing verb |
| --- | --- |
| Register the slice's run | `sd builds beat --start N --worktree W --branch B --budget M` |
| Name the item in a slice commit | A `Refs: sd:N` trailer. `Closes:` only on the last slice. |
| Land a slice | `sd-ship lane enqueue --item N --associate-only --title T --body-file F`, or a Build press |
| End the run | `sd builds beat N --end` |
| Land the last slice | `sd-ship lane enqueue --item N --deliver` |
| Close a train whose last slice only associated | `sd work deliver N <sha> --associated --reason TEXT` (`skills/sd-ship/references/delivery.md`, Umbrella items) |

The code left three gaps. Slice 8 closed the first.

1. Closed: a Build press lands a slice. A build whose commits name its item with `Refs:` alone enqueues `--associate-only` (`lib/sd_db/build_run_lane.py`). The merge returns the item to ready. In a mixed bundle the `Closes:` items deliver and the `Refs:` items return to ready. A branch that names no item of its build still ends blocked, and so does one whose slice is reverted. A blocked build's branch enqueued by hand (`sd-ship lane enqueue --build N`) lands the same way.
2. `sd builds beat --start` refuses a second open branch in a repository unless `--reason` is `state-move`, `in-lane` or `urgent` (`source:lib/sd_db/teammate.py::SECOND_BRANCH`). A slice is none of these. Question 2 rules it.
3. `--item N` refuses from a checkout of another repository, as `item_repository_mismatch` (`lib/sd_pack/sd_ship_no_item.py`). So one item cannot carry slices in two repositories. The `trains` field gives each further repository its own member item.

Auto-pickup may take the train again after a slice. That is wanted: the next build takes the next slice.
It cannot take it early. The item stays in progress while the lane holds the slice, and only the merge makes it ready.
To hold the train for a slice filed as its own item, make the train wait on that item (`blocked_by`). To stop it, park it. A park stays through the merge.

### Several repositories

Dark slices need no order between repositories. Each lands when it is ready, because nothing reads it until the switch is on.
Order matters only for the four kinds above, and there the rule is add first: the reader's repository lands before the writer's.
One hand step remains: a registry change on each machine, by the plugin verbs. The end of the train is one row for all repositories.

### A hosted flag service

A LaunchDarkly plugin is filed as sd-plugins sd:15926. This design builds nothing for it.
The seam is `preview_on`: one function answers every pack reader, so a later source changes one function.
Should that day come, a `switch` field on the declaration would name the source. It is not declared now.
Until that plugin exists, a team repository's flag is tracked by hand: a note on the train's item names the flag and its state.

### What is deleted, and what is added

| Deleted | Replaced by |
| --- | --- |
| The long-lived branch | Main, with the switch off |
| The script that copied the branch onto the preview | A second service of main's checkout, which restarts itself when the checkout moves |
| The review loop at the end | Each slice's own review, on a diff under 2,000 lines |
| The hand-kept pull request text | Each slice's own short body. Nothing generates one. |
| About 45 follow-up items | Lines in the next slice |
| The hand-run landing order | No order for dark slices |

| Mechanism | Replaces | Why reuse was not enough |
| --- | --- | --- |
| Setting key `sd.preview` | The branch as the place where unfinished work waits | No key says which unfinished work is on. It reuses the row store, `sd config` and Settings unchanged. |
| Variable `SD_PREVIEW` | The preview's worktree and its copy script | A row has one value per database, and the preview may share the live one |
| Declaration kind `preview` | The lead's scratch notes on how to start the preview | No kind describes a process. It reuses `sd db repo declare` and the column, with no migration. |
| Field `Page.preview` | Page modules that exist only on a branch | Pages register at the start, so the registry must know |
| The nightly refresh job | The shared live database | `sd db backup` writes the snapshot. Nothing loads one beside the live database. |
| The size check, one read | The landing day as the first warning | The figures exist. Nothing sums them per item. |

Not added: a command, a store, a table, a file kind, a page, a lane verb, a note kind or a generated pull request body.

## Non-goals

- It does not block. The size check recommends, and the operator rules.
- It does not gate a merge on the switch, and it adds no review of its own.
- It does not percentage-roll or target users. A train is on or off.
- It does not make a press on the preview safe outside the database.
- It does not preview a static site or a command-line tool in the first slices.
- It does not land a stack. Each slice merges into the default branch. A stack in a team repository is the forge's own.
- It does not supply the switch to a repository whose main reaches others, and it requests no reviewer.
- It does not change today's merge of pack sd:15785, which the operator approved as one merge.
- It builds nothing for a hosted flag service.

## Failure table

Each test is written by the slice that builds its step. None exists yet.

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| Read the switch | none | The database does not read | The reader raises unknown. It is never off. | `test_an_unreadable_row_is_unknown_not_off` |
| Read the switch | none | A satellite's older pack does not know the key | It reads nothing and runs the old code. The row is not an error there. | `test_a_pack_without_the_key_ignores_the_row` |
| Start preview | repository declaration | The write stops partway | One row write, whole or absent. Press again. | `test_a_refused_declaration_writes_nothing` |
| Refresh the copy | the preview's database | The job stops before the install commits | The old copy still serves. The next run starts again from the snapshot. | `test_a_refresh_stopped_before_the_commit_leaves_the_old_copy` |
| Refresh the copy | the preview's database | The snapshot's schema is older than the code | The job migrates the temporary file first. A failed migrate keeps the old copy and reports. | `test_a_failed_migrate_keeps_the_old_copy` |
| Refresh the copy | the live database | The job's target names the live file | It refuses a target that is the live path or a link to it | `test_the_refresh_refuses_the_live_database` |
| Press on the preview | rows of the copy, or none | A press runs a command that leaves the database | The preview refuses a journaled command and a Run action in both modes | `test_a_preview_refuses_a_command_and_a_run_action` |
| Press on the preview | none | A live-mode preview writes a row | Its one POST door refuses | `test_a_live_mode_preview_refuses_every_post` |
| Land a slice | main | The slice changes what runs with the switch off | Its review asks one question first: what runs when the switch is off. A squash merge is one commit to revert. | `test_off_registers_no_page_route_or_job` |
| Turn on for everyone | the `sd.preview` row | The row is written and no restart follows | The item's page shows on and not yet served until the restart, as Settings shows a pending plugin | `test_a_row_newer_than_the_start_reads_as_pending` |
| Turn on for everyone | the `sd.preview` row | The new code is wrong for everyone | Turn off removes the id, then one restart. No merge is needed. | `test_turn_off_removes_the_id_and_keeps_the_others` |
| Remove the switch | main | The row still names an id no code reads | The id does nothing. A later cleanup unsets it. | `test_an_id_no_code_reads_changes_nothing` |
| Roll back the pin | hub pin | The older code predates a slice the row turned on | The older code reads the switch as its commit knew it. Turn off first when the rollback passes the first slice. | `test_an_older_pin_reads_only_the_ids_it_knows` |
| Schema step | live database | Older code reads the new shape | The migration only adds, so the older reader sees what it saw | `test_the_previous_commit_reads_the_migrated_database` |
| Renamed setting | setting rows | A machine wrote the old key after the reader moved | The reader takes the new key, then the old, until the follow-up | `test_the_reader_takes_the_new_key_then_the_old` |
| Moved file | tree | A caller on an older pin opens the old path | The old path stays until the follow-up finds no caller | `test_the_old_path_still_answers` |
| Plugin registry change | machine config | A plugin uses a manifest key the landed pack refuses | The pack lands the key first. A plugin ahead of it is skipped alone. | `test_a_check_that_raises_skips_that_plugin_alone` (exists) |

## Slices

Each lands dark in a day. Each names what it leaves working on every machine.

1. This page. It associates and changes no behaviour.
2. The switch. `sd.preview` in `CORE_CONFIG`, `FLEET_KEYS` and Settings' `FLEET`, and `preview_on` with `SD_PREVIEW`. Nothing reads it yet. Settings lists one more row.
3. The declaration. Kind `preview` in both `DECLARATION_KINDS` tuples with its validator, for `served` and `none`. No reader yet.
4. The dashboard reads the switch. `Page.preview`, `SD_PREVIEW` in `source:dashboard/sd_dashboard/runtime.py::PASSED_THROUGH`, the preview strip, and the two refusals. A live server with the variable unset serves as before.
5. The preview service and its data. A second install under its own label prefix and config, and the refresh job. The job file is the system repository's. The live service does not change.
6. The Preview panel on the item's page, behind this train's own switch: state, address, slices. It only reads.
7. The size check: the figures, the state, the recommendation, and Today's row. Behind the switch.
8. A build whose commits name its item with `Refs:` alone enqueues `--associate-only` and leaves the item ready. This closes gap 1. It goes before slices 6 and 7. A branch with a `Closes:` trailer lands as before.
9. The controls: Start preview, Stop preview, Turn on for everyone, Turn off. Behind the switch.
10. Turn it on, by the control. Then one last slice removes the train's own switch and delivers the item.

Later, each its own item when a train needs it: the `static` kind, the `command` kind, a hosted switch source.

Team and upstream repositories add no slice. Slices 2 to 6, 8 and 10 do not change.
Slice 9 offers Turn on for everyone only where `policy.mode` is `managed`.
Slice 7 reads pull requests that wait for a person from data that exists: the alerts `lib/sd_db/pr_attention.py` files after each shadow sync, one for each pull request and state.
That data has two limits. It counts by repository, and "waiting on review" starts 24 hours after the pull request opened.
A live count for one train is a later slice, and only if the first team train needs it.

## Acceptance criteria

- [ ] With `sd.preview` unset and `SD_PREVIEW` unset, `dashboard/dashboard.sh pages` prints the same lines before and after each slice.
- [ ] `sd config set sd.preview 15925` writes a row, and `sd config get sd.preview` prints `15925` on a second machine.
- [ ] `sd db repo declare PATH preview '{"kind":"bogus"}'` refuses and writes nothing.
- [ ] A server started with `SD_PREVIEW=15925` serves a page whose `Page.preview` is 15925. A server without it answers 404 there.
- [ ] A POST to a live-mode preview answers a refusal, and the live database's revision does not move.
- [ ] The refresh job, killed after the load, leaves a copy that opens and passes `PRAGMA integrity_check`.
- [ ] The refresh job refuses a target that is the live database's path.
- [ ] The item's page shows each of the three size states for a fixture at 1,999, 2,000 and 8,000 lines.
- [ ] A slice enqueued with `--associate-only` merges, and `sd task show 15925` still reads open.
- [ ] After Turn on for everyone and one restart, the live server serves the page with the variable unset.
- [x] `git grep preview_on` finds no call that names 15925 after the last slice.
- [ ] For a repository whose `policy.mode` is `org`, the item's page offers no Turn on for everyone, and the size check names the pull requests that wait.
- [ ] `make check` exits 0 at each slice's head.

## Measurement

The lead of the next train owns it and notes the result on pack sd:15925. Due at that train's last slice, or 2027-01-31 if no train ended.

| Measure | Target | Read from |
| --- | --- | --- |
| Largest pull request of the train | Under 2,000 changed lines | Each lane entry's diff |
| Review passes per pull request | At most two | The review receipts |
| Time from a ruling to its slice on the preview | Median under one day | The decision note's time, and the lane entry's finish |
| Items filed after the last slice for earlier slices | None | `sd task show` of the train, and the items that name it |
| Steps at the end | One press and one removal slice | The item's notes |

## Risks

- Accepted: unfinished code is on main. A slice that leaks through an off switch reaches every machine. The review question and the off test are the guard, and both are tied to the slice's head.
- Accepted: in a team repository an off switch that leaks reaches customers. So the mode never supplies the switch there, and a flag is the team's own.
- Accepted: the switch is all or nothing per train. A train with two halves of different readiness needs two trains.
- Accepted: the copy is a second file with all workflow data. It stays on the system disk.
- Accepted: a new value of the switch shows only after a restart.
- Accepted: a build that ends its commits with `Refs:` by mistake returns a finished item to ready, and auto-pickup builds it again. The next builder finds the work on main. The other mistake, `Closes:` on a slice, closes the train.
- Not verified: that every write outside `Page.commands` and `Page.actions` stays inside the database. Slice 4 enumerates the POST routes and tests each.
- Not verified: that a second `dashboard.sh install` under another label prefix and config runs beside the first. Its comment says so (`dashboard/sd_dashboard/runtime.py`); it was not run here.
- Settled by slice 5: the job calls `sd_db.preview_copy.refresh_copy`, which takes the copy's path. `sd db restore` writes the database of the machine's home, so the job never calls it.
- Not verified: that Health's Services rows list the preview's service as eligible.
- Not verified: that a stored pull request alert can be tied to one train. It names the repository and the pull request, not the branch.
- The size check's pass is tied to the item id and to worktrees of open runs. A slice built outside a registered run is not counted.

## Open questions

Routine questions are ruled above, each with its reason. These seven differ in money, risk or a standing rule.

| # | Question | Options, the recommended one first |
| --- | --- | --- |
| 1 | The default data mode of a preview | Copy, refreshed nightly (Recommended): presses on rows work, the data is a day old, a second file holds all workflow data. Live, read-only: fresh data, nothing can be pressed, no second file. |
| 2 | A slice's branch while the repository's bundle branch is open. The standing rule is one open bundle branch per repository. | Ride the bundle (Recommended): the slice is one commit on the open bundle with a `Refs:` trailer, the rule stands, and the slice shares the bundle's review. A fourth start reason, `slice`: each slice gets its own pull request and review, and the rule gains an exception that costs a review, a rebase and a gate per slice. |
| 3 | Turn on for everyone | A confirm step (Recommended): it names the train and each page, route and job that turns on, and costs one more press. One press: faster, and a wrong press shows unfinished work on every machine until Turn off and a restart. |
| 4 | The name the operator sees | Preview (Recommended): the panel, the strip and Help say Preview, and "train" stays a word of this page. Train: one word for the change, which also means the lane's stack in Settings and Help. |
| 5 | The seed thresholds | 2,000 and 8,000 lines, 1 and 3 days (Recommended): from this train's numbers and the daily ruling. 1,000 and 4,000 lines, 1 and 2 days: recommends sooner, and names more trains as big on thin evidence. |
| 6 | Follow-ups found during a slice | A line in the next slice, no item (Recommended): it keeps the ruling of one item per train, and a line can be lost if the train stops early. One item each, as today: nothing is lost, and the train ends with a list to close by hand. |
| 7 | Whether a team repository that has a flag service takes dark slices by default | No (Recommended): a stack of small pull requests unless the operator names the flag for that train, because unfinished code on a team's main is the team's call. Yes by default: it lands faster, and it puts unfinished code behind a flag in a product others deploy. |
