---
title: Five session automations that remove prompts the operator types by hand
created: 2026-12-25
item: sd:15857
---

# Design: session-automations

The operator chose five automations on 2026-12-25. They are built after this page and land as one merge.
Items: pack sd:15857 (threads), sd:15855 (status), sd:15856 (recommended option), sd:15858 (build and enqueue), sd:15859 (morning run).

## Problem

The count covers 3,598 Claude Code session files of the last month on the hub, with 5,510 typed prompts.
About 1,317 of them fall in five families.

| Family | Typed prompts | Count |
| --- | --- | --- |
| Status | "what next here" 222 on 31 days, "status" 152, "status of the fixes" 69, "where is N" 36, similar asks 34 | about 525 |
| Approval | "yes" 111, "go" 27, a bare number or list of numbers 93, "do N" 9, "as recommended" 9, "done" 17 | about 265 |
| Threads | "collect followups" 174 on 25 days, "exit check" 41 on 14 | 215 |
| Dispatch | "address N" 104, "commit merge" 21, "set sd:N ready and queue a build" 19, "build N" 17, "file it" 14, "raise sd:N to pN" 9 | about 190 |
| Morning | "triage" 88 on 26 days, "health check" 34 on 20 | 122 |

What the code does today:

- **Threads.** The collection runs only "when the operator says" so (`skills/sd-next/references/open-threads.md:3`).
  The pack registered no hook at a session's stop (`source:bin/sd_install.py::HOOK_SPECS`).
- **Status.** `/api/now` already holds each open headless run and teammate run, with its due time (`dashboard/sd_dashboard/now_screen.py:1099-1144`).
  Today draws them only inside a row's Details (`dashboard/sd_dashboard/v2/static/today.js:201`).
  `today.push_due` pushes each failure once, and "Success pushes nothing" (`source:lib/sd_db/today.py::push_due`).
- **Approval.** Next steps are "a numbered list the operator picks from by number" (`skills/sd-next/SKILL.md:32`), and the run then stops (line 20).
  A run rules only a question whose options "do not differ in money, risk, a standing ruling or scope" (`skills/_shared/references/decide-ask-record.md:8`).
- **Dispatch.** Tasks' Build route called the queue verb that took ready items only (`dashboard/sd_dashboard/builds.py:247`).
  That verb refuses a planning item (`lib/sd_db/build_queue.py:134-138`).
  The CLI verb sets it ready first (`lib/sd_db/build_lane.py:116-122`).
  A headless build enqueues itself after its review (`lib/sd_db/build_run.py:12-15`).
  A lead "enqueues only on a clean pass" (`skills/sd-ship/references/lane-rules.md:36`); no sentence said whether it waits for a word.
- **Morning.** The system repository's `local-night-triage` settles one machine's job alerts at 08:40 (`local-cron-jobs/examples/night-triage.job`).
  No job runs `references/triage.md` or `references/health.md`; both open with "Run when the operator says".

## Approach

Each automation reuses a read, a verb or a hook list that exists. The new things are one hook file, one config key and one job file.

### The switch: `sd.auto`

One key in the core config table (`source:lib/sd_pack/sd_lib.py::CORE_CONFIG`): a comma list of `threads`, `push`, `rule` and `enqueue`.
It is a machine key, so it stays in that machine's `config.json` (`lib/sd_pack/sd_main_config.py:56-63`).
Unset turns all four off. It replaces the typed prompt as the way to start each automation.
The morning run needs no name in it: its job file and profile line are its switch, as for every job.

Options weighed:

1. One list key (chosen): one line to read, and one place to see what runs unasked.
2. Four `on|off` keys: simpler toggles, but four keys for one question.
3. No key, text only: nothing to add, but no machine can turn one automation off alone.

### 1. Threads: a Stop hook (sd:15857)

**Where hooks live.** Two places register Claude Code hooks today.
The pack's `HOOK_SPECS` listed seven entries before this row; `sd_install.py --user` writes them to `~/.claude/settings.json` and removes them on uninstall (`source:bin/sd_install.py::HOOK_SPECS`).
The system repository adds the SessionStart line that prints `sd today`, and its PreToolUse guards (`local-machine-setup/claude_settings.py:84-89`).
The Stop hook reads a pack reference and knows nothing of the system repository, so it is the pack's.
It is one file, `bin/sd-session-threads`, and one row: `("bin/sd-session-threads", "Stop", ("",))`.
`sd_install.py --user` on a machine registers the row. `make setup` runs `sd_install.py --serve`, whose render writes the same rows (`source:bin/sd_install.py::cmd_serve`); read in the code, not run here. The system repository needs no change.

**What it does.** When it speaks, it prints `{"decision": "block", "reason": <text>}`, the form `bin/sd-builder-guard:184` already uses.
The text tells the session to run the open-threads collection now, without asking, and then stop.
`open-threads.md` gains one section for that run, "Unprompted", which the hook's text names: skip step 0, file each question and do not ask it, budget 5 minutes.

**Decision order.** The first rule that matches ends the hook. Every rule but the last is silent: exit 0, no output.

