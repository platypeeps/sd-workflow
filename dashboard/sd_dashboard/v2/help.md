# Getting started

## Say this to a session

- "what next", "what do you need from me" or "status across all repos": the status in five tables, then the waiting questions one at a time. Reports only; it records your answers.
- "next here": the same, for the repository the session stands in.
- "grill": the weekly grill questions, one at a time, when Today shows a Grill ready row; a weekly scheduled run of sd-next's `references/kiss-audit.md` files them.
- `/sd-next <phrase>` runs any phrase in the table above as the skill, by name.
- `! <cmd>` runs a command yourself, in the session's shell; the session sees its output.

## Pages

- [Today](/today): what is going on, then what needs you. Two or more open pr-attention reports are one closed row there; open it for each pull request. From a terminal on the hub, `sd today snooze <row id> --until 2d` snoozes a row and `--clear` shows it again.
  A `pin|<key>|<file>|<label>` line in `documents.conf` adds a view after Timeline that frames that served `*.app.html`; it loads on its first show, reloads on Read again and names when the file was written.
- [Decide](/decide): the questions and rulings that wait on you, Scoring, and the Ideas and Followups queues.
  On Scoring, Suggest labels asks the `fallback` provider role (`sd providers configure`) to pick an option for each selected row, up to 25 a press; it shows the pick and a reason under the provider's name and never labels: its digit or a click on it labels as before.
- [Briefs](/briefs): the routine briefs, new first; Mark read, or Mark all read; Home and HOA show the same read state. Today lists the new ones of the day in one line; the rail counts the new ones. Read opens a brief on its item page.
- [Messages](/messages): Slack messages the watchers flagged, to read and mark read; the newest Slack digest links at its top.
- [Tasks](/tasks): every item but ideas and your followups, with its notes, status and controls.
  Each item has its own page at `/items/<n>`; an old `/item/<n>` link opens it there.
  Its Details' Apply proposals queues a skill review's proposals as one build; Run registered command runs a `commands.yaml` entry on the item, its output in Activity.
  Add note there writes a comment, action, question, decision or proposal, and Resolve closes one; a note typed in Capture is a comment.
  Move to takes an optional reason, recorded on the move; a Done on a task whose branch has no recorded merge needs one. Priority's "not recorded" clears a priority.
- [GitHub](/github): your pull requests, open and recently merged.
- [Issues](/issues): your GitHub issues and the issue intake.
- Writing, at `/sdw/writing` once the sdw plugin is added: each writing piece and its stage; a gate row's refresh runs research, fact-check or the review. Today shows "Writing: N in review, N ready to publish" while a piece waits on you at Review or Ready.
- [Research](/research): the research repositories and their documents.
- [Contributions](/contributions): your pull requests to repositories you do not manage.
- [Documents](/documents): every document and generated report on disk.
- [Notes](/notes): the last seven days, with merges, items and the daily note.
- Watches, at `/sdw/watches` from the sdw plugin: the company and product watches.
- Studio, at `/sdw/studio` from the sdw plugin: the creative projects and their files.
- Home, at `/home` from the home plugin: the house tiles, the property Map and the Koi pond.
- HOA, at `/hoa` from the hoa plugin: the HOA assets and items, with Overview, Tasks, Briefs, Reports, Alarms, Votes and Phone line.
- [Intake](/intake): the skills the command pack ships (Skills, Sources, Usage) and the repositories watched for ideas (Watched).
- [Metrics](/metrics): four groups under the readings: Spend, Delivery flow, Review quality, and Cost and attention; each shows up to three headline lines, its tables closed under them. Delivery flow's Lane queue plots each merge's lane time over the last 1, 7 or 30 days, for the repositories you check. Review quality adds the share of blocking rounds that repeated an earlier blocker and of pull requests a person merged, and Save snapshot saves those shares as a local file that names no repository. Cost and attention adds a waste line: what the last 30 days spent on cancelled builds and on items cancelled after they were built, with the repeat rounds and the lane retries; a run with no recorded cost reads as unknown. With `dashboard.metrics_bill_split` on (Settings, Dashboard), Spend shows each bill's work, personal and unassigned dollars.
- [Management](/management): the repository table and each repository's settings.
- [Health](/health): the fleet's lamps, by area; Checkouts' Missing checkouts lists a registered repo no host holds, with its `sd db repo remove` line, withheld while an open item names it; Machine holds this Mac's services, Jobs the scheduled jobs with their last 7 days, Run now and Cancel; a routine job's Details show its prompt, its stage, Edit routine and the prompts it replaced; Pause routine and Resume routine move the stage, and a paused routine's runs skip.
- [Activity](/activity): merges, runner work and jobs of the last 24 hours.
- [Reports](/reports): the job reports and alerts.
- [Designs](/designs): the design pages the dashboard serves.
- [Settings](/settings): the `sd.*` keys, each plugin's declared keys under Plugins, the sweeps, and each GitHub owner's policy preset.
- Plugin pages: a plugin whose manifest names `dashboard.pages` adds its pages under `/<prefix>`, listed in the rail's Plugins group and the command palette. Health lists one it skipped, with why. A static `.html` it ships, such as a diagram, opens at `/ui/<prefix>/<name>.html` and runs only the pinned diagram scripts. `sd plugin api /api/<prefix>/...` prints a page's read as JSON on the hub, with no browser.
- [Help](/help): this page.