1. `sd.auto` does not name `threads`, or the config does not read.
2. The input is not a JSON object, its event is not `Stop`, or it names no session and transcript.
3. `stop_hook_active` is true: a stop hook just continued the session. The hook is always silent then.
   It records the transcript's size only when its own marker is younger than 30 minutes: then the collection just ran.
   The flag is true after any stop hook's block. Another hook's block moves nothing, so that work stays to collect.
4. `agent_id` or `agent_transcript_path` is present, or `transcript_path` sits in a `subagents` folder: a subagent or a teammate (`bin/sd-session-beat:17-19`).
   The hook reads this rule before rule 3: a teammate shares its lead's session id, and its stop must not move the lead's marker.
5. `SD_BUILD_RUN` is set: a builder (`lib/sd_db/build_run_dispatch.py:565`).
6. `OTEL_RESOURCE_ATTRIBUTES` names `sd.job=`: a scheduled run (system `local-cron-jobs/cron-jobs.sh:1994-2005`).
7. `CLAUDE_CODE_ENTRYPOINT` is not `cli`: a `claude -p` run reads `sdk-cli`, and any other surface is silent too.
8. `background_tasks` or `session_crons` is not empty: the session waits and will stop again.
9. The marker is younger than 30 minutes: one collection per session per half hour.
10. The transcript after the marker's offset holds no call of Edit, Write, MultiEdit, NotebookEdit, Bash or Agent: no work.
11. Else speak, and write the marker first.

The payload fields are Claude Code's `StopHookInput` and `BaseHookInput` declarations, read on 2026-12-25.

From the Claude Code hooks documentation, not run here:

- Stop covers the main agent only; a subagent fires SubagentStop. So rule 4 is a second defence for a subagent.
- A teammate's stop is not documented. The documentation lists no `agent_id` for Stop; the type declarations carry it as optional.
- The harness ends a stop-hook loop after eight continuations in a row. Rule 3 ends it after one.
- Stop does not run on a user interrupt, and an API error fires StopFailure. Neither reaches the hook.
- Stop takes no matcher. A command hook's default timeout is 600 seconds. An async hook cannot block, so this hook is synchronous.
- No field says a run is headless. Whether Stop fires under the Agent SDK is not documented.

From two real `claude -p` runs in the lead session on the hub, 2026-12-25 15:35 MST, Claude Code 2.1.358:

- Stop fires under `claude -p`.
- In that run's Stop hook, `CLAUDE_CODE_ENTRYPOINT` read `sdk-cli`.
- The run was nested in an interactive session whose own value is `cli`. So a nested `-p` run does not inherit `cli`.
- The payload held exactly 13 keys: `background_tasks`, `context_window`, `cwd`, `effort`, `hook_event_name`, `last_assistant_message`, `model`, `permission_mode`, `prompt_id`, `session_crons`, `session_id`, `stop_hook_active`, `transcript_path`.
- It held no `agent_id` and no headless field. `permission_mode` read `auto`, and `stop_hook_active` read false.

So rule 7 holds as designed: the hook speaks only on `cli`, and slice 4 has no stop condition.

From a teammate of an interactive lead on the hub, 2026-12-25:

- A teammate reads `cli`: in its Bash tool, `CLAUDE_CODE_ENTRYPOINT` reads `cli`. So rule 7 gives a teammate no cover: rule 4 is its only line.
- A teammate's PreToolUse payload carries `agent_id`: the beat hook marks its Bash calls.
- Its transcript sits at `<project>/<session>/subagents/agent-<name>-<id>.jsonl`.
- Transcripts do not settle what its stop fires: neither the teammate's nor the lead's records a Stop hook event, though one Stop hook is registered in the user settings.

So rule 4 is wider than `agent_id`, on the silent side only, and it stays unverified: no teammate's Stop payload was read.
Not verified: rule 4 for a teammate. Also not verified: the variable's value in the desktop app, an IDE extension and a cloud session.
Not verified: rule 6 on the hub. Claude's settings `env` beats the environment for `OTEL_RESOURCE_ATTRIBUTES` (system `local-cron-jobs/cron-jobs.sh:1994-2005`), so a job that runs `claude` itself may hand a hook the value with no `sd.job=`. Rule 7 still silences every `-p` run. The lead reads one real hook environment before `threads` goes on anywhere.
The check for each: one real stop of that kind, read once. The risks say what each costs until then.

The marker is one small file per session, `$XDG_STATE_HOME/sd/threads/<session>.json`, beside the lane state the pack keeps there (`lib/sd_pack/sd_lib.py:344`).
The hook deletes markers older than 7 days when it speaks.
The hook reads at most 2 MB of transcript; more than that after the offset counts as work.

**Cost when silent.** No model call, no database, no network. Rules 1 to 9 read one config file and one marker.
Measured on the hub at load 7: the interpreter starts in 0.01 s, and `import sd_lib` takes 0.04 to 0.05 s.
The built hook, as a process at load 7: 0.04 s with the key unset, and 0.04 s with it set on a path that ends at rule 8.
The suite holds the import, not the clock: a wall-clock assert would fail on a loaded gate.
The hook does not import `sd_db`: that import took 0.08 to 0.19 s.

**Fail-open.** Any exception lets the session stop: exit 0, one line on stderr, as `bin/sd-builder-guard:180-181` does.

Options weighed:

1. A command hook on Stop (chosen): no cost when silent, and one pure function to test.
2. A prompt hook that asks a small model at each stop. It judges "task finished" better. Each stop costs a model call.
3. A sentence in the instructions only: no mechanism, but the instructions say it today and the operator typed it 215 times.

### 2. Status without asking (sd:15855)

**Running now.** One table on Today, drawn from `/api/now`'s `builders` and `queues` documents, which the page already reads.
Columns: Item with its repo, Kind (teammate, build, lane entry), Stage, Started, Due, State. It sorts by due time; a row with none sorts last.
Empty reads "Nothing is running." A failed read reads "Runs were not read" with the reason, from the `error` field (`now_screen.py:1108-1109`).

**Lane track.** The same rows, drawn as a track above the table. Each lane entry is one marker at its stage.
Each builder is one ring that drains toward its due time.
The stage names are the ones Today has (`now_screen.py:1030-1031`). The table stays as the accessible form.
The lane records one time per entry, `since`, and no time per stage (`lib/sd_db/today.py:504-506`). So a marker shows its stage and no stage duration.

**Pushes.** `today.push_due` gains three row kinds beside its failures. The tick's `push_failures` sends them (`source:lib/sd_pack/sd_operations.py::push_failures`, called by `tick`).
No new job and no loop: the dispatch tick already runs it, and only the hub pushes.

| Key | Event that exists | Title |
| --- | --- | --- |
| `landed:<repository>:<entry>` | the lane entry's newest checkpoint reads merged | `<item ref> landed` |
| `ended:<run>` | `teammate.end` set the run's outcome (`lib/sd_db/teammate.py:366-381`) | `<item ref> builder ended` |
| `overdue:<run>` | `teammate.overdue` answers for an open run (`lib/sd_db/teammate.py:328`) | `<item ref> builder over budget` |

Failures keep their keys and texts (`lane:…`, `build:…`), so no old failure goes out twice.
Each new kind reads the last 2 hours only. An older end is no news. The first tick after the switch then sends no day of landings.
`notify_operator` writes `pushed:<key>` once a channel took the message, and the read skips that key (`source:lib/sd_pack/sd_notify.py::notify_operator`, `source:lib/sd_db/today.py::push_due`).
The body is the dashboard link of the item. The three new kinds go out only while `sd.auto` names `push`.

### 3. Take the recommended option (sd:15856)

The pack ships no standing-authority text: `templates/` holds `design.md` alone, and no tracked file holds "Ask only for".
Those lines are the operator's private instructions. The pack's part is three files.

A step taken unasked is recorded as a question and its answer, both written by the session.
Reason: Decide's Reverse works only on a ruling that answered a question (`lib/sd_db/workflow.py:1846-1849`).
`sd task note N … --answers Q` writes that form in one transaction (`lib/sd_pack/sd_work.py:1374-1377`).
So the operator sees the step under its session in Rulings by session (`dashboard/sd_dashboard/decisions.py:126-150`) and presses Reverse.
Reverse reopens the question; it waits in Decisions with its options. No new note kind, field or control.
The mark is the ruling's first words, `Taken unasked:`.

**Wording.** `skills/_shared/references/decide-ask-record.md`, section "Decide or ask". Lines 8 and 9 stay. Line 10 stays: "Ask the operator every other question."
Five lines go in before it:

> - While `sd config get sd.auto` names `rule`: a step can be undone when one command or one revert puts back all it changed, nothing it wrote left the managed repositories, and it reached no other person.
> - Take the option you recommend for such a step: file its question, answer it at once, do the step, and report it in one line.
> - Write the answer as `sd task note N $'Taken unasked: <option>. Reason: <why>. Cost if wrong: <cost>. Undo: <command>' --kind decision --answers <note>`.
> - These always ask, whatever the setting: a delete, an irreversible action, publishing outside managed repositories, new spend, a security or privacy risk, reversing a standing ruling, and a scope two readings make different work.
> - An action that reaches another person always asks too: a message sent or drafted to a person, a post to a channel, a page in a shared space, a review request, a comment on someone's pull request or ticket.

The note is written in `$'...'`, as the question line beside it is. A double quote would run a command the `Undo:` text holds, and `test_a_decision_note_carries_its_text` refuses that form.

Line 13 stays: "With no operator present, file each question and skip the asking". An unattended run takes no step unasked.
Line 14, old: "End the run with a veto table of the routine rulings: item, ruling, reason. The operator vetoes a row by saying its item."
New: "End the run with a veto table of the routine rulings and the steps taken unasked: item, ruling, reason. The operator vetoes a row by saying its item, or with Reverse on Decide."

`skills/sd-next/SKILL.md`:

- Line 20, old: "4. Walk the waiting questions, then stop."
  New: "4. Walk the waiting questions. Then start step 1 of Next steps yourself when `references/decide-ask-record.md` lets you take it, and say so; else stop."