## Item kinds

- `task`: a scoped piece of work in a repository; a change planned under `docs/work/` names its task in `design.md`. Open now: {count:task}.
- `idea`: an idea with an area (`sd task add --kind idea --area work`), or a writing piece. Today asks up to five a day ("5 to decide today"), linking Decide's Ideas, which shows one at a time: p promotes it to a task, asking its repository and acceptance check, k parks, d declines, s skips to the next; an idea untouched 90 days waits under Stale ideas, where Revive puts it back. News leads, under it, lists the newsroom's inbox leads; its Decline asks for a score and an age and names the leads it moves. Open now: {count:idea}.
- `followup`: something to come back to, filed as its own item. Decide's Followups splits I owe from Others owe me (the realm sweep marks a reply you wait on with `--owed-by others` and its `<realm>-sweep:` ref, whose mail account a Draft nudge saves in; once it reads a reply in that thread it asks you once to close the wait, and closes none itself); one a session's run filed (a ref such as `open-threads:` or `hub:`) stays on Tasks; Done on a repeating one asks first and opens the next occurrence; Today counts the overdue ones you owe. Open now: {count:followup}.
  A step only the operator can do (a login, a password, a TTY) is a followup: no build takes one,
  and the Ready queue leaves it out (`sd task edit N --kind followup`).
- `report`: a run report a scheduled job wrote. Open now: {count:report}.

Work still owed on an item is an `action` note, not an item: `sd task note N TEXT --kind action` adds one,
`sd note resolve NOTE` closes it, and a report's open action holds its Acknowledge until it is resolved.
Resolve the one that holds it on the Reports page; `--resolve-actions` closes every open action. Migration 056 (sd:11276) renamed it from the `followup` note kind.

# Installation

## Machines

- The hub holds the workflow database, the dashboard and every lane outside the work repositories.
- The work satellite runs the work lanes and reaches the database over the wire.
- The third machine is setup only: it runs no lanes and no builders.
- Every satellite follows the hub-pin tag, below under Hub and satellites.

![The machines: the hub with the database, dashboard and lanes; the satellites around it](/ui/help/machines.svg)

## The repositories

- `sd-workflow`: this command pack (`sd`, `sd-ship`, `sd-review`, the dashboard, the skills). `sd db`, `sd status`, `sd note`, `sd rules`, `sd pr-state`, `sd size-report` and `sd skill-adopt` are verbs of `sd`; each old `sd-*` name but `sd-db` still runs its verb. It is cloned under `~/repos/`; the hub runs a pinned checkout that only the lane or a hub refresh moves, and the skills are served from `~/.local/share/sd-ai-command-pack`.
- `system`: machine setup (`machine-setup.sh`), the scheduled jobs (`local-cron-jobs`) and `repo-sync`. It is cloned under `~/repos/`; the lane moves the hub's pinned checkout, and each satellite moves to the hub-pin tag.
- The private config repository at `SYSTEM_TOOLS_CONFIG` (default `~/.config/system`): the values `system` reads and never commits, per machine and shared: each tool's `.env`, the cron jobs, the machine-setup profiles, the repo-sync lists and `agent-prompt/local.md`. Every machine has it cloned at that path; you commit and push a change there yourself, and each machine's nightly machine-setup pulls and applies it, which moves it.
- `sd-plugins`: the plugins. It is cloned under `~/repos/`; `sd plugin add` registers it and `sd plugin update` moves it.
- `sd-writing`: the writing voice profile the agent prompt names. It is cloned under `~/repos/`; repo-sync moves it.
- `ui-design`: the UI foundation every dashboard page and report follows. It is cloned under `~/repos/`; repo-sync moves it.
- A new machine gets them all from machine-setup's repos stage, which clones each repository the repo-sync lists name.
- A recurring job is a `.job` file in `system` plus one line in the machine's profile. `machine-setup.sh status` shows drift.

## Plugins

- `sd plugin add <path>` registers a plugin; `sd plugin list` shows each one's checkout and commit.
- `sd plugin update [<prefix>]` fast-forwards the plugin's checkout to its upstream; `--commit SHA` pins it, detached. Every plugin in that checkout moves with it; a bad manifest puts it back.
- `sd plugin remove <prefix>` drops it and asks before it deletes this machine's settings for it; it keeps the shared database rows, which another machine may read, a key the core reads and a prefix another plugin names.
- A plugin page also declares the commands Activity records for it, its uploads' file types and size limit, and the rows Settings lists for it under Dashboard. With the plugin gone, its rows leave Settings but keep their values.
- The Writing, Watches and Studio pages come from the sdw plugin, under `/sdw`: the core holds no copy, so their rail entries open a page only once `sd plugin add` registered it (sd:11262).
- Restart the dashboard after each: it reads plugins at its start. Health shows the commit each plugin was read at.

# Configuration

## Hub and satellites

- A hub refresh publishes the hub-pin tag. The pin now: {live:hub_pin}.
- The hub and each satellite run repo-sync-follow every 5 minutes and move to the pin.
- machine-setup runs nightly at 03:15 local time. It rewrites the prompt files and the CLAUDE.local.md keys. A refresh request runs it now.
- Jev is opt-in: machine-setup runs `jev off` on a machine whose profile `.optional` does not name `jev`, satellites too. Name it there to keep Jev on.
- `~/.claude/CLAUDE.md` is generated: `agent-prompt.sh` writes `system`'s `prompt/shared.md`, then the config repository's `agent-prompt/local.md` overlay. Edit those, not the generated file.
- Hub failover: `sd config get sd.hub_name` names the machine that holds the hub role; `sd db fence` answers only whether this machine holds it, from its own database. A satellite promoted after a hub failure holds it until `machine-setup.sh promote --undo` hands the role back.
- To check: `agent-prompt.sh status`, and each satellite's last follow run on [Reports](/reports) (a failed follow files a report).

## Load and capacity

- Builder cap (`sd.machine_cap`, `sd.repo_cap`): {live:machine_cap}.
- The cap counts the runs that hold a builder. A run at a lane step (enqueued, checking or cleaning) holds no slot: `sd builds list` shows it as `landing`, not `running` (sd:13980).
- No new builder starts while raw load1 or load5 is above {live:load_cap} (sd:11491). load5 now: {live:load5}.
- Gate slots (`sd gate status`): {live:gate_slots}.
- The usual heavy hitters: gates, builds, and the Docker VM (an end-to-end test database). See [Health](/health).
- Auto-pickup queues ready items as builds on its own. `sd builds pickup on|off --reason TEXT` switches it for every repository; bare `sd builds pickup` shows its state and the paused repositories. A repository pause, under Pauses below, holds one repository and leaves this switch as it is.
- Every auto-pickup or pause write needs `--reason TEXT`: on or off without one is refused. The row stores who wrote it and why, and the Queue banner shows both (sd:12628).
- Auto-pickup turns itself off when the last two of its own build runs, counted since it was turned on, both ended blocked. It notes why on the later one's item; turn it on again on the Queue once you looked at them. A run that reached the lane ends the count; hand-queued builds do not count, nor does a cancelled build or one the claim refused before it started.

## Local models