- Line 32, old: "a numbered list the operator picks from by number. Put the recommended step first and mark it."
  New: "a numbered list. Put the recommended step first and mark it. The operator redirects by number; with no word, the session takes step 1 when it can be undone."
- Line 82, old: "Never write anything but the question and decision notes of the walks above, and a grill item's close".
  New: the same, plus "and what the step it takes unasked writes".

`WORKFLOW.md:40` stays: "Do not replace required approval with a proposal that the user can veto afterward."
One sentence follows it: "A step `sd.auto` covers needs no approval; `skills/_shared/references/decide-ask-record.md` names that class and what always asks."
Both sentences name the file by a path that resolves where the sentence stands.

`references/triage.md` step 2 gains one line: a reversed `Taken unasked:` ruling with a new answer gets its `Undo:` line carried out first, once the state that line names is the state now; else the run notes that and skips the Undo (sd:15856: the ruling is recorded before its step).

**Ask-class.** A delete of any kind. An irreversible action. Publishing outside managed repositories. New spend.
A security or privacy risk. Reversing a standing ruling. A scope two readings make different work. None of these is removed.

**Reaching another person.** The lead's cross-design rule of 2026-12-25 names one more class, for sd:15856 and sd:15858.
An action that reaches another person is never a step that can be undone. It asks, as today.
The class has five members:

- a message sent or drafted to a person;
- a post to a channel;
- a page in a shared space;
- a review request;
- a comment on someone's pull request or ticket.

A plugin that sends to teammates who opted in is inside this class: its sends ask.

### 4. Build and enqueue without a word (sd:15858)

What already happens with no word:

- `sd builds build N` sets a planning item ready and queues it in one transaction (`lib/sd_db/build_lane.py:116-122`).
- A headless build reviews, fixes and enqueues itself. The lane merges where the repository's row allows it (`lib/sd_pack/sd_lane_train.py:108-123`).
- Its supervisor refuses a member that names a `docs/work` design with no failure table (`source:lib/sd_db/build_run_lane.py::LaneSteps.unplanned`).
- `lane enqueue --build` refuses a branch with no passing lead review, and a member with a question since its run started (`lib/sd_pack/sd_lane_checks.py:232-235`, `284-288`).

What still waited, and the change:

- **Tasks' Build.** Three gates held a planning item, not one call site, so all three change.
  The row's Build is on for a planning row (`dashboard/sd_dashboard/v2/static/commands.js:254`), and off for every other status that was off.
  The dialog's plan takes it and marks it (`dashboard/sd_dashboard/builds.py:138`): `build._item` with `lift` reads a planning item as ready. The dialog says "planning now: Build sets it ready and queues one build".
  The route calls `build.queue` with `planning=True` (`dashboard/sd_dashboard/builds.py:247`): the page's revision check, the ready step and the queue in one transaction.
  The ready step is `source:lib/sd_db/workflow.py::ready_planning`, taken out of `queue_again`, which calls it too: one copy.
  The route does not call `queue_again`: that verb also turns a ready item whose bundle ended into a Retry or a Fix of the whole bundle.
  Retry and Fix keep their controls on Queue's Builds panel, and a ready item builds from Tasks as before. No second button.
  On Today a planning row keeps Set ready as its primary action; Build is on beside it.
- **A session-led build.** `lane-rules.md` gains two lines after the build watch line, at lines 39 and 40.
  "A lead enqueues its build with no word from the operator, while `sd.auto` names `enqueue` and `repo.runner_merge` is `auto`. Its review passed at the head and the touched suites passed first."
  The same line then names two heads the lane takes with no such pass, which wait for the operator:
  the fix head of a one-round branch whose first round blocked (`skills/sd-ship/references/lane-rules.md:22`), and a head whose review blocked and whose blockers are all ruled.
  So "passed at the head" has one reading.
  The second line: "It waits for the operator in three cases. The setting is `manual`, has no row or does not read. A member that names a `docs/work` design has no failure table. A blocker or a question is open on a member."
- **The missing check.** Every `sd-ship lane enqueue` gains the supervisor's failure-table refusal, not `--build` alone.
  A lead's own build is a teammate run, which writes no title and body file (`lib/sd_db/teammate.py:5-11`), so it cannot use `--build` (`lib/sd_pack/sd_lane_checks.py:162-174`). It uses the long form, which checked no table.
  The supervisor's rule is one module-level function now, `unplanned` in `lib/sd_db/build_run_lane.py`, built on `build.mechanism` and `failure_table`.
  `source:lib/sd_pack/sd_lane_checks.py::enqueue_entry` asks it through `source:lib/sd_pack/sd_lane_owners.py::refuse_unplanned`, in the hub call that holds `refuse_teammate`, before the push.
  It reads the whole set: the item, each `--item` and each cited close. A member that names a design with no table refuses and nothing is queued.
  With no such member it runs no git command. No mark says so: the item's title or body names the design (sd:15879).
  Before, the rule was text for a lead's branch: a change to a guard gets a failure table before round 1 (`skills/sd-ship/references/lane-rules.md:28`).

The third wait stays text for the long form: it checks no lead pass and no open question.
Code cannot tell an asked enqueue from an unasked one, and the operator may enqueue past a question on purpose.

`sd-ship` keeps `disable-model-invocation: true`. The lead runs the lane verb, as the supervisor does.
The lead rule requests no review and posts no comment: both reach a person, and the Copilot line stays as it is, right after the rule (`skills/sd-ship/references/lane-rules.md:41`).
`repo.runner_merge` stays the per-repository switch: `manual` makes the lead wait there.

### 5. The morning run (sd:15859)

What runs today (system repository, read only): `needs-sweep-nightly` closes stale Attention rows at 07:50.
`night-triage` claims and settles this machine's job alerts at 08:40, bounded 55 minutes.
It holds no merge, push, mail or Slack tool (`local-night-triage/README.md`, step 3).
`health-check` files its findings as report alerts at night. `nightly-review` files up to five suggestions at 06:15.
None of them triages items, builds or lane entries, and none runs the machine health reference.

The morning run is one job file, `local-cron-jobs/examples/morning-run.job`, in the shape of `kiss-audit-weekly.job`: the reference file is the prompt.
It runs `references/triage.md` for each repository whose lane the hub hosts, then `references/health.md`.
Both references gain one line for a run with no operator. It files each question, and runs no lane retry and no adjudication.
It lists those rows as "needs a session".
Slot: 09:40 local, after night triage's bound, so an alert it holds is settled or released first. Hub only, in the hub's host folder.

Authority, set by the job's tool list and not by prose alone:

- Allowed: `sd` reads, `sd task status|note|edit|add`, `sd builds build`, `sd builds cancel`, git reads, `health-check.sh check`.
- Denied by pattern: `sd task note` with `--answers`. The pattern holds in the plain spelling only: `--a`, `--ans=N` and `--answer` reach the same flag.
- Refused by `sd` itself: the job exports `SD_NOTE_KINDS=comment,question,decision` on its `claude` call. `sd task note` reads the parsed line, and an answering note reads as the word `answer` (`source:lib/sd_pack/sd_work.py::_refuse_note_kind`). So the run writes its routine rulings and answers no waiting question.
- Not covered by that switch: `sd note resolve` closes an open question with no ruling. The job's tool list does not hold that verb.
- Absent: `git push`, `sd-ship`, `gh`, `rm`, mail, Slack, Notion, Drive and every MCP writer. It never pushes, merges, deletes or sends.
- It skips an alert another run claimed under 24 hours ago, the rule night triage follows.

It ends with one report line per section and the `RESULT:` line; the job's report shows on the dashboard. With nothing waiting it files nothing.

Options weighed:

1. One job file whose prompt is the two references (chosen): no code, and the job and the typed run read one procedure.
2. Widen `local-night-triage`: one run fewer, but it mixes a per-alert JSON contract with a free-form triage.
3. A new tool folder with its own script: testable steps, but a third copy of claim, bound and report code.

## Opt-in and off switch

| Automation | On | Off, and what off does |
| --- | --- | --- |
| Threads | `sd config set sd.auto` with `threads` on that machine | Leave `threads` out: the hook reads the config file and exits; no other read, no write, no message |
| Pushes | `push` in `sd.auto` on the hub | Leave it out: the three new kinds are not read; failures push as before |
| Recommended option | `rule` in `sd.auto` on the machine the session runs on | Leave it out: sessions ask as before |
| Lead enqueue | `enqueue` in `sd.auto`, and `repo.runner_merge` `auto` | Leave it out, or set the repository `manual`: the lead reports a clean review and waits |
| Morning run | Copy the job file, add the profile line, `cron-jobs.sh install morning-run` | Remove the profile line and the job file; the cron stage uninstalls it |

The Running now table, the lane track and Tasks' Build are page changes with no switch: they run nothing by themselves.

## Privacy and security

- A push leaves the machine through the operator's own channels, as failure pushes do today. It carries an item ref, a state and a dashboard link.
  A failure push already carries the item's title (`today.py:681-695`). The new kinds carry no title: see the open question.
- The Stop hook sends nothing. It reads one config file, one marker and the session's own transcript on disk.
- The morning run reads item notes, and an item filed from an outside issue holds text anyone can write.
  So the run holds no tool that pushes, merges, deletes or sends, and it cannot answer a question.
- A step taken unasked never publishes and never reaches a person: the reversible class excludes both.
- Nothing here writes a name, an address or a place into a tracked file. Job files and `config.json` stay in the config folder.
- A recorded hook payload holds a real session id and path. No test fixture is a recorded file: each is synthetic.

## Non-goals