- A local model is a server on this machine that speaks the OpenAI API. Three work: Ollama, oMLX and llama.cpp. machine-setup installs oMLX and llama.cpp, not Ollama.
- Ollama: `brew install ollama`, then `ollama serve` (port 11434) and `ollama pull <model>`. Its base URL is http://127.0.0.1:11434/v1.
- oMLX, an MLX server for Apple silicon: `omlx serve --model-dir DIR`. Its base URL is http://127.0.0.1:8000/v1. It serves the mlx-community models.
- llama.cpp: `llama-server -m MODEL.gguf --port 8080`. Its base URL is http://127.0.0.1:8080/v1. Name the port: the default differs between builds.
- Downloaded models sit in `~/.cache/huggingface/hub`. On a machine with a bulk storage root, that folder links there.
- To use one, add a `url` entry to the providers section of the installed registry, then its name to the reviewer list, the fallback list (Scoring's Suggest labels), or both. A reader refuses the whole file, not the one entry, so check each rule:
  the entry needs `vendor` (the model's maker, lower case), `bill`, `url` and `model`;
  its `roles` names each list it is on, and a list may hold only entries that declare it;
  its `bill` names a line of the bills section. The `local` bill costs nothing: `local: { cost: local }`. If the file lacks it, add that line to the bills section.
- A loopback example, with a zero price so a bad answer retries once: `local-qwen: { url: "http://127.0.0.1:8080/v1", model: qwen3-coder, vendor: qwen, bill: local, roles: [reviewer, fallback], price: { in: 0, out: 0 }, env: [] }`. `sd providers list` then shows the order in force, or names the line that does not read. Change the order later with `sd providers configure`.
- A loopback entry needs no key. A remote OpenAI-compatible endpoint needs `https` and a key: the entry's `env` names the variable, and the value comes from your environment, filled from your secret store. The registry never holds the key. Give it a bill of its own in the bills section, such as `example: { cost: subscription }`, then: `remote-llm: { url: "https://llm.example.test/v1", model: example-model, vendor: example, bill: example, roles: [reviewer, fallback], price: { in: 0, out: 0 }, env: [EXAMPLE_LLM_KEY] }`.
- What the workflow can use: a local model reviews a branch and suggests labels. What it cannot: author a build. A build's author edits the worktree through a CLI (`start` entry); a `url` entry only answers text.
- Before each review, `sd-review` asks the server for its models. A server that does not answer is unavailable, and a model it does not list is refused by name; neither blocks another ready reviewer.

## Security

One rule covers every secret: it lives in 1Password, a tool reads it from an environment variable, and no value goes on a command line, in a file or in a log. The `system` repository's `local-secrets` holds the tools named here; the config repository holds the names, the account ids and the addresses, so this page names none.

Where a secret lives, and what each place exposes:

- 1Password is the one store. The registry, `secrets/secrets.list` in the config repository, maps each secret's name to its item; it holds names, never a value. `secrets doctor` checks every name, and `secrets get NAME` prints one value, to stdout only.
- A scheduled job has no terminal to unlock 1Password. It reads through a read-only 1Password service account, scoped to the one vault; that account's token is a macOS Keychain item. Any process that runs as you can read that token, and with it every secret in that vault.
- Every shell loads its keys from an encrypted cache, not from 1Password: `secrets cache` writes it, mode 0600, a daily job refills it, and its key is a Keychain item. It keeps plaintext out of files and backups; it hides no key from a process that runs as you.

How a tool reads a secret:

- A tool's `.env` in the config repository holds a reference, `VAR=@secret:NAME`, never the value. `st_secret`, the one reader, resolves it; an exported value wins.
- A script reads the environment variable first. Without it, a script on a terminal asks with a hidden prompt; one with no terminal stops, and names the variable and the item. It never falls back to a stand-in value or a stronger key.
- A key the cache lacks stays unset: never empty, never a placeholder.

Names:

- An item is `<system>-<target>-<purpose>[-<access>]`, such as `example-alpha-dev-service-key-ro`. `secrets import` gives each plaintext secret it finds that name, and `secrets doctor` marks an older name `LEGACY`.
- A variable's name is generic, such as `EXAMPLE_SERVICE_KEY_RO`: it says the purpose, and the target selector decides whose key it holds. The shell's `env.sh` exports the names a shared repository reads, so that repository needs only the variable or the hidden prompt, and no 1Password.

Targets:

- Each system has one selector: `MEZMO_TARGET` for the product's environments, `AWS_PROFILE` for AWS, `CLOUDSDK_ACTIVE_CONFIG_NAME` for gcloud, and the account's address for Google Workspace. Set each on its own: no command sets them all.
- The order is the `--target` flag, then the variable, then a safe default. Production is never a default, and a write to production needs the flag.
- Changing `MEZMO_TARGET` swaps every key and URL of that system. The shell sets each key from the cache for the target in force, so a shell that switches target keeps no other target's key, even one its caller exported.
- An agent uses an `agent-<name>` AWS profile, a scoped IAM user. Its access key is a 1Password item the AWS CLI reads through `credential_process`, so `~/.aws/credentials` holds no agent key. `aws-setup.sh keys` and `aws-setup.sh rotate` run from a terminal only.
- The Google sign-in of workspace-mcp lasts 7 days while its OAuth app is in Testing: sign in again each week.

Standing dev accounts:

- `test-dev` is the standing test target: read-only, read-write and ingestion keys, one pipeline and a default agent policy, stored as `<system>-test-dev-<purpose>[-<access>]`. A test run mints its own keys on top, and its teardown leaves the standing objects.
- The demo target, named in the config repository, has the same setup and is frozen: a script writes to it only when its name is spelled out on the command line. To share it, invite each person as a member with their own login, one at a time, and remove a member the same way; never hand out a shared password or key.

A worked example, a user made for one purpose: the `test-dev` owner signs in to the dev web app in headless Chromium, through Playwright, so a recorder or a test needs no person at the keyboard.

- Why its own user: a personal sign-in, often single sign-on with a second factor, reaches everything you can, and no script can answer it. The purpose user has a password login, owns one dev account, and can be reset or deleted alone.
- Where the password lives: the 1Password item `<system>-test-dev-password`; the shell cache exports it as an environment variable.
- How the browser gets it: the script reads the variable and types it into the sign-in form. It is never an argument, so no process list shows it, and the script never prints it.
- The mailed 6-digit code: the command `MEZMO_PROVISION_CODE_CMD` names reads it from the mailbox. It takes only mail newer than the sign-in, so it never returns an earlier code.
- The session: the script saves the signed-in browser state to a file of mode 0600, outside every repository, and reuses it while the app accepts it. Delete the file when the purpose ends: it is a login.
- To add another such user: create it in the target account with its own address and a password login; from a terminal, store the password as `<system>-<target>-password`; list it in the registry; then run `secrets cache`.

Rotation, leaks and scans:

- Each registry line carries a rotate-by date, and `secrets doctor` reports one that is `OVERDUE`. An agent's AWS key has 90 days: `aws-setup.sh rotate ACCOUNT`, then `aws-setup.sh revoke-old ACCOUNT` once every machine reads the new key. After any rotation, `secrets cache` refills the shell's cache.
- A key that leaked where others can read it, such as a public repository or a shared drive: revoke it at its issuer, store the new one under the same name, run `secrets cache`, then `scan-for-secrets mask --apply` to mask the old value in local logs. A key exposed only in local files is not rotated.
- `scan-for-secrets scan` reads the current folder: run it before you commit, publish or hand the folder over. `critical` reads your dotfiles, `~/bin`, `~/repos`, the tool config folders and the AI session stores; a weekly job runs it, and its findings show on [Reports](/reports). `mask` lists where your own key values sit in transcripts and logs.
- The pre-push leak guard refuses a commit that names a private host, address, path or account id, and a review blocks on a leaked secret.

What an agent can still read:

- Every key the shell cache loads: an agent's shell is your shell.
- The dev provision password. A command reads the mailed code, so an agent can start an owner session in a dev account: there the code is no second factor.
- The admin AWS login stays its own profile; the agent runtime's deny rules, not the store, keep an agent off it.

# Architecture

## How work flows

- An item starts in planning. Triage makes it ready. A builder takes it in progress. The lane merges it, and it is done.
- An item that waits on another is blocked. Parked is a status of its own: Park keeps the status it left, and Unpark brings that back. A parked item waits until Unpark, or until Retry when a build parked it; a recurring one waits until its opening day; no build takes either. A due date is a deadline: it holds no build.
- An item with a question still waiting on you builds nothing fresh: the Build, auto-pickup and the claim skip it before any worktree. Answer or resolve the question, then Build it (sd:13626).
- A Build queues one build per item, and the claim bundles a repository's queued items. `sd builds build A B C --closed` names a closed bundle: one build takes exactly those items, each built fresh, and no other queued item joins it. It waits its turn like any bundle, and the Queue marks its rows `closed bundle`. The press refuses, writing nothing, when one bundle would not take them all or another open bundle holds one (sd:14119). It builds whole or not at all: when a member cannot build at the claim (a question or a dependency since the press, a cancelled build, a moved item), every build of the press ends blocked and its items are parked until you Build them again. While the lane holds one member, the whole bundle waits and the repository's other queued items still build.
- An item closed without a build is done, with the reason in a note.

![An item's life: planning, ready, in progress, the lane, done; blocked and parked wait](/ui/help/work-lifecycle.svg)

## The lane and gates

- A builder works in its own worktree and reports its commits.
- An item marked `risk=mechanism` adds a new mechanism: it builds alone, and its build reaches no review until it carries a failure table.
- The lead reviews the branch with `sd-review`. The builder fixes each blocker, test first.
- A research repository whose review declaration names a lens has the lane review a branch of markdown prose through that lens. The lead names it by hand, `sd-review --scope branch --lens research-brief`: a plain lead pass of such a branch does not stand for the lane's. No branch there is skipped as docs-only: a branch with code, an agent-steering file (one under an `agents` folder too), a skill, design or spec file, a `never_skip` path or any file that is not markdown gets the plain review. While the review declaration does not read, or git cannot list the branch, the review kind is unknown: prepare refuses, names the fault and spends no pass, and no recorded pass clears the merge.
  To set it, print the current declaration with `sd db repo declare PATH review`, add `"lens": "research-brief"` to that object, and declare the whole object back: the command replaces the declaration, so a key you leave out, such as `never_skip`, is dropped.
- The lead's next `sd-review` checks only the fix when the fix changes only the files the blockers name, or tests. Any other change, a merge of main, or a lane review since gets the full review again.
- A reviewer whose last 3 answers were unusable sits out for an hour: `sd-review` reads it last while another is ready, then tries it again. Health's Service status shows each reviewer's failure rate over 14 days.
- Gate and review slots share one lock pool per machine. Each slot taken or given back copies its holders to Health's Service status, one row per host: a hint, since the local lock decides.
- A reviewer can be a model server on this machine: see Local models, under Configuration.
- On a clean pass the lead enqueues the item. The lane merges main, runs the local gate (`sd/local-gate`), then pushes and merges.
- The lane lands one item at a time per repository. Watch it on [Today](/today) and [Activity](/activity).
- While an entry waits, up to two deep, the lane gates its predicted landing and then reviews it. The Queue row shows that verdict as `review`. A passing one stands at the entry's turn when the catch-up holds the same trees; a wrong prediction gets the full review.
- Up to six queued items of one repository land as one train: one gate at its tip, one pull request (`sd.lane_train`). A red tip is split in halves until the first failing item is found; the items before it land, and it is gated alone on its own turn.
- A fix to the lane itself can jump the queue. Set Hotfix to Hot on the item's Details, or on its bundle's row in the Queue, or run `sd task edit N --hotfix hot`. The mark is for pack and system items only. Its entry then goes first, behind earlier hot entries. A retry that only merges main again keeps the review that passed, and the gate still runs. Super also pins the hub to the fix before it merges: in the item's worktree, run `sd-ship hotfix pin --item N`. It needs a passing `sd-review --scope branch` at the head and a passing gate there, refuses a change to `lib/sd_db`, and marks the item Super once the hub moved. The hub goes back to main when the entry merges or is cancelled, or after 24 h.
- A gate that failed only in tests is remembered for 6 h. When the next head changes only `test_*.py` files under `tests/` or `dashboard/tests/`, its gate runs the precheck, then `make test` on the failed and touched test files and the tests that import them, as a scoped lane gate selects them, and reuses the shards that passed. It needs a passing nightly full run, and an installer test always takes the full gate. Its receipt names what ran and what it reused. Any other change runs the full gate (sd:14153).
- A builder runs the repository's `make precheck` at its final head, where the Makefile has one, before its report (sd:13824).
- At the builder's report the run checks what enqueue would refuse: line lengths, the title, the leak guard, the failure table and the body lint. A refusal goes back to the builder before any review (sd:13230).
- A lead that runs a builder itself opens a teammate run: `sd builds beat --start ITEM --worktree PATH --branch NAME --budget MINUTES`. While it is open, `lane enqueue` refuses that item (`teammate_held`); `sd builds beat ITEM --end` closes it once the builder reported.
- After a merge, `sd builds prune`, run in the merged repository's checkout, removes its merged worktrees, as Health's Remove merged does, and names each one it keeps and why.

![The lane: builder, lead review, enqueue, gate, merge](/ui/help/lane-gates.svg)

## Where artifacts live

- Item state, notes, rulings and reports: the workflow database. Read them with `sd task show N` or on [Tasks](/tasks).
- A work item's design: `docs/work/<item>/design.md` in its repository.
- Generated HTML reports: `docs/dashboard/` in each repository, ignored by git. [Documents](/documents) lists them.
- Large run output and logs: the bulk storage root, one folder per repository.

# Tips and tricks

## Queue states

- The Queue on [Today](/today) shows each item once, in the box of its current state: a build, lane entry or PR wait before parked, suggested and advisory. A lane entry stopped prepared, waiting on a person's review, counts in review.
- The boxes, and the tally above them, follow the flow, left to right; the tally is the sum of the lit boxes over the repos listed, and an off filter's count is what its press would list; hover a label for its line:
  - `mrg` Merging: the lane runner claimed it and is merging it into main.
  - `rev` Review: the lane's merge review and gate run on the pull request.
  - `nxt` Next: built and lead-reviewed, queued in the lane, waiting its turn.
  - `bld` Building: a builder is writing the code now.
  - `wrk` Working: a build queued for a builder slot, a live session or a lane gate.
  - `blk` Blocked: a failed build or review, or a wait on another item.
  - `adv` Advisory: a review advisory filed for a later fix.
  - `sug` Suggested: ready, due or planned, with no build yet.
  - `prk` Parked: set aside by hand or by the nightly prune.
- An item blocked with the reason `rides draft #N (sd:M)` rides M's pull request: it folds under M's row, which counts its riders and opens to list them. M's pull request is its PR wait's, else its build run's or lane entry's. A rider an old lane entry of its own still holds rides too. A rider keeps its own row while its lead has none, or only an open, suggested, parked or advisory row, or is on another pull request than #N; a rider's link opens the rider. Only a rider's open or suggested row folds: one with a build, lane entry, pull request, parked or advisory row of its own keeps it, with its controls.

![The Queue's states: suggested, working, building, next and merging in the flow; blocked and review wait; parked and advisory are set aside; a merged item leaves](/ui/help/queue-states.svg)

- Each state, in the order an item passes them:
  - Suggested: the item is ready, due or planned, and no build holds it. It waits for a Build.
  - Working: its build is queued and waits for a builder slot. A live session on the item shows here too, as does a builder's gate in the lane.
  - Building: a builder holds a slot and writes the code in its own worktree.
  - Next: the branch is built and reviewed. Its lane entry waits its turn, and the row shows its position.
  - Merging: the lane runner holds the entry. It merges main, runs the gate and the review, then pushes and merges.
  - Review: the pull request waits on a person: on you (changes asked for, a failing check, a comment to answer) or on reviewers.
  - Blocked: a build, a review or a lane entry failed, or the build waits on another item. The row says why and who acts.
  - Advisory: a review filed the item for a later fix. Show advisories lists these rows.
  - Parked: the item is set aside, by hand or by the nightly prune. The Parked filter lists these rows.
- Each move:
  - Suggested to Working: Build on the row, `sd builds build N`, or auto-pickup queues its build.
  - Working to Building: the dispatcher claims the build once a builder slot is free and the load is under the limit.
  - Building to Next: the builder reports, the review passes, and the item is enqueued in the lane.
  - Next to Merging: the lane runner claims the first entry. The arrows and Top change the order; Hold skips an entry until Release.
  - Merging to merged: the gate and the review pass, and the lane merges. The item is done and leaves the boxes; Ended builds lists its entry as landed.
  - Merging to Review: where merges are by hand (`runner_merge` is `manual`), the lane stops after its gate and review, and the entry waits prepared. A build in a repository with no lane waits in Review too, until you mark its draft pull request ready.
  - Review to merged: Approve queues the entry again with the merge granted, and the lane merges it at its turn.
  - Building or Merging to Blocked: the build fails, a review ends past the round cap, or the gate fails.
  - Blocked to Working: Retry queues the build or the entry again; Fix sends the lane's finding to its builder. Cancel ends it instead.
  - Advisory to Working: Build, as on a suggested row.
  - Parked to Suggested: Unpark brings back the status the item left, so a ready one is suggested again. Park sets an item aside; a parked item's blocked build or lane entry folds into its Parked row, which keeps the reason and the Retry.

## Status of the fixes

- A session reports each item by its state. See it yourself on [Today](/today) (the Queue's lane rows and builds), [Activity](/activity) and [Decide](/decide).
- The states, in order: queued, building, reviewing, fixing round N, blocked (round cap: the lead rules each blocker), lane pending, running, then merged or failed.
- A lane item takes about 25 to 35 minutes. It takes longer while the load is above the limit below.
- No new build starts for a repository while its lane holds more than 6 pending entries; an urgent item still starts. The item's note says so.

## Pauses and exemptions

- Pause one repository's builds with Pause builds on its Queue row, or `sd builds pickup off --belongs-to PATH --reason TEXT` (sd:11820). Its queued builds wait unclaimed and auto-pickup skips its ready items; Resume builds, or `sd builds pickup on --belongs-to PATH --reason TEXT`, claims them. Resume builds says on hover who paused the repository, since when and why.
- `sd builds pickup off --reason TEXT`, the global switch under Load and capacity, stops auto-pickup queuing ready items in every repository; builds already queued still start. To hold those too, pause each repository. `sd builds pickup on --reason TEXT` turns auto-pickup back on.
- Say "queue after the batch" to make an item wait on the open batch (blocked-by).

# Troubleshooting

## Why an item went back

- The lane's catch-up merge of main voids a ruling made on the old head: the lead rules again.
- A merged change to the review tool, or a change to CLAUDE.local.md, voids a review: the item is reviewed again.
- A semantic conflict with main returns the item to its builder.

## What blocks a review, what is advisory

- This repository's threat model, read now from CLAUDE.local.md: {live:threat_model}
- Data loss or a leaked secret always blocks.
- A fix covers the blocker reported, not its whole class. A build counts an item's blocking rounds over all its runs and lane passes. Round 3 is the ruling round: the builder fixes a data-loss, secret-leak or normal-path blocker once and files the rest. Past round 3 the build ships: a blocker whose review trigger names no data-loss, secret-leak or trust-boundary path is filed as a follow-up item; any other, or one with no trigger, runs no fix round, asks the lead to rule it FIX, REJECT or FILE, and Retry waits for the answer. Decisions takes the answer in its box, one line per blocker (`1: fix - <reason>`); the next run's builder must copy it exactly. A fresh Build of the item, not its Retry, gives its builder an answer no run carried out yet as standing rulings.
- From an item's 6th lane entry, the lane's circuit breaker adds each new entry held, with a note on the item, and `lane watch` and `sd builds watch` end on it. Run `sd-ship lane release N` to run that one entry, or split the item; a release puts the build run back on the entry, so its merge gets the auto-pickup health check; a split that reuses its branch cancels it first (`sd-ship lane cancel N`). Queue shows such an entry as tripped, counted with the blocked ones; Today's Needs you lists it with Release, and Metrics counts its hold apart from lane wait.
- `sd-ship` runs at most 8 automatic review passes on a branch; the next needs `--additional-review-for`. A branch whose review began before the cap of 8 keeps the cap of 15 it began under, so its 16th pass needs the request. `--restart-review REASON` starts the review again when a reviewed head is no ancestor of the branch, as after an amend; the passes it sets aside still count toward the cap.
- The answer is one line per blocker, `N: fix|file|reject - reason`, and nothing else. Any other form or a partial answer is refused, with an example, and the question stays open. An answer saved in another form before this rule rules nothing: the next Retry blocks before it builds, and the question is open here again and says why.
- An advisory gets a one-line note, a filed item (`--ref advisory:<date>:<slug>`), or the Sunday advisory sweep. The Queue on [Today](/today) has a Show advisories toggle.
- The Queue's External filter, off by default, shows the items whose ref names a Jira or GitHub issue (`jira:KEY-N`, `github:owner/repo#N`). Each such row, and its Details, says who filed the issue and who owns it, `unknown` when the last sync did not say.

# References

## Where answers live

- `sd task show N`: every note on an item, its rulings and questions too. On the dashboard: [Tasks](/tasks).
- [Decide](/decide): the questions that wait on you.
- Watched repositories: a weekly run of `sd skill intake --review-watched` files one question per changed repository on its watch item, adopt, watch or untrack; its pin moves after the question. The run exits non-zero, and names the repository and why, when a step fails, a watch is lost (its pin left the branch) or a pin write is refused.
- Skill study: a run of `sd skill intake --study` reads one watched repository in depth, never-studied first, then the one studied longest ago that changed, and files one question of adoption ideas on its watch item, starting `Studied at`; it moves no pin.
- [Reports](/reports): the job reports and alerts.