- Nothing leaves the ask-class; reaching another person is named beside it.
- No "exit check" at a stop: the hook files threads; it stops no agent and commits no work.
- No ETA for a lane entry, and no time per lane stage: the lane records neither.
- No push for a headless build that ends done: its lane entry's landing is the news.
- No lead enqueue in a `manual` repository, and no change to `sd-ship`'s `disable-model-invocation`.
- No mail, Slack, Notion or Drive tool in the morning run.
- No edit of the operator's private instructions by the pack.

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| Stop hook, headless run | none | A `claude -p` run is told to collect, and its caller reads a report where it expects JSON | Rule 7 speaks only for entrypoint `cli`, and a `-p` run read `sdk-cli` on 2026-12-25; rules 5 and 6 name builders and jobs; today no hook runs | `test_a_print_run_a_builder_and_a_job_stay_silent`, on a synthetic payload |
| Stop hook, other surface | none | A desktop, IDE or cloud session reads a value the hook does not know | Silent: no collection there until its value is read once and added to rule 7 | `test_an_entrypoint_other_than_cli_is_silent` |
| Stop hook, loop | marker file | The collection's own stop triggers a second collection | Rule 3 is silent on `stop_hook_active` and records the offset while this hook's marker is under 30 minutes old | `test_stop_hook_active_is_silent_and_marks_collected` |
| Stop hook, another hook's block | none | Another stop hook continues the session, and rule 3 marks a collection that never ran | Silent, and the marker moves only when this hook spoke in the last half hour | `test_another_hooks_continuation_is_silent_and_marks_nothing` |
| Stop hook, teammate | none | A teammate or subagent files its lead's threads, or moves its lead's marker | Rule 4 is silent on `agent_id`, on `agent_transcript_path` and on a transcript in a `subagents` folder, and is read before rule 3; a subagent fires SubagentStop; a teammate is not verified | `test_an_agent_id_is_silent`; a teammate whose payload holds none of the three has no test until one real stop is read |
| Stop hook, waiting lead | none | A lead that waits on builders collects at every turn | Rule 8 is silent while background work or a session cron exists | `test_background_work_is_silent` |
| Stop hook, quiet session | none | A session that only read is interrupted | Rule 10 finds no writing call and is silent | `test_a_reading_session_is_silent` |
| Stop hook, error | none | A broken marker, config or transcript blocks every stop | Any exception exits 0 with one stderr line; an unreadable marker reads as none | `test_a_broken_marker_and_a_raised_error_let_the_session_stop` |
| Stop hook, cost | none | The hook slows each turn | Silent paths import no `sd_db` and open no connection | `test_a_silent_run_imports_no_sd_db` |
| Stop hook, off | none | The hook acts on a machine that did not opt in | Rule 1 exits before the payload is read | `test_an_unset_key_is_silent` |
| Collection, crash | question note | The session stops between filing a thread and ruling it | The item or question is filed; a rerun under the same ref refuses and names it | `test_the_unprompted_collection_files_and_asks_nothing` (text pin) |
| Collection, pointer | none | The hook's text names a section the reference no longer holds | The text and the heading are pinned together | `test_the_text_names_a_section_the_reference_holds` |
| Step taken unasked | question and ruling notes, then the step | The session takes a delete, a publish or a spend as "can be undone" | The new lines name what always asks; today it asks everything not routine | `test_the_ask_class_is_named_whatever_the_setting` (text pin) |
| Step taken unasked, reaches a person | none | The recommended option would send or publish to a person | It asks, as today: the fifth new line names the class whatever the setting | `test_an_action_that_reaches_a_person_always_asks` (text pin) |
| Step taken unasked, crash | question note | The session stops after the question, before its answer | The question waits in Decisions; no step ran | `test_the_question_is_filed_before_the_step` (text pin) |
| Veto | reversal note | Reverse refuses a ruling that answered no question | The ruling is always written with `--answers` | `test_a_taken_unasked_ruling_reverses_and_reopens_its_question` |
| Unattended run | none | An unattended run takes a step unasked or answers a question | Line 13 stays; the morning job denies `--answers` by pattern and exports `SD_NOTE_KINDS`, which refuses the answer in every spelling | `test_an_unattended_run_files_and_does_not_take` (text pin) |
| Answer guard, unset | note | The switch changes a session that sets no limit | Unset allows any note, as before | the `--answers` tests of `TaskCLI` in `tests/test_sd_work.py` |
| Answer guard, decisions allowed | none | A run allowed `decision` notes answers a waiting question | An answering note reads as `answer`: a list without it writes a bare decision and refuses `--answers`, `--a`, `--ans=N` and `--answer` | `test_a_run_that_may_write_decisions_answers_only_with_the_answer_word` |
| Answer guard, answer named | ruling note | A run that may answer is refused | A list with `answer` passes | same test |
| Answer guard, other callers | none | A sweep limited to `action` gains an answer or a decision | `action` refuses both as before; an empty or unknown list allows nothing | `test_a_run_limited_to_action_notes_writes_no_decision_and_no_answer` |
| Answer guard, resolve | question note | `sd note resolve` closes an open question with no ruling; it reads no limit | Not covered by the switch: the morning job's tool list holds `sd note list` only | system: `test_the_morning_job_allows_no_push_merge_delete_or_send` |
| Morning run, texts | none | The run reads "ask the operator" and "retry the lane" in its two texts | Each text holds one line for a run with no operator | `test_a_run_with_no_operator_files_and_lists_what_needs_a_session` (text pin) |
| Tasks' Build, planning | item status, queued build | The ready step lands and the queue refuses | One transaction in `build.queue`: the item stays planning and no build is queued | `test_a_refused_build_of_a_planning_item_leaves_it_planning` |
| Tasks' Build, stale page | none | The page read an older revision of a planning item | The revision check runs before the ready step: 409, nothing written | `test_a_refused_build_of_a_planning_item_leaves_it_planning` |
| Tasks' Build, ready | queued build | A press of a ready item changes | Same path as before; `planning` only adds the ready step | `test_build_takes_a_planning_item_sets_it_ready_and_queues_one_build`, the other `BuildRoutes` tests |
| Tasks' Build, blocked or done | none | A status other than ready or planning is taken | Refused as before: 409, nothing written | `test_build_refuses_a_blocked_an_in_progress_and_a_done_item_with_409_and_writes_nothing` |
| Tasks' Build, page | none | The row or the dialog still refuses a planning item | The row's `when` and the plan take it, and the dialog says the press sets it ready | `test_build_on_a_planning_item_sets_it_ready_and_queues_it` (DOM), `test_the_plan_takes_a_planning_item_and_marks_it_for_the_dialog` |
| Lead enqueue, `manual` | branch on origin | A lead pushes a branch in a repository set to ask | The rule names `auto` only; a wrong enqueue stops `prepared`, and `lane cancel` takes it back | `test_the_lead_rule_names_auto_and_the_three_waits` (text pin) |
| Lead enqueue, mechanism | none | A guard change is queued with no failure table | Every `lane enqueue` refuses before the push and queues nothing, the long form and `--build` alike | `test_enqueue_build_refuses_a_mechanism_member_with_no_failure_table` |
| Lead enqueue, table present | queue entry | The refusal holds a member that has its table | A table in the body, or in a design.md at the head that names the item, passes | `test_a_mechanism_member_with_a_failure_table_in_the_body_enqueues` |
| Lead enqueue, no mechanism | queue entry | The check slows or breaks every enqueue | No marked member: the check runs no git command | `test_an_enqueue_with_no_mechanism_member_reads_no_tree` |
| Lead enqueue, risk unreadable | queue entry | An item's `fields` does not parse | It reads as not marked, as the supervisor reads it. Cost: such a mechanism item queues with no table | `test_an_enqueue_with_no_mechanism_member_reads_no_tree` |
| Lead enqueue, hub silent | none | The hub does not answer the check | The enqueue refuses `hub_unavailable` before the push | `test_a_hub_that_does_not_answer_the_mechanism_check_queues_nothing` |
| Lead enqueue, blocker | none | A branch with an open blocker or question is queued | `--build` refuses: no passing lead review, or a held member. The long form does not: that wait is text | `EnqueueFromBuild` in `tests/test_sd_lane.py`; none for the long form |
| Push, retry | `pushed:<key>` watermark | A tick sends one end twice | The read skips a pushed key; a failed send writes `unsent:<key>` and tries again | `test_a_landed_entry_is_pushed_once_over_two_ticks` |
| Push, switch-on | watermarks | The first tick sends every old landing | Each new kind reads 2 hours only | `test_an_end_older_than_two_hours_is_not_pushed` |
| Push, off | none | A push goes out with `push` unset | `push_failures` drops the three new kinds | `test_the_new_kinds_need_the_switch_and_failures_do_not` |
| Morning run, authority | item rows, queued builds | The run pushes, merges, deletes or sends | The tool list holds none of those tools | system: `test_the_morning_job_allows_no_push_merge_delete_or_send` |
| Morning run, claimed alert | none | It works an alert another run holds | It skips a claim under 24 hours old | system: `test_the_prompt_skips_a_fresh_claim` (text pin) |

A text pin holds a sentence, not a session's behaviour. The risks below say what that leaves open.

## Slices

All seven ride one merge; each also lands alone and leaves the system working.

1. **Tasks' Build sets ready (sd:15858).** The row, the dialog's plan and the route, with one shared ready step. Works: Build on a planning item. A ready item builds as before.
2. **Running now and the lane track (sd:15855).** Page only, no new read. Works: Today shows open runs and entries.
3. **`sd.auto` and the three pushes (sd:15855).** The key, the `push_due` rows, the switch. Unset key: failures push as before.
4. **The Stop hook (sd:15857).** The hook file, its `HOOK_SPECS` row, the unprompted paragraph, Help's hook list. Unset key: the hook is silent.
5. **The recommended-option wording (sd:15856).** Three files and the triage line, with their text pins. Unset key: sessions ask as before.
6. **The lead rule and the enqueue refusal (sd:15858).** Two lines and one check in `enqueue_entry`. The refusal holds with the key unset too.
7. **The morning run (sd:15859; system sd:15853).** The two reference lines and the `answer` word of `SD_NOTE_KINDS` here; the job example and its test in the system repository.

At merge time the lead sets `sd.auto` on the hub and installs the job.
The operator's private instructions gain one line that points at `decide-ask-record.md`.

## Acceptance criteria

- [ ] `make check` exits 0 at the landing head, and the system repository's `make check` exits 0 with the job example.
- [ ] With `sd.auto` unset, `bin/sd-session-threads` on a synthetic Stop payload prints nothing, exits 0 and takes under 100 ms.
- [ ] With `threads` set, the same payload after a Write call prints one `decision` `block`. A second run within 30 minutes prints nothing.
- [ ] A synthetic payload with the 13 keys of the `-p` run, under entrypoint `sdk-cli`, prints nothing with `threads` set.
- [ ] No test fixture holds a recorded payload: each uses example paths and an example session id.
- [ ] One real teammate stop is read before `threads` is set on a machine that leads teams. A note on pack sd:15857 holds the result.
- [ ] `decide-ask-record.md` names the reaches-a-person class, and `test_an_action_that_reaches_a_person_always_asks` passes.
- [ ] `sd config set sd.auto bogus` refuses; after `sd config set sd.auto threads,push`, `sd config get sd.auto` prints `threads,push`.
- [ ] On Tasks, Build on a planning item answers 200; the item reads ready and has one queued build.
- [ ] Today with no open run reads "Nothing is running." With a failed read it reads "Runs were not read".
- [ ] One merged lane entry leaves one `pushed:landed:<repository>:<entry>` row after two dispatch ticks.
- [ ] On Decide, a ruling that starts `Taken unasked:` shows under its session; Reverse puts its question back in Decisions.
- [ ] `sd-ship lane enqueue --build <id>` for a member that names a design with no failure table exits non-zero and queues nothing. The long form does the same.
- [ ] `cron-jobs.sh run morning-run` with a fake `claude` and `sd` exits 0. Its command line names no push, merge, mail or Slack tool.
- [ ] `bin/sd-docs-lint` passes from the repository root.

## Risks

Each risk names its cost if wrong and the way back.

- **Other interactive surfaces are not checked.** The desktop app, an IDE extension and a cloud session may read another value than `cli`.
  The hook is silent there: the safe side. Cost: no collection in those sessions. Back: read each value once and add it to rule 7.
- **A teammate's stop is not verified.** A teammate reads `cli`, so only rule 4 covers it. If it fires Stop with no `agent_id`, no `agent_transcript_path` and a transcript outside a `subagents` folder, a teammate could be told to collect.
  Cost: its last message to its lead is a collection table, not its report. Back: leave `threads` out of `sd.auto` until one real stop is read.
- **The entrypoint value is the harness's.** A later Claude Code version can rename `cli` or `sdk-cli`.
  A renamed `cli` reads as silent. A `-p` run renamed to `cli` would be told to collect. Cost: one corrupted reply. Back: leave `threads` out of `sd.auto`.
- **Each stop is not a finished task.** The hook can collect in the middle of a conversation. It does so at most once per half hour.
  Cost: one short turn and its tokens. Back: raise the 30 minutes, or turn `threads` off.
- **Bash counts as work.** A session that only ran reading commands is asked to collect. Cost: one turn that files nothing. Accepted.
- **Rule 3 is text.** A session can misjudge "can be undone". The pins hold the sentences, not the judgment.
  Cost: one wrong step, undone by its `Undo:` line. Back: Reverse the ruling; leave `rule` out of `sd.auto`.
- **A reversed step is undone by a later session.** Reverse reopens the question; it runs no undo.
  Cost: the step stands until a session or the next triage carries it out. Accepted.
- **An open question holds every Build in its repository** (`triage.md:8`). A reversed ruling does that until it is answered. Accepted: the operator pressed it.
- **The lead rule is text for the `manual` case.** Code cannot tell an asked enqueue from an unasked one.
  Cost: a branch on origin and an entry stopped at `prepared`. Back: `sd-ship lane cancel`.
- **An open blocker or question is text for a lead's own enqueue.** The long form checks no lead pass and no question.
  Cost: a branch reaches the lane, whose own review still reads it; a merge can close an item with an open question. Back: `sd-ship lane cancel`.
- **A landed push per entry can be many on a busy day.** Cost: noise. Back: leave `push` out; failures still push.
- **The morning run queues builds with no person awake.** Triage already does this when typed, and auto-pickup takes ready items.
  Cost: a build of an item that should have waited. Back: `sd builds cancel`; pause the repository's pickup.
- **The transcript format is the harness's.** `bin/sd-builder-guard:119-136` reads the same shape. A change reads as no work: silent. Accepted.

## Measurement

`typed-prompts-30d`: the count of typed prompts in the five families, by the same method, over the 30 days after the merge.
Baseline: about 1,317 of 5,510. The feature did its job at 660 or fewer, half of the baseline.
The remaining half is the ask-class answers, redirects by number and status asks away from the dashboard.
The operator reads it 30 days after the merge date. A note on pack sd:15857 holds that date and the five family counts.

## Open questions

1. **Does a success push carry the item's title?** A title can hold a personal word, and a push leaves the machine.
   - Ref, state and link only (Recommended): fewer words leave; the link opens the item.
   - Title in the body, as failure pushes do: readable without a tap; more text leaves on every landing.
2. **`WORKFLOW.md:40` forbids "a proposal that the user can veto afterward". Item 3 narrows what needs approval.**
   - Keep the sentence and add the one that names the `sd.auto` class (Recommended): approval stays required for the ask-class.
   - Delete the sentence: shorter, but nothing then says that the ask-class is never a veto-after step.
