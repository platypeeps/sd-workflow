# Getting started

## Say this to a session

- "what next", "what do you need from me" or "status across all repos": the status in five tables, then the waiting questions one at a time. Reports only; it records your answers.
- "next here": the same, for the repository the session stands in.
- "grill": the weekly grill questions, one at a time, when Today shows a Grill ready row; a weekly scheduled run of sd-next's `references/kiss-audit.md` files them.
- `/sd-next <phrase>` runs any phrase in the table above as the skill, by name.
- `! <cmd>` runs a command yourself, in the session's shell; the session sees its output.

## Pages

- [Today](/today): what is going on, then what needs you. Two or more open pr-attention reports are one closed row there; open it for each pull request. From a terminal on the hub, `sd today snooze <row id> --until 2d` snoozes a row and `--clear` shows it again.
  Running now, above Needs you, draws each open builder run and each lane entry at its stage (Build, Review, Gate, Merge), with the count landed today. A ring holds the share of a run's time left to its due time; past it the ring is dashed with a triangle. The table under the track lists the same rows by due time.
  The Timeline view opens with the day dial: a 24-hour ring, midnight at the top, with bands for meetings (when the Calendar plugin is installed), job slots and builder runs. The hand is the time of the read. The rows beside it hold the same facts and are the links; a hatched band was not read, and the key says why.
  A `pin|<key>|<file>|<label>` line in `documents.conf` adds a view after Timeline that frames that served `*.app.html`; it loads on its first show, reloads on Read again and names when the file was written.
- [Decide](/decide): the questions and rulings that wait on you, Scoring, and the Ideas and Followups queues.
  On Scoring, Suggest labels asks the `fallback` provider role (`sd providers configure`) to pick an option for each selected row, up to 25 a press; it shows the pick and a reason under the provider's name and never labels: its digit or a click on it labels as before.
- [Briefs](/briefs): the routine briefs, new first; Mark read, or Mark all read; Home and HOA show the same read state. Today lists the new ones of the day in one line; the rail counts the new ones. Read opens a brief on its item page.
- [Messages](/messages): the messages the watchers flagged, one group per watcher, to read and mark read; the newest Slack digest links at its top. The Area pick shows one area's watchers: a plugin lists its own in its `watchers` key (`sd config set <prefix>.watchers a, b`), and the core list's are Personal.
- [Tasks](/tasks): every item but ideas and your followups, with its notes, status and controls.
  Each item has its own page at `/items/<n>`; an old `/item/<n>` link opens it there.
  Its Details' Apply proposals queues a skill review's proposals as one build; Run registered command runs a `commands.yaml` entry on the item, its output in Activity.
  Add note there writes a comment, action, question, decision or proposal, and Resolve closes one; a note typed in Capture is a comment.
  Move to takes an optional reason, recorded on the move; a Done on a task whose branch has no recorded merge needs one. Priority's "not recorded" clears a priority.
- GitHub, at `/github` from the GitHub plugin: your pull requests, open and recently merged, with Contributions, Dependabot, Tracked and Protection as its other views. Its merged and closed rows are counted on Reports, under GitHub Settled.
- [Tickets](/issues): Your tickets, the GitHub issues and Jira rows assigned to you, filed by you or watched, and Ticket Intake, the issues to file as items.
- Writing, at `/sdw/writing` once the sdw plugin is added: each writing piece and its stage; a gate row's refresh runs research, fact-check or the review. Today shows "Writing: N in review, N ready to publish" while a piece waits on you at Review or Ready.
- Research, at `/research` from the research plugin: the research repositories and their documents.
  Without the plugin, Publish to and Publish now refuse, an adversarial review of a source is refused, Render is off, and no brief, piece or document is queued for Notion or Drive; each says so.
- [Learning](/learning): the vault's books, articles, courses and videos in one list; Kind picks one of them.
- [Documents](/documents): every document and generated report on disk.
- [Notes](/notes): the last seven days, with merges, items and the daily note.
- Watches, at `/sdw/watches` from the sdw plugin: the company and product watches.
- Studio, at `/songs/studio` from the Studio plugin: the creative projects and their files.
- Calendar, at `/calendar` from the Calendar plugin: the next seven days of your Google calendars.
- Gen-AI lab, at `/lab` from its plugin: the trace projects of the local Phoenix.
- Home, at `/home` from the home plugin: the house tiles, the property Map and the Koi pond.
- Mail has no page of its own: the mail plugin (`sd plugin add <its folder>`) serves Draft email and Run sweep on Tasks, Draft nudge on Decide, and the mail threads on Today. Without it those controls say the plugin is not registered, and Today shows a mail row only when a repository names a mail alias.
- HOA, at `/hoa` from the hoa plugin: the HOA assets and items, with Overview, Tasks, Briefs, Reports, Alarms, Votes and Phone line.
- [Skills](/skills): the skills the command pack ships (Catalog, Sources, Usage) and the repositories watched for ideas (Watched).
- [Metrics](/metrics): four groups under the readings: Spend, Delivery flow, Review quality, and Cost and attention; each shows up to three headline lines, its tables closed under them. Delivery flow's Lane queue plots each merge's lane time over the last 1, 7 or 30 days, for the repositories you check. Review quality adds the share of blocking rounds that repeated an earlier blocker and of pull requests a person merged, and Save snapshot saves those shares as a local file that names no repository. Cost and attention adds a waste line: what the last 30 days spent on cancelled builds and on items cancelled after they were built, with the repeat rounds and the lane retries; a run with no recorded cost reads as unknown. With `dashboard.metrics_bill_split` on (Settings, Dashboard), Spend shows each bill's work, personal and unassigned dollars.
- [Management](/management): Machines, the hub over its satellites with each one's state and its last refresh; and the sessions. The repository table and each repository's settings are the GitHub plugin's Repos page, at `/github/repos`.
- [Health](/health): the fleet's lamps, by area; Machine holds this Mac's services, Jobs the scheduled jobs with their last 7 days, Run now and Cancel; a routine job's Details show its prompt, its stage, Edit routine and the prompts it replaced; Pause routine and Resume routine move the stage, and a paused routine's runs skip. Checkouts is the GitHub plugin's page, at `/github/checkouts`: its Missing checkouts lists a registered repo no host holds, with its `sd db repo remove` line, withheld while an open item names it, and a checkout a host's last reading cannot confirm.
- [Activity](/activity): merges, runner work and jobs of the last 24 hours. Its Landed wall draws what landed on each day of the last 53 weeks, a square a day: press a day or step with the two arrow buttons, then Show its items; the Area pick narrows it, and the days fold out as a table. Its Day view draws one day's runs on a time axis, a lane per repository and a bar per build from its start to its end: a bar opens its item, a line marks a run's due time with hatching past it, and the arrow buttons step back up to six days; the runs fold out as a table.
- [Reports](/reports): the job reports and alerts.
- [Designs](/designs): the design pages the dashboard serves.
- [Settings](/settings): the `sd.*` keys; under Sidebar the order of each sidebar group's dashboards, with Up and Down; under Plugins each plugin with its description, Update and Remove, its declared keys, and the plugins you can install; the sweeps; and each GitHub owner's policy preset.
- Plugin pages: a plugin whose manifest names `dashboard.pages` adds its pages under `/<prefix>`, listed in the rail where each page's `Area` says (the Areas group, another group, or under an entry), else in the Plugins group, and in the command palette. Health lists one it skipped, with why. A static `.html` it ships, such as a diagram, opens at `/ui/<prefix>/<name>.html` and runs only the pinned diagram scripts. `sd plugin api /api/<prefix>/...` prints a page's read as JSON on the hub, with no browser.
- [Help](/help): this page.
- Feedback, at the foot of the sidebar on every page, files what you type as a private task in the repository of that page's code.
  It adds a snapshot unless you clear the box: what you could see on the page at the press, and nothing hidden, no closed dialog and no password. An upload link, a sign-in address or code and a command that holds a token show as "[credential, not copied]"; one inside a note or a log you had on screen is copied as you saw it. The task's Details show it at the window's size, scaled to fit, on the machine that filed it. Nothing deletes a snapshot.
  Open a public issue instead opens the repository's new-issue page; it carries no snapshot.

## Item kinds

- `task`: a scoped piece of work in a repository; a change planned under `docs/work/` names its task in `design.md`. Open now: {count:task}.
- `idea`: an idea with an area (`sd task add --kind idea --area work`), or a writing piece. Today asks up to five a day ("5 to decide today"), linking Decide's Ideas, which shows one at a time: p promotes it to a task, asking its repository and acceptance check, k parks, d declines, s skips to the next; a blog idea's a (Accept → piece) makes it a Writing piece at Accepted, asking an optional slug, as `sd writing promote` does; a writing piece is decided, so Tasks lists it, not Ideas; an idea untouched 90 days waits under Stale ideas, where Revive puts it back. News leads, under it, lists the newsroom's inbox leads; its Decline asks for a score and an age and names the leads it moves. Open now: {count:idea}.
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
- The documentation site, built from this pack's `docs/` folder: [quickstart, a dashboard tour, plugins and machines](https://platypeeps.github.io/sd-workflow/).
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
- The hub does that update by itself: every 5 minutes, its `repo-sync-follow` job runs it for each registered plugin checkout that is behind its upstream, so a merged change needs no hand step. It leaves alone the `system` and pack checkouts, which the hub pin moves, and one that is dirty, on another branch, detached or locked, which the job's log names. A failure raises a report once per upstream commit.
- `sd plugin remove <prefix>` drops it and asks before it deletes this machine's settings for it; it keeps the shared database rows, which another machine may read, a key the core reads and a prefix another plugin names.
- A plugin page also declares the commands Activity records for it, its uploads' file types and size limit, and the rows Settings lists for it under Dashboard. It can also add its own Run actions, and links under `/<prefix>/` that open or download something, such as Home's link to Home Assistant. With the plugin gone, its rows leave Settings but keep their values.
- The Writing and Watches pages come from the sdw plugin, under `/sdw`, and Studio from the Studio plugin, under `/songs`: the core holds no copy, so their rail entries open a page only once `sd plugin add` registered it (sd:11262).
- Restart the dashboard after an add, a remove or an update that changed a manifest or Python, the hub's own updates included, whose log line then says `restart pending`: it reads plugins at its start. Text a page reads on each request, such as a list of sources, needs no restart. Health shows the commit each plugin was read at.
- Settings, under Plugins, does the same from the page: Install lists each `sd-plugin.json` in a repository checkout, or one folder below it, that is not registered yet, and takes any other folder by its path; each plugin row has Update and Remove, which act on that row's folder, so two plugins that share a prefix stay apart. A change shows Restart pending and a Restart dashboard control, which asks first, runs the start check a changed build runs, and reloads the page once the new dashboard answers; when that check fails, the dashboard keeps serving and Restart says why. Save an edited list first: Restart refuses while one is unsaved, as the reload would drop it. A plugin or checkout on a volume that does not answer, such as an ejected disk, is one row that says so; the others and Restart still work.
- A manifest's `description` says in one line what the plugin adds and for whom; Settings and `sd plugin list` show it, or No description.

## Pack design

The pack renders its surfaces from `skills/` at install time. The previous version of
this pack copied roughly 56,000 lines of payload into every consuming
repository, kept those copies in sync through a release train, and needed a
plugin marketplace, a fleet registry, and a receipt protocol to do it. All of
that existed to solve a problem the pack had created for itself. The
replacement renders from `skills/` at install time, so there are no copies to
keep in sync, no versions to roll out, and nothing tracked in a repository that
the framework owns.

## Skill paths and intake

The split is not a ranking. A path says which skills are steps in one
sequence somebody actually runs, and that is what these three say.
`sd skill list` prints the date of each skill's last use, and `--usage`
adds its recorded uses; the weekly KISS audit lists the unused ones. A
skill in `contrib/` is one command away, and use is what moves it.

`sd skill review <name> --eval FILE` asks whether a skill's text beats the
bare model. FILE names a model and at least five distinct prompts, each with
patterns the answer must hold and must not. A script checks both answers; a tie
counts against the skill, and five prompts pass only when the skill wins all
five. It scores the answers recorded beside FILE and runs no model, unless
`--max-runs N` allows N paid runs for the missing ones.

`sd skill intake <GitHub URL>` judges an outside skill against the installed
set: its risk, its overlap with installed skills and its value, then a verdict
of install, fold or decline. It installs nothing until `--approve` names the
revision the report printed; the skill then lands in `contrib/` and records its
source URL and commit. `sd skill intake <name>` fetches that source again,
shows the diff and updates only on the same kind of approval.
`sd skill intake --track <repo URL>` adds a source repository to the tracked
list, one workflow database setting row (`skills.intake_repos`). Until that
row is first written, the list is read from the installed skills' Provenance,
the `skills` CLI's `~/.agents/.skill-lock.json`, and the GitHub origin of any
git checkout a user skill links into. `--refresh <repo URL>` judges each skill
there and lists the new and changed ones, each with its approval line; it
installs nothing. With `--apply` it also installs the new revision of each
installed skill whose verdict is install, and prints each one's rollback. `--untrack` stops tracking, and installed skills stay.
`--track <repo URL> --kind watch` watches a repository instead: it installs
nothing and gets one item to hold its notes. Its `--refresh` digests the
commits, tags and changed docs on the default branch since its pin; the
first refresh sets the pin. `--tracked` lists watch entries apart, as
`watched` in its JSON: `repos` holds skill sources only. Any `--track` writes a list still read from the
seed, so refresh records stick.
An install keeps the copy it replaced. `sd skill intake <name> --rollback`
shows the swap back to that copy, and `--approve` makes it; a second
rollback undoes the first. It refuses a locally edited copy, and a pack
skill git already holds: revert that commit through the lane. The intake
report and the rollback report list the pack skills whose Lineage or
Provenance names the same repository, with the commits that added it.

## What it writes on a machine

- `~/.claude/skills/sd-*/SKILL.md`
- `~/.codex/skills/sd-*/SKILL.md`
- `~/.claude/agents/sd-*.md` — `sd-slice-builder`'s
  frontmatter runs the `sd-builder-guard` hook by name, before Bash and at
  Stop, through the link below.
- `~/.local/bin/sd` and `~/.local/bin/sd-*` — one symlink per executable in
  `bin/` but the internal hooks below, which settings.json runs by their
  checkout path, so the commands resolve from any directory; `--bin-dir DIR`
  puts them elsewhere. `sd note`, `sd rules`, `sd size-report`,
  `sd pr-state`, `sd skill-adopt` and `sd status` are `sd` verbs; their old
  `sd-*` names are shims that run them. The installer never edits `PATH`:
  `--user` warns when the link
  directory is not on it, and `--status` says how many commands resolve.
- eight hook entries in `~/.claude/settings.json` — `SessionStart` for
  `sd-handoff-restore` (`startup`, `clear`) and `sd-session-trail`
  (`compact`, which prints the items, decisions and questions the session
  wrote, read back by its `CLAUDE_CODE_SESSION_ID`), `PreToolUse` and
  `UserPromptSubmit` for `sd-skill-use`, and `PreToolUse` on `Bash` and `mcp__github__issue_write`
  for `sd-issue-guard`, which decides by the target an `issue_write` call names: it
  denies an issue in a managed repository and points to `sd task add`, and
  asks the operator about an issue anywhere else; with `policy.issues`
  ask, it asks about an update of a managed repository's own issue too;
  `PreToolUse` on `Bash`, `Edit`, `Write`, `NotebookEdit`, `Read`,
  `Grep` and `Glob`, and
  `SessionEnd`, for `sd-session-beat`, which keeps the session's heartbeat
  row and the worktrees it holds (`sd builds dispatch --sessions`), and puts a
  teammate's `agent_id` in front of each of its Bash calls that runs `sd`,
  so its notes leave its lead's trail;
  `Stop`, for `sd-session-threads`: while `sd.auto` names `threads`, it tells a
  session that called a writing tool to file its open threads before it stops,
  at most once in 30 minutes. It is silent for a subagent, a teammate, a builder,
  a scheduled run and a `claude -p` run, and with the key unset it reads the
  config file and exits.
  `bin/sd_install.py`'s `HOOK_SPECS` is the one list; this
  line describes it and does not govern it.
- one line — `CLAUDE.local.md` — in the global git excludes

## What it writes in a repository

What it writes in a repository: nothing at machine-scope install. Everything
below is written by something you invoke against that repository, and nothing
else is. Its executables write these paths, and no others:

- `CLAUDE.local.md` — per-repo configuration, from `python3 bin/sd_install.py --repo`.
  The same command writes the database row and the privacy patterns, outside the repository; see Installer modes.
  Untracked by way of that one excludes line, and that command refuses outright
  if `CLAUDE.local.md` turns out to be tracked, rather than edit a file under
  version control.
- `.github/workflows/sd-review-route.yml` — the routing lane, from `sd-review
  setup-github`. **Tracked.** A `repo.ci = local` repository gets none; see
  WORKFLOW.md § No-CI mode. `--remove` deletes the workflow and its Dependabot guard.
- The fleet stamp, from `sd fleet stamp`: workflows, a `.gitignore` line,
  `AGENTS.md` with a one-line `CLAUDE.md` and a Claude Code settings
  baseline for many repositories at once. Tracked.
  See Advanced: many repositories.
- `build/` — HTML from the research plugin's `sd-research-kit render`, into the research repository you
  are standing in. Gitignored.
- `CLAUDE.md` — the research-repo standard in short form, from `sd-research-kit
  init-claude-md`, into a research repository that has none. Tracked. Written
  once: the verb refuses if a copy is already there, and there is no re-sync
  verb, because a repo may state parts of the template differently on purpose.
  From then on `sd-research-kit review` reports where the copy and
  the plugin's template disagree, and the repo's own
  `## Local overrides of the shared template` section records the disagreements
  that are deliberate. The same verb lays the per-path sections as scoped
  rules in that research repository's own `.claude/rules/`.

Every other skill either edits documents that are already yours or reads only.

Everything else the pack writes lands outside the repository entirely.

## Platforms it does not render to

Agents render to Claude only. Codex agent TOML translation remains outside this installer's scope.
The Codex skill metadata adapter does not change that boundary.
The limit is a test, not
a note: `tests/test_sd_agents.py` asserts nothing lands in `~/.codex/agents`.
The pack neither renders there nor removes what it finds there; what the test
guarantees is that the installer writes nothing, not that the directory is
absent. The skills that name an agent make the delegation optional,
so a Codex session runs those passes inline rather than losing them.

Antigravity is deliberately not rendered. Its skill format is byte-identical
to Claude's, but which of three candidate roots `agy` actually loads is
unresolved, and rendering into the wrong one would produce surfaces that appear
installed and never load — worse than absent, because nothing would report them
missing. Zero or all, never partial, is the rule; what the test asserts today
is the zero half of it — no `sd-*` under any of the three candidate roots —
because P1 has not passed and there is no all half to check yet.

## Installer modes

- `python3 bin/sd_install.py --user`: Render skills and link commands into `~/.local/bin`; use `--bin-dir DIR` for another directory
- `python3 bin/sd_install.py --status`: Report installed source and drift without failing on drift
- `python3 bin/sd_install.py --verify --json`: Read-only: fail on receipt, source, rendered-file, command-resolution, or bounded help-probe errors
- `python3 bin/sd_install.py --pull`: Fast-forward the clean serving checkout on `main`, then render
- `python3 bin/sd_install.py --serve`: In the serving tree, render it; elsewhere, clone the tree if it is missing, detach it at this checkout's `HEAD` and run its `make setup`; `make setup` runs this
- `python3 bin/sd_install.py --uninstall`: Remove receipt-owned renders, hooks, and command links; preserve modified files and retargeted links
- `python3 bin/sd_install.py --solo [PATH]`: One machine, one command: `--user`, the workflow database (and `--repo` for PATH), and the dashboard's local config. It refuses on a satellite and adds no scheduled job.
- `python3 bin/sd_install.py --jobs on|off`: Remove, or on macOS load, two launchd jobs: `sd builds dispatch` every 2 minutes and `sd-ship lane run` every 5.
  They need no other repository, and log to `~/.local/state/sd/jobs/`. They hold no token: sign in with `gh auth login` and in the builder's CLI first. `on` refuses, naming the job, while another launchd job runs either command; `--uninstall` turns them off first.
- `python3 bin/sd_install.py --repo [PATH]`: Set one repository up, in order; a second run changes nothing:
  - Write the marked block into `CLAUDE.local.md` of the checkout `PATH` is in, and ask which reviewers may see the code.
  - Create the workflow database if there is none, and register the checkout or refresh its row's remote. It never migrates an existing database.
    An origin that now names another repository leaves the row as it is, and the run names the command that re-registers it.
  - Start the privacy-pattern file with your home directory, if it is absent or holds no pattern.
  - Offer to protect the branch pull requests target, `policy.base` or else GitHub's default, if nothing protects it. A yes sets the row's `ci` to local, creates the rule and marks the row managed.
    No terminal or any other answer changes nothing, and a rule that exists is never rewritten.
    It makes no offer where `sd-ship merge` would refuse the repository, and a rule GitHub refuses puts the row's `ci` back.
  - On macOS, offer the sandbox for unattended builders while `sd.builder_sandbox` is unset; see Builder sandbox. No terminal leaves it unset, which is off.
  - List all that review and ship still lack, each with its fix. It exits 1 only when a step failed.

`--verify` runs no provider, meter, database migration, or installation operation.
It resolves every executable through the current `PATH` and rejects commands from another checkout.
Relative or empty `PATH` entries fail verification before help probes run.
It runs only `sd --help`, `sd-review --help`, and `sd-ship --help`, with five-second limits.
Other commands receive interpreter and resolution checks, but remain explicitly unsmoked.
Verification requires the receipt's clean source commit; staged source changes are not an installed verification pass.

`--dry-run` prints what any of them would do and writes nothing. `--home DIR`
installs into a scratch directory instead of `$HOME`, which is how the tests
drive it. `--bin-dir DIR` links the commands somewhere other than
`~/.local/bin`, and the receipt remembers the directory, so a later `--user`
or `--pull` without the flag links there again; a link already pointing into
this checkout is kept as it is, and anything else at a link's path makes
`--user` refuse by name and write nothing.

If you commit to this checkout, `make hooks` arms the pre-commit tier: it
links `.git/hooks/pre-commit` to the tracked `hooks/pre-commit`, which runs
Ruff over the staged Python and the two whole-tree test passes
(`tests.test_code_health`, `tests.test_doc_citations`) in about five seconds
and prints its own wall time against the budget its header states.
`SD_SKIP_HOOKS=1 git commit` skips it with a notice. The target also links
`.git/hooks/commit-msg` to `hooks/commit-msg`, which refuses a `Delivers:`,
`Closes:`, `Item:` or `Needed-by:` line that git will not read as a trailer;
`SD_SKIP_HOOKS` does not skip it. The hook is one per
clone: the link sits in the clone's common `.git/hooks`, its target is the
relative `../../hooks/pre-commit`, so it reads the main checkout's tracked
file and every linked worktree shares it, whichever worktree ran `make
hooks`; the target replaces a dangling link and refuses anything else already at that path; it never
sets `core.hooksPath` and refuses to run while one is set, since git would
then place the link under that directory, and the directory is not
`.githooks/`, because those two are the retired gate stack's signatures.
This is
a setting of the clone, not a render, so `--user` does not make it and
`--uninstall` does not remove it; `bin/sd_install.py` is unchanged, and folding
the hook into `--user` is the owner's call.

## Codex invocation metadata

Use `$sd-review`, `$sd-ship`, or another installed skill name in Codex.
Codex CLI also provides `/skills`; installed skills are not individual `/sd-*` commands.
Restart Codex if updated skills do not appear.
See OpenAI skill documentation.
The current architecture states how the installer
translates invocation metadata for Codex.

## What it owns, and what it will not touch

The receipt at `~/.local/state/sd-ai-command-pack/installed.json` records every
path the installer owns: written by it, or an existing link to this checkout it
adopted. A render row carries the digest of what it wrote, and a link row the
target the link points at. That single fact is what makes the
rest safe:

- A surface you rename or retire in `skills/` — or move to `contrib/` —
  disappears from every platform on the next `--user`, because the receipt
  knows the old path was ours.
- A rendered file you have since edited by hand is kept and reported, never
  silently deleted.
- A stale path it could not remove stays in the receipt, so the next `--user`
  tries again.
- `--uninstall` removes those paths and nothing else. A recorded link that no
  longer points into this checkout is left and reported, a link the receipt
  never named is never touched, and the link directory stays. The global
  excludes line and any `CLAUDE.local.md` blocks are left alone; they are yours.
- If the receipt will not parse, it grants no delete authority at all — the
  installer converges forward and removes nothing it cannot account for.

## Commands in detail

There are five named surfaces, all commands.
All platforms preserve Markdown bodies.
Codex invocation metadata uses the adapter.
Each surface has one `SKILL.md` file under `skills/` or `contrib/`.
That file is both the installed artifact and its documentation.

`skills/` and `contrib/` also hold the skills these commands draw on —
knowledge and procedure with no standing side-effect authority, loaded when
relevant rather than invoked. They are not listed here: `sd skill list`
reads both roots, which are the only two inventories that cannot go stale.

`sd-handoff` is the named surface in `contrib/`.
The default installer skips it until `sd skill promote` puts it on a path.
It remains a command because it authorizes side effects.
Each of the five commands sets `disable-model-invocation`.
Every other surface omits that marker.

Runs as identifies the execution form.
`bin/` means the pack ships an executable entry point.
`tests/test_skill_frontmatter.py` checks each claim against the filesystem.

## Maintaining in detail

This repository has `repo.ci = local`: it carries no GitHub Actions workflow.
`sd-ship merge` runs `sd-check` (here `make precheck`, then `make check`) in a fresh worktree and
posts the result as the `sd/local-gate` status on the head commit. The gate
reads `sd_db` from the worktree's own `lib/`.
`sd-ship prepare` checks the public pull request body against the privacy patterns with `sd-docs-lint --body-only`.
WORKFLOW.md "No-CI mode" describes the gate.

`main` is protected by a repository ruleset named `main`, which targets the default
branch and has no bypass actors. Its rules block deletion and non-fast-forward
pushes, require a pull request with no required approvals, and require the strict
`sd/local-gate` status check.
The pack's `status` declaration accepts one gap, `reviews`: the approval count is 0
because the sole maintainer cannot approve their own pull request. `sd-ship merge`
reads the protection object before it reads the pull request's checks and
refuses a missing or weaker one (`lib/sd_pack/sd_ship_remote.py`, `gate()`). The
object is the classic one or, when classic answers 404, the branch's active
rulesets reduced to the same shape (`lib/sd_pack/sd_protection.py`); this repository
answers with the ruleset. An `unprotected`
entry in that file is the documented way to accept a branch without
protection; `WORKFLOW.md` describes how the merge gate honours it.

Installer coverage is gated at 100% line and branch. The gate enumerates its
subject from git rather than matching a glob, and declares a statement floor, so
neither adding an unmeasured module nor gutting the measured one can report
green. See `.github/scripts/check-installer-coverage.py`, whose docstring explains
why the floor counts statements and not files.

- `.venv/bin/python .github/scripts/check-installer-coverage.py`

`make test` runs the suite through `.github/scripts/run-tests.py`, one shard per
module. Its log ends with the ten slowest shards and the ten slowest tests.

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
- Every auto-pickup or pause write needs `--reason TEXT`: on or off without one is refused. The row stores who wrote it and why, and the title of the Queue's Auto-pickup button shows both (sd:12628).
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
- The dashboard reads each reference once at its start, bounded, so a stalled read cannot hold it up. One that misses stays unset while the dashboard reads it again a few times in the background, with backoff; it is set once it resolves, with no restart. A `keychain:` reference needs no `op` call, which can hang under launchd. Health names each one still unset beside the dashboard's own row.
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

## Builder sandbox

An unattended builder is an AI agent that writes code while you are away. `sd.builder_sandbox` puts its shell commands in Claude Code's sandbox. It is off by default. `sd_install.py --repo` offers it once on macOS; change it later with `sd config set sd.builder_sandbox on|off`. It needs Claude Code 2.1.341 or later, the first version that hides the keys below. Your own sessions, the supervisor, its gate and the lane never run in it.

- A command can write in the project, its shared `.git` folder and the temporary folders. It can also write sd's own records: the workflow database, the gate slots and the `sd.tmp_disk` RAM disk.
- Blocked: every other write, your SSH and AWS keys, and `gh`, whose sign-in file it cannot read. A bare `mktemp` on macOS fails too; one that uses `$TMPDIR` works. A network host is blocked until the builder names it for a command and the permission check allows it.
- Your other files stay readable. Name the shell file that exports your keys, such as `sd config set sd.secrets_file ~/.config/example/keys.sh`, and its commands cannot read that one either.
- The builder lists what was blocked in its report, a note on the item. Look for `Operation not permitted`, or `deny network-outbound` and a host.
- To allow one more path, add it to `sandbox.filesystem.allowWrite` in `~/.claude/settings.json`; Claude Code joins that list with the builder's. A host goes in `sandbox.network.allowedDomains`. Neither turns the sandbox on for your own sessions.
- A sandbox that cannot start stops the build: the item is blocked, and the reason says `sandbox required but unavailable`. A setting that does not read stops it too.
- The limit: only shell commands run in it. Claude's Read, Edit and Write tools, hooks and MCP servers run outside it and follow the permission rules. Anthropic says the sandbox is not a security boundary: it catches mistakes and does not stop a determined attacker.

## Available controls

`sd task` and the dashboard create and update ordinary tasks directly in the
database, without a Git checkout, PRD or GitHub issue. `sd today` and `sd store
items` use the same queries as Today and Tasks. Completion of an ordinary
task is independent of code delivery. `sd task status ID done --delivered-by`
verifies delivery evidence; `sd task cancel --reason` records a cancellation
of a task or followup without waiting for another merge, and
`sd work cancel --reason` does the same for a writing piece.

Writing uses shared stage and review-evidence checks through `sd writing` and
the Writing page. After the verified one-time cutover, stages, parking and
publication metadata belong to the database; drafts and research stay in Git.
The supported operational controls inspect existing launchd jobs and database
builds. Running an arbitrary agent command or terminating an unowned
process is not a dashboard action.

The automation policies below describe the intended development loop. They do
not mean an autonomous queue runner, send box, one-click revert, or repository
settings editor is installed. Consult the current command help and dashboard
controls for executable operations.

## Defaults

These run without being asked.

- A checkout whose `repo.managed` is no gets no pack gate, receipt or lane.
  `sd-ship`, `sd-check --record-receipt` and `sd-ship lane enqueue` refuse there.
  A plain `sd-check` runs there: a local run, with no receipt and no `sd/local-gate` status.
  `sd-status` reads there too: it writes nothing.
  `sd-ship prepare` and `merge` run there too: they read readiness from GitHub alone.
  Merge needs the policy's `merge_method`, an open approved PR at `--expected-head`, checks SUCCESS and CLEAN.
  `sd-review` runs there, review only: it reads a diff, and its gate check does not run.
  The refusal names the remedy: `sd fleet standard` in that checkout, which sets managed last.
  The Build and auto-pickup still take a task there, with a GitHub remote.
  Its run reviews, runs the repository's own checks, pushes the branch and opens a draft pull request.
  No lane, merge or pack file reaches the repository; the owners merge, and the merge closes the task.
  A checkout with no row proceeds; only a row marked unmanaged refuses.
- `sd-status` reports. It never writes.
- An item reference a person reads names its repository: `widget sd:5103`, or `fleet sd:5103` for an item in none.
  A table with a Repo column may keep its ID cell bare; trailers, `--ref` keys, `--json` and refusals keep the bare `sd:<n>`.
- `sd-review --scope branch --challenge` runs on the machine before a push.
  Blocking findings are fixed or recorded before the branch leaves.
  Under `repo.ci = local`, see Gate first, then review the same head under Parallel work.
- The required check runs on the exact head: `sd/local-gate` under `repo.ci = local`, CI otherwise.
  A row that declares its ci `github` (`sd db repo ci PATH github`) or `jenkins` skips the local gate at `sd-ship prepare` and `sd-ship review`, `--no-item` too, and says so; `sd-review --challenge` alone still runs it.
  The skip is an opt-in: a row with no ci reads `github` in `sd db repo list` and still runs the gate.
  It records the check as `skipped`, never `pass`, and counts only while the row still declares that ci.
  Preserve review, ownership, protection, and authorization gates.
- `sd-ship` commits enumerated paths, pushes, opens the pull request, waits
  for CI once in the background, merges with an explicit title and body
  whose trailer names the item, and runs `git fetch -p`. The repository
  setting `delete_branch_on_merge` removes
  the remote branch.
  After each confirmed in-scope merge, follow `skills/sd-ship/references/post-merge-closeout.md`.
- Expected branch protection requires pull requests, current CI, and up-to-date branches, with no required approvals.
  Configure it deliberately in GitHub; installation does not grant a protection exception.
  `sd-status` reports gaps; executable merge stops when required protection is absent.
  Protection is read from both of GitHub's mechanisms: the classic object first, and when that is absent, the branch's active rulesets.
  A ruleset with a `pull_request` or `required_status_checks` rule is the protection, held to the same guards; one that only forbids deletion or force-push is not.
  One accepted gap changes that gate: an `unprotected` entry in the repo row's `status` declaration, read at merge time.
  Under it, `sd-ship merge` requires every check run, every status, and a `pull_request` run of every workflow at the head to pass.
  The receipt records `declared_gap: unprotected`. Any other gap, and a `.github/sd-status.json` file, do not change the gate.
- `make check` runs `sd-docs-lint` against the checkout's own `docs/work/`, `docs/spec/` and `docs/decisions/`.
  `sd-ship` runs it again at delivery time. A consumer that wants the gate
  checks the pack out in its own workflow and runs `<pack>/bin/sd-docs-lint`
  from there; the machine-scope installer puts no `bin/` in a consumer,
  and nothing runs the lint there otherwise. A runner has no database, so
  rule 2 reads statuses from git there, with full history, and checks
  fewer items than the machine with the rows; each run prints which source
  it read. `make check` passes `--no-history`: rule 2 then fetches nothing
  and reads no `git log`, and an item only git could answer reads `unknown`.
  The delivery question stays with the lint `sd-ship` runs.
- A commit to the pack, the system repository or the writing repository names
  what needed it: `Needed-by: <item id>` or `Needed-by: cost | efficiency |
  visibility`. `sd-ship` warns when the trailer is missing and ships anyway.

## Opt-in

These run only when asked by name.

- A work item is a row: `sd task add`. Its status, notes and progress live on the row.
  Write `docs/work/<date>-<slug>/design.md` only for a change that moves state in steps.
  The design names its row with `item: sd:<n>`; there is no `prd.md` or `implement.md` to write.
  An older item keeps its `prd.md`; an active one carries no `status:` line,
  and `sd-docs-lint` fails one that does. Every checkout reads status from the
  item's row. A checkout or CI runner with no database asks git whether the
  item is delivered, by the merge trailers, and nothing else.
  `ready_to_send` marks a finished artifact waiting on you.
- Update `docs/spec/` on the same branch when a change alters behaviour it documents.
- A review pass beyond the table below. Ask for it by name; the item records
  that you did.
- `sd-handoff`. Write a packet when you stop mid-task. Followups, decisions and
  open questions are already on the item; the packet carries only what is not.

## No-CI mode

A repository whose `repo.ci` row says `local` runs no GitHub Actions.
`github` is the default. Every reader treats a missing column, row or library as `github`.

`sd fleet standard`, run from a checkout, brings that repository to the whole managed standard.
That covers the sd db row, GitHub merge and protection settings, Actions as `sd ci local` sets them, and the untracked fleet files.
It previews an unmanaged row too, and sets `managed` and `runner_merge` last, after every other step held.
It writes no ruleset, never turns Dependabot alerts on (off is a kept choice), and changes no GitHub setting outside `sd.fleet_owners`.
A checkout that tracks a `Jenkinsfile`, or a policy that declares jenkins checks, keeps its `ci`.
There it requires no `sd/local-gate`, leaves the workflows on, and stamps for the `ci` the row keeps: no merge posts that status.
It writes no check: with `ci` local, `sd-ship prepare` refuses, before any review, a repository where `sd-check` finds nothing to run.
Commit a Makefile with a `check` target first.
Its dry run also names the reviewers that would read the repository's diff and what allows them, as `sd-review --explain` answers.

Switch a repository with `sd ci local`, run from its checkout.
It is a dry run; `--apply` makes the changes, and a second run finds none.
It refuses a repository the sd database does not mark managed (`repo.managed = no`).
It needs `admin` on the repository and makes three changes, each only where it does not hold yet:

- It sets `repo.ci` to `local`, as `bin/sd db repo ci <path> local` does.
- It makes `sd/local-gate` the one required status check, `strict` on, in whichever mechanism the default branch uses.
  Classic protection has its required checks replaced.
  A repository ruleset keeps every other rule; only its status-check rule changes, or is added.
  The dropped contexts are named: their workflows no longer run, and a required context that never reports blocks every merge.
  A branch protected classically with no required checks refuses; add the check in the branch settings.
  A required check it cannot rewrite stops the run before any write: an organization ruleset's, or another protected branch's.
- A private repository has Actions disabled outright.
  A public one keeps Actions on for its dynamic workflows (CodeQL, Dependabot, Copilot).
  Each workflow its files declare is disabled.

After the switch:

- `sd-ship merge` checks the reviewed head out into a clean, detached `git worktree`.
  It runs `sd-check` there, not in your checkout, and removes the worktree after.
- The child drops `PYTHONPATH`, `PYTHONHOME`, `VIRTUAL_ENV`, `CONDA_PREFIX` and `PATH` entries inside your checkout.
  It also drops any `PATH` entry whose parent holds `pyvenv.cfg`: a virtualenv's `bin`, wherever it lives.
- A Rust repository (any tracked `Cargo.toml`) builds into a warm folder the gate owns, not the worktree's `target/`.
  Each repository keeps one per gate slot, at least two, under `${XDG_CACHE_HOME:-~/.cache}/sd/gate/`, one gate at a time in each; `CARGO_TARGET_DIR` names it.
  A warm run gets `CARGO_INCREMENTAL=0`. When every one is held, the run builds cold in its worktree.
  Your own `CARGO_TARGET_DIR` never reaches the check.
  `SD_GATE_CARGO_TARGETS` sets the count, `0` switches the cache off, and `SD_GATE_CACHE_DIR` moves it.
  Cargo prunes nothing there, so the gate bounds the cache at `sd.gate_cache_gb`.
  Past it, the gate removes the least recently used free folders, its own last, and names each on stderr.
- This is a self-hosted runner, not a hermetic build.
  The gate guarantees a clean tree at the exact head, a scrubbed Python environment and no virtualenv on `PATH`.
  The rest of `PATH` and the system tools are this machine's image.
  The repository's own `check` entrypoint owns a hermetic environment if it needs one.
- It posts the result to that exact commit as the `sd/local-gate` status, `success` or `failure`.
  It refuses to post for any commit other than the one the worktree held.
- The description carries `inputs <digest>` as provenance: the head, the copied `CLAUDE.local.md` and the pack's `bin/` files.
  A repository whose `gate_reuse` declaration adds `"pack": "sd-check"` declares that its check runs no other pack command.
  Its inputs then hash only what `sd-check` and the gate's `sd_gate_run` import, so a pack landing elsewhere voids no receipt.
- Every merge attempt posts a fresh status. `sd-ship prepare` runs this same gate, through `sd-review --gate-check`.
  Prepare's pass leaves a receipt; the merge gate at the same head and binding, within 30 minutes, reads it instead of running `sd-check` again.
  The status then says `(reused)`. The merge gate never writes a receipt.
  Prepare reads one too: a pass that `sd gate check` or an earlier prepare left at the same head and binding.
  A repository whose row carries a `gate_reuse` declaration keys receipts by tree and merge base instead of head, for 6 hours.
  The merge base binds by its tree, not its commit.
  The pack's own declaration adds `"tool": "tree"`: its gate runs the gated tree's own `bin/sd-check` and binds that tree, not the checkout's `bin/`.
  A pack landing between a builder's gate and the lane's prepare then keeps the pack item's receipt.
  The field counts only when the running pack belongs to the gated repository; any other repository's gate keeps the checkout binding.
  A pass whose binding moved during the run leaves no receipt, and the result's `receipt_skipped` names what moved.
  Inputs outside the repository are not bound; `lib/sd_pack/sd_gate_receipts.py` names the binding and this trust boundary.
- Given the base branch, the gate passes `sd-check --base`: a repository's declared docs-only scope applies.
- `sd-ship merge --watch` starts no remote watch: no remote check is coming, and the gate runs to completion in the merge.
- The merge then requires that status as `success` at the head, posted by the authenticated account.
  Missing, failed, pending, naming another commit, or from another account: each refuses.
- Under a declared gap, the status replaces the `pull_request` workflow runs `every_check` asks for.
  Under protection, the status is required beside the protection's own contexts.
- Protection for such a repository should require `sd/local-gate`; `sd ci local` sets that.
  A merge path of the repository's own (a Dependabot merge, a script that merges) gets no status from `sd-ship merge`.
  Have it run `sd gate post --head SHA` first, or its required check never reports.
  `--slot-timeout SECONDS` bounds its wait for a gate slot (whole seconds, 1 to 14400): past it the verb exits 75, as `sd gate run --max-wait` does, and posts no status.
  A precheck runs before the wait, so it may have run and passed by then; no other check ran.
  A slot once held is never taken back, so a running check ends on its own; with no flag the wait ends after 14400 seconds and the gate posts `failure`.
  After a switch, grep the repository for such automation, such as a script that polls check runs.
  `sd-status` reports it as the one produced context, so a required workflow context shows as not produced.
- Under a declared gap, a head that already carries a failed check run still refuses: a workflow that ran before the switch, or a billing-blocked one.
  GitHub reports the pull request `unstable`, not `clean`, and `every_check` requires every check run to pass.
  Under protection, `unstable` merges: only the required checks and the local gate are read.
  Push a fresh commit to the branch; an empty one will do. Nothing runs on it but the local gate.
- `sd fleet stamp` and `sd-review setup-github` lay no workflow and say why.
  Absence is not drift: `setup-github --check` prints `absent` and exits 0.
  A tracked route workflow never runs; `--check` names it `REMOVE`, and the stamp names it too.
  Remove it with `sd-review setup-github --remove`, which also lifts its Dependabot guard; `--dry-run` previews.
- Routing needs no workflow. `sd-ship prepare` routes in its local review pass and records the plan in the receipt.
  The route workflow only printed that plan to a job summary; nothing reads it.

## Modes

`CLAUDE.local.md` carries one `mode:` line per repository. The installer writes
the block; the file is untracked by construction.

- `full`: planning artifacts go to `docs/work/` in the repository; everything above ships; merge only with `runner_merge: auto` on the row.
- `minimal`: planning artifacts go nowhere, by convention only; nothing enforces it; the small-change path only ships.
- `guest`: planning artifacts go nowhere in the repository; both checks below refuse them; the small-change path ships, to pull-request-ready; no posts, no labels.

`minimal` holds no work items by agreement, not by a check.
`sd-docs-lint` skips its `docs/work` rules there: a local folder and the pages that name it are not linted.
`sd_lib.guest_artifact_refusal` and `sd-ship`'s push check refuse
`docs/work/`, `docs/spec/` and `docs/decisions/` in `guest` only, so a
`minimal` repository can commit and push them unrefused. `sd-ship` also adds
the `Work: sd:<id>` line in `minimal`, as it does in `full`. Only `guest`
refuses the review routing lane (R10-D5): `minimal` is written by hand and
never detected, so it names the operator's own quiet repository, and may
install the lane.

Access decides where artifacts go, whichever namespace holds the
repository. Without a `mode:` line, the pack asks three questions of the
remote: can you administer it, is it not a fork, can anyone else push. Admin,
not a fork, nobody else: `full`, in your namespace or an organisation's.
Anything else, including no answer: `guest`. A root with no remote, or
no git at all, is `full`; there is no one to expose anything to. The
no-git case is decided on its own rather than falling into whichever
exception branch the remote lookup raises. The questions are asked
again before every artifact write and every push, and a `no` makes the
run `guest` whatever the line says: a `mode: full` you wrote is a ceiling,
never a floor: detection lowers it and never raises it, so a repository
that gains a collaborator stops
receiving your planning artifacts before the next push, not after the
next merge. The push check reads what the push adds over `origin/<base>`
and refuses a guest push that carries planning paths, to an upstream or to
your own fork alike; no fork integration branch exists. A lowered run leaves a note on the
item saying which answer lowered it, once per item and remote however many
runs it takes, and `sd-status` names the planning artifacts the shared tree
was already carrying, which are yours to move. Mode never decides merging.
`runner_merge: auto` is a per-repository policy you set once with
`bin/sd db repo runner-merge <path> auto`, off by default, and nothing derives it.
Every merge asks the same three questions again, one function for both gates.
Two of the three answers are final: a repository you do not administer, and a
fork, are refusals no setting reaches, and so is a question the remote could
not answer at all. The third -- "nobody else may push" -- is the one the row
speaks for, because co-ownership is exactly what you decided about when you
set the row. `auto` answers it and a merge proceeds; `manual`, no row, or a
database that cannot be read suspends it with the reason shown. A merge the
row let through says so on its receipt, naming the repository, the setting and
who else may push, so an ownership merge and a row-authorized one are not one
sentence.

## Providers

The provider registry maps roles to providers.
It is `~/.local/share/sd/providers.yaml`; with none there, `sd-review` and `sd_install.py --repo` read the `providers.yaml` the pack ships, and one that does not read is refused.
Reusable skill procedures name roles; operator policy owns preferred entries.

Deep changes ask two local reviews, run at once; cheap and standard changes ask one: a second reader pays off only on the riskiest tier.
The readers are the first eligible entries on the reviewer order: with the shipped order, codex, then agy.
Depth is best effort: the findings are unioned, and the review passes when every reader that answered passes.
A reader that fails gives its slot to the next entry; the receipt keeps the registry order.
With one ready reader, or one left after a runtime failure, that reader is the review.
Claude's reader also gets the ranked addition: trace callers and config readers, rank by production impact.
Skip requires none; planning, lensed and challenged reviews ask at least one reader at any tier.
A head whose only new commits merge main into branch files asks one reader, the two primaries in turn.
Tier selection still follows repository policy; the tier never adds a third reader.
Complete local review before any Copilot request; Standing authorization holds the policy.
A completed Copilot review must cover the merge head, or an ancestor whose diff to it touches only skippable `docs/` paths.

- `bills:`
- `  anthropic: { cost: subscription }`
- `  openai:    { cost: subscription }`
- `  local:     { cost: local, cap_usd_month: 50 }`
- `providers:`
- `  claude:  { start: "claude -p",  vendor: anthropic, bill: anthropic, roles: [author, reviewer], reader: claude-json }`
- `  codex:   { start: "codex exec", vendor: openai,    bill: openai,    roles: [author, reviewer], reader: codex-json }`
- `  exo:     { url: "http://127.0.0.1:52415/v1", model: example-model, vendor: example, bill: local,`
- `             roles: [reviewer, fallback], max_tokens: 65536, price: { in: 0, out: 0 } }`
- `roles:`
- `  author:   [claude, codex]`
- `  reviewer: [codex, claude]`
- `  fallback: [exo]`

A capped bill takes `url` entries only, because the library makes those
calls and can refuse one before it is sent; a `start` entry on a capped
bill is refused when the file is read.

Each entry also carries `env`, the list of variables the entry's process
receives beside `PATH`, `HOME`, `LANG`, `TERM` and `TMPDIR`, `env:
[OPENAI_API_KEY]` for `codex`; left out of the example above for width. A
session inherits the variables its own entry names and no other entry's.
That is inheritance, not isolation: the session runs as you, in your
`HOME`, and can read the file the keys live in.

Model pins, meters, token ceilings, reasoning controls and `response_format`: docs/providers.md.
Change a pin by editing the registry file, never by a page.
A `url` answer that fails the findings schema retries once on the same entry only when its `price` is zero in and out;
a priced entry falls through to the next reviewer.

Adding a provider is an entry; adding money is a bill. Both role lines are
read in order. `author` is picked when a build starts and never switched
mid-item. `reviewer` is the first entry that is enabled, is on no bill at its
cap this month, and answers its preflight (the cap check is below).
The registry refuses a file whose first `author` and first `reviewer`
are the same entry; no check reads which vendor authored a change. A rate limit,
a missing binary, a failed run or a timeout falls through to the next, and the
run says which one reviewed and why the earlier ones did not. With none left,
the review refuses by name rather than reading its own work.
Only entries on the reviewer order participate in automatic fallback.
Enabled reviewer-capable entries outside that order require an explicit `--provider` selection.
With a database, the order in force is its rows: `sd providers configure` sets it, `sd providers list` shows it, and `sd-review --explain` names it on its `order from` line; the file's `roles:` lists only seed those rows. The shipped seed contains Codex, then agy, then Claude, and an empty `fallback`; other providers remain explicit-only until an order names them.
Existing provider files and database orders remain unchanged until the operator migrates them.
A third list, `fallback`, is the order Scoring's Suggest labels asks: the first enabled entry, the next when a
call fails. It may be empty, a file may leave it out, and no check pairs it with `author`; `sd providers configure` sets it.
The chain continues until the required count completes or eligible entries run out; the
required readers run at once, and a failed one's slot takes the next entry. A completed
review with findings counts; it does not trigger a replacement. Consent, author
exclusions and spending limits apply to every fallback, and earlier findings remain.
`vendor` is the
maker of the model, not the tool; `bill` is whose money. A bill with
`cap_usd_month` is held per call, and a `url` entry on a capped bill is
held to it before its request is sent. Every `url` call `sd-review` makes
goes through the library's `sd_db.calls.call` (`source:bin/sd-review::charged_call`):
the call's bound, the prompt's estimated tokens at `price.in` plus
`max_tokens` at `price.out`, is reserved against the bill's month; the
request is claimed, sent once, and the row is settled at the usage the
answer carries or bound at the reservation when it cannot be costed. A
bound that would pass the cap is refused by the ledger and the fallthrough
passes the entry over. Before the chain is built, `review` sweeps
reservations whose process is gone and asks the ledger which capped bills
are at their cap this month (`source:bin/sd-review::capped_bills`); those
reach `reviewer_chain` and `pick` in `lib/sd_pack/sd_registry.py` as bill name to
the month's total, so the fallthrough skips every entry on such a bill and
`--provider` refuses one by name, saying what the month spent or holds.
Once the registry read succeeds, a fault at the ledger -- no library to
reach with no state file beside the registry, a library older than
`sd_db.calls`, or a reservation the database will not take -- refuses an
entry on a capped bill naming the fault and dispatches an entry on an
uncapped bill as before: unknown is not uncapped. A state file that exists
but cannot be read, or exists while the library cannot be imported, is
refused at registry read (`source:lib/sd_pack/sd_registry.py::read_runtime`), and
nothing is dispatched. A `url` entry on a capped bill without a usable
`price.in`, `price.out` and `max_tokens` is refused at registry read, on
the file and on the merged rows, since a cap the ledger cannot reserve
against is not a cap. Entries with `url` share one OpenAI-compatible client
and one reader. This file is identity and seed; enabled, order and caps
are rows the dashboard edits, and the library merges file and rows on
every read.

`sd-review --provider <name>` picks one entry for one run. The dashboard's
item page offers the same list, with vendor, cost and reason beside each
name. Copilot and Greptile are not entries: they post on the pull request, and
this lane never posts.

This file is the only list of provider identities. `sd-review` reads it through the
library. The repo row's review declaration carries repository policy, paths and severity;
it names no provider chain. Effective authorization restricts the registry's
reviewer chain before vendor, transport, availability and spending gates run.

## Standing authorization

Core settings use `sd config get|set|unset|list` and the existing atomic machine configuration writer.
The file is `~/.config/sd-ai-command-pack/config.json`, honoring `XDG_CONFIG_HOME`.
These keys serve every machine and live in the workflow database as `setting` rows: `sd.fleet_owners`, `sd.copilot_review`, `sd.review_tool_changes`, `sd.hub_name`, `sd.status_companions`, `sd.ticket_guard` and the `sd.notion_*` publish ids.
Every plugin key (`acme.*`, for a plugin with the prefix `acme`) is a `setting` row too.
`sd config set` and `unset` write the row; with a database the row alone answers, the file's line for that key is not read, and `get` names it on stderr.
A machine with no database and no `hub.json` keeps them in the file. A database that cannot be read is an error, never the file's value.
`sd config list sd --json` gives each key's `source`: `database`, `file` or `default`.
Merge permission is one setting, `repo.runner_merge`: a column on the repository row in the workflow database, not an `sd` key.
Set it with `bin/sd db repo runner-merge <path> auto|manual`; `bin/sd db repo list` shows it as each row's last field.
`auto` lets the runner and the assistant merge active, in-scope work without asking, only through `sd-ship prepare` then `sd-ship merge`.
No value permits a merge that skips the review lane, such as a raw `gh pr merge` or a web squash; a refusal from `sd-ship` is a stop.
`manual`, no row, or an unreadable database means ask the operator first. An explicit instruction to wait wins.
`sd.assistant_merge` is retired: `repo.runner_merge` is the assistant's setting too.

The reserved `sd` namespace declares these settings:

- `sd.external_reviews`: `configured` permits private code and scoped review context to eligible configured providers.
  It includes future registry entries; registry configuration chooses capability, while this explicit operator grant authorizes transmission.
  `deny` vetoes all local allowances. Absence supplies no standing grant.
- `sd.review_tool_changes`: `keep`, the default, keeps a review and its rebuttals across a change to the
  review tools alone; a policy change still re-reviews. `strict`, or a value that does not read,
  voids rebuttals on a tool change and re-reviews, unless the review replay finds the reviewers
  would be asked the same. Settings → Fleet sets it.
- `sd.copilot_review`: when `sd-ship` requests a Copilot review by itself. `deep` requests one on deep-tier changes only,
  `always` on every reviewing tier, `never` on none. Absence reads `deep`, so a repository with no
  review declaration gets Copilot on deep changes and on nothing else.
  A review declaration that names `copilot_review.automatic_deep` overrides `deep` and `always`; one that does not inherits.
  `never` wins over the declaration.
  `sd-review` reports the effective policy, its source and the repository's say under `remote_reviews.copilot`.
  `sd-ship` resolves the decision again at dispatch, from the setting as it stands then and the tiers the
  retained passes recorded, so a setting changed after the review takes effect without another review.
  `sd-ship prepare --copilot-review request|skip` overrides both for one prepare.
- `sd.gate_slots`: how many gates (`sd-check` runs, `sd gate run`, the pack's `make test`) may run at once on
  this machine; `0` is no cap. Absence reads a quarter of the cores. `SD_GATE_SLOTS` overrides it
  for one run. It grants nothing;
  see Parallel work.
- `sd.gate_workers`: how many test workers one local run of the pack's tests starts, 1 to 99.
  Absence reads five eighths of the cores over the gate cap, rounded up: a worker's children load more than one core. `TEST_WORKERS` overrides it for one run.
  It grants nothing.
- `sd.tmp_disk`: the absolute path of a RAM disk the gate and the tests put their temp folders on, used only
  while it is mounted and holds its ready marker. Absence is off: the pack assumes no operator's volume. It grants nothing.
- `sd.review_slots`: how many reviews may run their reviewers at once on this machine; `0` is no cap.
  Absence reads 2. `SD_REVIEW_SLOTS` overrides it for one run. It grants nothing.
- `sd.bundle_max`: how many items one build bundle takes when this machine claims it, a mechanical item half
  of one. Absence reads 3. The claim fixes a build child's budget at 120 minutes per 3 slots it took, never
  less. It grants nothing.
- `sd.bundle_max_low`: how many items one build bundle takes while every member reads low risk: marked
  `risk=low` in its fields, or its area averaged 0.5 blocking build rounds per item or fewer over 30 days.
  Low items that name one file group into one bundle of at most three; past three, or on a migration
  (`build.MIGRATIONS`), a low item naming a file already in the bundle stops it, as does one naming a file a normal member changes; `risk=normal`, an item naming a `docs/work/`
  design, or an area with no build history caps it at `sd.bundle_max`; an item naming `build.STATE_CODE`
  builds alone, whatever the cap. Absence reads 8. The claim notes on
  each item why it joined or was left out. It grants nothing. An item marked `risk=mechanism` adds a
  new mechanism: it builds alone, and its build reaches no review until the body or its design.md holds
  a failure table.
- `sd.build_model`: the model every build bundle this machine claims runs its builder on, as the builder's
  `--model` takes it (`opus`, `sonnet`, `fable` or a model id). Absence runs opus, and sonnet for an
  all-mechanical bundle. Every builder call runs at high effort, whatever the model. It grants nothing.
- `sd.lane_parallel`: how many lanes run at once on this machine, 1 to 8, counting runners an earlier hosted
  run started, since a runner outlives the run that started it. Absence reads 5; the gate's slots and load limit still hold lanes back below it. It grants nothing.
- `sd.lane_train`: how many queued entries of one repository one lane run gates at once as a stack, and
  lands as one train pull request, 1 to 9; 1 gates and lands each entry alone. Absence reads 6. It grants nothing.
- `sd.machine_cap`: how many code-writing builders, drafts and interactive builders may run at once on this
  machine, 1 to 16. Absence reads 6; the load guard still holds builds back. It grants nothing.
- `sd.repo_cap`: how many build bundles may build at once in one repository when this machine claims them,
  1 to 6. Absence reads 1, the one-bundle-per-repository rule. It grants nothing.
- `sd.builder_sandbox`: `on` runs the shell commands of each unattended builder this machine starts in Claude
  Code's sandbox; see Builder sandbox. Absence reads `off`. It grants nothing.
- `sd.secrets_file`: a file of secrets a sandboxed builder's shell commands may not read, such as the shell file
  that exports your keys. Absence names none. It grants nothing.
- `sd.auto`: what this machine does with no word from the operator, as a comma list of `threads`, `push`, `rule` and `enqueue`.
  `rule` lets a session take the option it recommends for a step that can be undone; `enqueue` lets a lead enqueue its build where `repo.runner_merge` is `auto`.
  `push` adds three messages to the hub's pushes, each sent once with the item's dashboard link: `<repo> sd:N landed` when a lane entry merges, `<repo> sd:N builder ended` when a lead ends a builder run, and `<repo> sd:N builder over budget` when an open run is silent past its budget and 30 minutes. A failure pushes with `push` unset too.
  Absence names none: sessions ask as before. A delete, a spend, a publish and an action that reaches another person always ask.
- `sd.overload_fallback`: `1` lets the hub build an overloaded satellite's fresh queued builds of a
  repository checked out there. Absence or `0` leaves them for the satellite. It grants nothing.
- `sd.gate_load_max`: the gate queue starts a gate only while load1 is below this; `0` is no load condition.
  Below 90% CPU busy, averaged over at least the last minute and over the last few seconds, load1 and load5 read busy times cores instead.
  Absence is no load condition. `SD_GATE_LOAD_MAX` overrides it for one run. It grants nothing.
- `sd.gate_check_seconds`: seconds one repository gate run may take, the merge gate's and `sd-review`'s check alike; unset is 7200, and a value past 9000 reads 9000, which the 180-minute lane-run job bounds.
- `sd.gate_settle_seconds`: seconds between two gate starts, and of low load1 while load5 is high; `0` is none.
  Absence reads 45. `SD_GATE_SETTLE_SECONDS` overrides it for one run. It grants nothing.
- `sd.fleet_owners`: comma-separated GitHub logins whose repositories `sd fleet stamp` treats as the operator's own.
  Absence reads the login `gh` is signed in as. It grants nothing.
- `sd.hub_name`: the hub's tailnet name, its MagicDNS name or bare machine name. A machine with its own database serves it
  on the tailnet and runs lanes from it only while its tailnet name matches; `bin/sd db fence` answers.
  Absence is no fence. It grants nothing; docs/sd-db.md has the answers and callers.
- `sd.status_companions`: the repositories `sd-status` lists beside the one it runs in, labelled by repository,
  as `<repo>=<other>[,<other>]` with `;` between repositories, each spelled as `bin/sd db repo list` names it.
  Absence lists none. A machine with no database refuses `set`. It grants nothing.
  Settings → Fleet sets it with a picker: pick a repository, then tick the repositories to list beside it. A tick saves
  at once and changes that repository's line alone; ticking B under A does not list A beside B. A repository the value
  names and the registry does not hold stays, marked not registered. Unticking the last companion of all is refused, as
  the key takes a value: `sd config unset --shared sd.status_companions` unsets it.
- `sd.jira_recent_days`: the days `sd-status` looks back for Jira rows; it lists the assigned or filed rows Jira
  updated inside them and counts the rest. A whole number from 1; absence reads 30. It grants nothing.
- `sd.gate_cache_gb`: the most gigabytes the local gate's warm Rust build folders may hold; `0` is no bound.
  Absence reads 40. `SD_GATE_CACHE_GB` overrides it for one run. It grants nothing.
- `sd.lane_root`: the folder that holds each repository's `sd-ship lane` logs and runner lock, as `<root>/<repository>/lane/`.
  The queue is in the hub database; a `queue/queue.json` an earlier version left there is imported once and kept as `queue.json.imported-<stamp>`.
  Absence reads `$XDG_STATE_HOME/sd/lanes`. `SD_LANE_ROOT` overrides it. It grants nothing.
- `sd.bulk_storage_root`: the folder for large uncommitted data, as `<root>/<repository>/`; see
  Parallel work. A bare `sd db backup` writes under `<root>/sd-workflow/backups`.
  Absence is no bulk root: an ended build's logs then stay in `$XDG_STATE_HOME/sd/builds`. It grants nothing.
- `sd.privacy_patterns`: the privacy-pattern file `sd-docs-lint --pr-body` checks a pull request body against, one
  extended regular expression per line. Absence reads `privacy-patterns` in `$SYSTEM_TOOLS_CONFIG`, else in
  `${XDG_CONFIG_HOME:-~/.config}/system`. A missing file, or one with no pattern, fails, so no body publishes unscanned;
  `python3 bin/sd_install.py --repo` starts it with the home directory; the operator adds the rest. It grants nothing.
- `sd.notion_private_folder` and `sd.notion_team_folder`: the Notion page id, or page URL, of the folder a `notion=` mirror goes to;
  `notion=dict(team=True)` takes the team one. `sd.notion_experiments` and `sd.notion_experiment_tasks`: the data source ids
  `sd-research-kit project` writes item rows to. While the database holds no row for one, its old variable answers
  (`SD_NOTION_PRIVATE_FOLDER`, `SD_NOTION_TEAM_FOLDER`, `SD_NOTION_EXPERIMENTS`, `SD_NOTION_EXPERIMENT_TASKS`).
  A machine with no database refuses `set`. They grant nothing.
- `sd.ticket_guard`: `on` refuses a take of an item whose open ticket another person holds, as the last sync
  read it: a move to in progress, a Build and a teammate start. A row every machine reads; absence is off.
  A machine with no database refuses `set`. It grants nothing; docs/sd-db-reference.md § Ticket guard has the cases.

Installation supplies no grant. A new operator must state their own policy; never copy another user's personal permission.
These settings start no background work, enable no runner policy, and bypass no ownership, review, CI, or protection gate.
Review depth, author exclusions, spending limits, and the review table's automatic pass caps remain unchanged.
The upstream pull-request exception in `AGENTS.md` still requires permission for that specific PR.

Review resolution is ordered: machine deny; present local restriction; configured standing policy; otherwise refusal.
A local named list restricts recipients. An explicit empty list denies all; malformed local consent refuses.
An absent local key inherits standing policy. `--explain` and review receipts identify the authorization source.
Linked worktrees share the main checkout's local block; installer output and review receipts name that canonical path.
Unreadable existing configuration paths refuse, including directories and dangling links.
Ship receipts bind the external-review policy source and value; changing it invalidates the recorded review.
Unrelated machine settings do not invalidate reviews.

## Overrides

The `CLAUDE.local.md` block carries these keys, and the pack reads no others.

- `mode: full | minimal | guest`
- `check: <the command that verifies this repo>`
- `test: <optional, when the repo spells its tests separately>`
- `lint: <optional, same>`
- `reviewers: <entry@recipient pairs that may receive this repository's diff, e.g. claude@claude+3f9a1c2e, baseten@inference.baseten.co>`
- `guest_allow: docs/decisions   (optional; the only tree a guest repository can take out of the refusal)`

`check`, `test` and `lint` run in that order and are optional; one combined command can use `check` alone.
`reviewers` restricts the effective authorization described above. Each local entry binds its destination:
a URL host, or an executable with a fingerprint of its command and declared environment names.
A changed destination or fingerprint needs a changed local allowance. Standing `configured` policy follows the current registry instead.
Transport restrictions and the operator's responsibility for tool configuration remain unchanged.

The installer preserves an existing answer, including empty denial. Malformed existing blocks and unknown answers refuse without rewriting consent.
Without local consent it inherits an explicit machine policy, or offers enabled recipients with no default grant.
An explicit empty answer writes a durable empty restriction. Earlier installers erased some empty answers;
missing historical keys cannot distinguish those answers from repositories never configured. Inspect them before granting standing policy.

Everything under Opt-in above is asked for by name, in the moment, rather
than switched on in a file. Naming it is already the whole cost, and a key that
turns a lane on permanently is a default in disguise: it stops being a decision
you make about this change and becomes one you made about this repository,
months ago, for reasons the file does not record.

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
  `sd-ship lane enqueue` refuses it the same way, for a lead's own branch and for `--build`: nothing is queued or pushed until the body or its design.md holds the table (sd:15858).
- The lead reviews the branch with `sd-review`. The builder fixes each blocker, test first.
- A research repository whose review declaration names a lens has the lane review a branch of markdown prose through that lens. The lead names it by hand, `sd-review --scope branch --lens research-brief`: a plain lead pass of such a branch does not stand for the lane's. No branch there is skipped as docs-only: a branch with code, an agent-steering file (one under an `agents` folder too), a skill, design or spec file, a `never_skip` path or any file that is not markdown gets the plain review. While the review declaration does not read, or git cannot list the branch, the review kind is unknown: prepare refuses, names the fault and spends no pass, and no recorded pass clears the merge.
  To set it, print the current declaration with `sd db repo declare PATH review`, add `"lens": "research-brief"` to that object, and declare the whole object back: the command replaces the declaration, so a key you leave out, such as `never_skip`, is dropped.
- The lead's next `sd-review` checks only the fix when the fix changes only the files the blockers name, or tests. Any other change, a merge of main, or a lane review since gets the full review again.
- A reviewer whose last 3 answers were unusable sits out for an hour: `sd-review` reads it last while another is ready, then tries it again. Health's Service status shows each reviewer's failure rate over 14 days.
- Gate and review slots share one lock pool per machine. Each slot taken or given back copies its holders to Health's Service status, one row per host: a hint, since the local lock decides.
- A reviewer can be a model server on this machine: see Local models, under Configuration.
- On a clean pass the lead enqueues the item. The lane merges main, runs the local gate (`sd/local-gate`), then pushes and merges.
- When main changed a file the branch changes too, the lane reviews the merge in full. A blocker on lines the merge left as the lead's clean review read them becomes a "Review follow-up" item and the branch lands. It still blocks when it can lose data, leak a secret or cross a trust boundary, when the merge changed a cited line, when git cannot compare, or when any other blocker stands. A lead review that rests on rulings, a branch with a newer commit of its own, or no lead review files nothing (sd:15149).
- Past an item's 3 blocking review rounds, builder and lane together, the lane files each later blocker as a "Review follow-up" item too, and the branch lands. One that can lose data, leak a secret or cross a trust boundary still blocks (sd:15146).
- A branch that changes only tests and prose gets one review round. Fix each blocker once and prepare again: that head runs the gate alone, with no reviewer, and prints each blocker no ruling answered as a warning (sd:15772).
  Never such a branch, so reviewed each round: one with a make file, a shell script or CI configuration (under `docs/` too), a dot path, a test module that checks the whole tree (its `# select-tests: always-run` line), a design record or a file that steers agents. Another script kind under `docs/` (a `.py`, a `.js`) still reads as prose where the repository's `docs_skip` holds it.
  A blocker the lead must rule is no warning: a loss or a leak, a trust boundary, a trigger missing or unknown. With one unanswered, the later head is reviewed (sd:15844).
  The cost: a later head that changes nothing still clears, its plain blockers as warnings. The rule is in `skills/sd-ship/references/lane-rules.md`; which findings block is in `skills/sd-review/references/procedure.md`.
- The lane lands one item at a time per repository. Watch it on [Today](/today) and [Activity](/activity).
- In a repository that merges by rebase, has local CI and does not require strict checks, main can move after the approval. The lane then pushes nothing, so the approval stays: merge gates the branch merged into the new main and posts `sd/local-gate` on the approved head (sd:13039).
- While an entry waits, up to two deep, the lane gates its predicted landing and then reviews it. The Queue row shows that verdict as `review`. A passing one stands at the entry's turn when the catch-up holds the same trees; a wrong prediction gets the full review.
- Up to six queued items of one repository land as one train: one gate at its tip, one pull request (`sd.lane_train`). A red tip is split in halves until the first failing item is found; the items before it land, and it is gated alone on its own turn.
- A fix to the lane itself can jump the queue. Set Hotfix to Hot on the item's Details, or on its bundle's row in the Queue, or run `sd task edit N --hotfix hot`. The mark is for pack and system items only. Its entry then goes first, behind earlier hot entries. A retry that only merges main again keeps the review that passed, and the gate still runs. Super also pins the hub to the fix before it merges: in the item's worktree, run `sd-ship hotfix pin --item N`. It needs a passing `sd-review --scope branch` at the head and a passing gate there, refuses a change to `lib/sd_db`, and marks the item Super once the hub moved. The hub goes back to main when the entry merges or is cancelled, or after 24 h.
- A gate that failed only in tests is remembered for 6 h. When the next head changes only `test_*.py` files under `tests/` or `dashboard/tests/`, its gate runs the precheck, then `make test` on the failed and touched test files and the tests that import them, as a scoped lane gate selects them, and reuses the shards that passed. It needs a passing nightly full run, and an installer test always takes the full gate. Its receipt names what ran and what it reused. Any other change runs the full gate (sd:14153).
- A builder runs the repository's `make precheck` at its final head, where the Makefile has one, before its report (sd:13824). Here that includes the house-rule tests: vocabulary, file ceilings, skill shape, hub-only marks, suite shape and help text (sd:15149).
- At the builder's report the run checks what enqueue would refuse: line lengths, the title, the leak guard, the failure table and the body lint. A refusal goes back to the builder before any review (sd:13230).
- An item with a Jira key opens its pull-request body with one line that names the key, its epic and its plan step. The run checks the key at the same point.
- A lead that runs a builder itself opens a teammate run: `sd builds beat --start ITEM --worktree PATH --branch NAME --budget MINUTES`. While it is open, `lane enqueue` refuses that item (`teammate_held`); `sd builds beat ITEM --end` closes it once the builder reported.
- After a merge, `sd builds prune`, run in the merged repository's checkout, removes its merged worktrees, as Health's Remove merged does, and names each one it keeps and why. A live session on this machine keeps a tree it works in or writes to; one it only named to read, for 2 hours after the last naming.

![The lane: builder, lead review, enqueue, gate, merge](/ui/help/lane-gates.svg)

## Where artifacts live

- Item state, notes, rulings and reports: the workflow database. Read them with `sd task show N` or on [Tasks](/tasks).
- A work item's design: `docs/work/<item>/design.md` in its repository.
- Generated HTML reports: `docs/dashboard/` in each repository, ignored by git. [Documents](/documents) lists them.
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
commit `Delivers:` lines close nothing. Co-delivery needs `--deliver`: an `--associate-only` claim closes nothing. `prepare` strips any other owned line from the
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
`reviewer`; the provider registry below maps them.

No post-merge external review runs.

## Advisory

- Copilot is an optional second review after local review; `sd.copilot_review` under
  Standing authorization decides when `sd-ship` requests one.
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
  `sd-ship lane prune [--dry-run] [--json]` deletes the older proven-landed branches of one repository and names each kept branch with its reason.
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
  see Standing authorization. No permission covers a merge that skips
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
- The `adv`, `sug` and `prk` columns show only while their filters are on.
- An item blocked with the reason `rides draft #N (sd:M)` rides M's pull request: it folds under M's row, which counts its riders and opens to list them. M's pull request is its PR wait's, else its build run's or lane entry's. A rider an old lane entry of its own still holds rides too. A rider keeps its own row while its lead has none, or only an open, suggested, parked or advisory row, or is on another pull request than #N; a rider's link opens the rider. Only a rider's open or suggested row folds: one with a build, lane entry, pull request, parked or advisory row of its own keeps it, with its controls.

![The Queue's states: suggested, working, building, next and merging in the flow; blocked and review wait; parked and advisory are set aside; a merged item leaves](/ui/help/queue-states.svg)

- Each state, in the order an item passes them:
  - Suggested: the item is ready, due or planned, and no build holds it. It waits for a Build.
  - Working: its build is queued and waits for a builder slot. A live session on the item shows here too, as does a builder's gate in the lane. The worktree a cancelled build left does not.
  - Building: a builder holds a slot and writes the code in its own worktree.
  - Next: the branch is built and reviewed. Its lane entry waits its turn, and the row shows its position.
  - Merging: the lane runner holds the entry. It merges main, runs the gate and the review, then pushes and merges.
  - Review: the pull request waits on a person: on you (changes asked for, a failing check, a comment to answer) or on reviewers. One whose branch needs no approval and that waits only on a required check, such as a gate status that never posted, names that check and counts on checks, not on reviewers.
  - Blocked: a build, a review or a lane entry failed, or the build waits on another item. The row says why and who acts.
    A row that says `waits on PR` did not fail: its merge waits on an approval or on a check that still runs.
  - Advisory: a review filed the item for a later fix. Show advisories lists these rows.
  - Parked: the item is set aside, by hand or by the nightly prune. The Parked filter lists these rows.
- Each move:
  - Suggested to Working: Build on the row, `sd builds build N`, or auto-pickup queues its build.
  - Working to Building: the dispatcher claims the build once a builder slot is free and the load is under the limit.
  - Building to Next: the builder reports, the review passes, and the item is enqueued in the lane.
  - Next to Merging: the lane runner claims the first entry. The arrows and Top change the order; Hold skips an entry until Release. The lane holds an entry itself after repeated hub faults, and it waits for Release too.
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

## Daily use

- Capture work without a PRD: Today, or `sd task add "Title"` — it takes the registered checkout enclosing cwd; `--belongs-to PATH` files it in another registered checkout, as `edit` moves one; `--no-repo` files one that belongs to none
- Prioritize, schedule, add details: The item page, or `sd task edit ID`
- Move a task or followup to the right checkout: `sd task edit ID --belongs-to PATH` — `.` names the checkout enclosing cwd; `--no-repo` leaves it belonging to none, as it does on `add`. An unregistered path is refused, and the move is recorded as an item note. The move prints the checkout it landed in; ordinary output names a row's checkout only when it is not the one you are standing in
- Clear a stale branch name: `sd task edit ID --clear-branch` — sets the row's branch to none and records an "Updated branch" note. An in_progress item is refused, because `sd-docs-lint` wants it to record a branch; use `--branch`
- Record or replace an item's branch: `sd task edit ID --branch NAME` — sets the row's branch and records an "Updated branch" note; the build records one when it claims the item. A row with an active build or a retained runner lease is refused (sd:7659)
- Park an item by hand: `sd task edit ID --park` — stamps the park now, as the nightly prune does for an untouched P4 item, and records a "Parked" note; `--reason TEXT` adds the reason to that note as `Parked by WHO: TEXT`, so a job can find its own parks. A done item is refused; an item already parked keeps its first stamp. A writing piece parks with `sd writing park`. A build refuses a ready item parked this way until Unpark (sd:11231)
- Bring back a parked item: The dashboard's Unpark control, or `sd task edit ID --unpark` — clears the park and records an "Unparked" note. A writing piece revives with `sd writing park --revive`
- Reclassify an item filed as the wrong kind: A task's item page, or `sd task edit ID --kind KIND` — the kinds are `sd_db.workflow.HAND_KINDS`, the same three `sd task add --kind` offers. A move to `idea` carries no repository, so a row that has one needs `--no-repo` in the same command. A `followup` keeps its repository (sd:809). `edit_item` refuses a produced row (a contribution or skill-review task), an `idea` that is a writing piece, and a row with a queued, running or ending build, and records every change as a "Changed kind" note naming who made it
- Record what an item waits on: `sd task edit ID --blocked-by M`, repeated for several, sets the set and replaces the old one; `--clear-blocked-by` drops it (pack sd:9570). A done item, the item itself, a missing item or a cycle among open items is refused. No build takes the item while one it names is not done: the press refuses, auto-pickup skips it, and a queued build whose dependency reopened ends blocked at its start. A done writes nothing; the next auto-pickup tick takes a ready item. `sd task show` prints `waits on:`; the item's Details list it and its Queues row says `waits on sd:M`
- Hold a build until a date: Park it (`sd task edit ID --park`) and Unpark it on the day: a due date is a deadline and holds no build. A recurring occurrence waits for its opening day, `recurrence_lead` days before its due date: the press refuses it with `waits on <date>` (sd:11231)
- Mark a small item half a bundle slot: `sd task edit ID --work-kind mechanical` sets `fields.work_kind`, so a build bundle counts it as half a slot; `--work-kind normal` drops it (sd:10758). `--work-kind design` makes it a design item, which keeps that kind, refused while a build owns it or the lane holds it; a Retry of its ended bundle leaves it out, and it builds its design first (sd:12044)
- Mark a workflow fix hot: `sd task edit ID --hotfix hot` sets `fields.hotfix`, with a note; the Hotfix control on the item's Details, or on a bundle's Queue row for its lead item, does the same. `lane enqueue` and `lane retry` place a hot item's entry first among the pending entries, behind earlier hot entries, and the mark's edit places an entry already waiting the same way; a prepare whose head only cleanly merges the base into a head a lead or lane review passed reuses that pass and runs the gate alone. `--hotfix off` drops the mark; `super` is refused until its hub pin exists
- Change task status: The item page, or `sd task status ID STATUS`
- Close or reopen an idea: The item page, or `sd task status ID done --reason TEXT` and `sd task status ID planning` — for an `idea` that is no writing piece and no vault row (`sd_db.workflow.hand_idea`); the reason is optional
- Close a task or followup nobody will do: `sd task cancel ID --reason TEXT` — `done` with a `cancelled` receipt, as `sd work cancel` writes; a finding carried to the row reopens
- Record and resolve an action: The item's notes, or `sd task note ID TEXT --kind action` / `sd note resolve NOTE_ID` — a note on a done item prints an advisory naming its delivery, and still lands
- Answer a question: Decide, or `sd task note ID TEXT --kind decision --answers NOTE_ID` — records `Ruling on note #NOTE_ID: TEXT` and resolves the question in one write; it refuses a note that is not an open question on that item, and a review batch's question
- See the same inventory as the dashboard: `sd today` — a one-line summary, then ten tables in one order: attention, operations on this machine (each open report line that names this host, then the gate line), decisions (each with the note id `--answers` takes), landing now (position, a held entry's `sd-ship lane release ID`, and the time each entry started or was queued), delivered in the last 24 hours by a merged PR or verified delivery (PR, merge commit, landed time, then a `+N closed by hand` line), planned (due after today), blocked, unscheduled, actions (open action notes), each capped at five rows (`--all` lifts the cap), then all due and active work. An empty table prints its heading with `(0)`. `--only NAME`, repeatable, keeps one repository's rows by short name, or `fleet` for items in none, in every section, count and `--json`. `sd today --json` and `sd store items --json` give the work rows; `sd_db.today` gives every section as plain rows; the `sd-next` skill turns it into the operator's status
- Cancel a writing piece: `sd work cancel ID --reason TEXT`
- Record verified code delivery: `sd task status ID done --delivered-by FULL_COMMIT_SHA`
- Close a task or followup whose merge carried `Item:` without `Delivers:`: `sd work deliver ID FULL_COMMIT_SHA --associated --reason TEXT`
- Promote an idea to a registered writing piece: `sd writing promote ID [--slug SLUG]` — the row keeps its id and becomes piece `YEAR/slug`, scaffolded from the repository's `templates/piece-template.md`; the writing checkout it runs from is the target, and elsewhere the one repository that registers pieces is
- Move a writing piece through its stages: The Writing page, or `sd writing stage --piece YEAR/slug --stage STAGE`
- Inspect current writing evidence: The item page, or `sd writing readiness --piece YEAR/slug`
- Run the adversarial gate on a draft: `sd writing adversarial --piece YEAR/slug` — renders the shared `writing-draft` lens, runs codex read-only on the checkout, and writes `adversarial.md` stamped with the draft it read; `sd writing gate` records the verdict
- Mark a review companion current after a revision: `sd writing reconcile --piece YEAR/slug --artifact adversarial|research --note-file PATH [--reviewed-digest DIGEST]` — refuses an adversarial reconcile once more than 25 % of the draft is prose the last run did not read, and any reconcile whose `--reviewed-digest` is not the draft's
- Park or revive a piece: The item page, or `sd writing park --piece YEAR/slug [--revive]`
- Observe jobs and builds: Health → Jobs, `sd jobs list`, `sd builds list`, `sd builds get ID [ID ...]`
- Wait until builds end: `sd builds watch [ID ...] [--item N ...] [--timeout MIN] [--until merged]`; prints a line per state change, then one JSON line `{ok, builds: [{id, item, state, worktree, report}]}` once each has left queued, claimed, running and in_session; `--item` follows the item's newest build, a teammate or design run too; `--until merged` also waits out a done build's lane entry and is `ok` only when each merged, and ends at once, exit 1, on an entry the lane circuit breaker holds, though another build still runs; exit 1 at the timeout (default 240 minutes, `code: timeout`) or when the database does not answer (`code: hub_unavailable`) (sd:11279)
- Inspect launchd services: Health → Machine, or `sd services list`
- Start, stop or restart an eligible user service: Health → Machine, or `sd services start/stop/restart LABEL`
- See weekly numbers, cost and providers: Metrics
- Request a supported retry or stop: Health → Jobs (Run now, Cancel), `sd jobs retry NAME`, `sd jobs cancel NAME`
- Start a build: the one verb (sd:9063): `sd builds build ID [ID ...]`; a planning item is set ready first; an item whose bundle ended blocked or cancelled is retried, worktree kept; one whose lane entry failed is Fix, the lane's reason its finding; `--finding TEXT` is Send to builder, on a fresh build too, and sets an in_progress item no build holds ready in the same write (sd:12051), refused where it would start a design run; one refusal refuses the selection
- Take one item out of an ended bundle, lead included (pack sd:9709): `sd builds build ID --drop`, on the host that built it: the kept items' commits are cherry-picked onto a fresh branch and worktree from the base under a kept lead, the item builds alone, and its old commits and files stay in the old branch and worktree; a commit that cites both sides, or one that cites no item, refuses the drop; a bundle whose lane entry failed drops too, and its entry is handed back as Fix does (sd:12294), one a done lead's close cancelled too; it keeps the members Fix would send back, and a member set aside whose question waits stays parked
- At the round cap, the members the cap does not name leave the bundle in one drop and each builds alone (sd:15113): the dispatch tick drops them once the reap releases the run; the capped members build on a new lead, whose run asks the round-cap question again past its review. A refused split leaves the question for the whole bundle, its reason noted on the lead
- Run one build-dispatch tick: reap, lane watch, claim, spawn: `sd builds dispatch`; the hub's job runs it, or `sd_install.py --jobs on`'s
- Supervise one build run, or list the live sessions: `sd builds dispatch --supervise RUN`, `sd builds dispatch --sessions`
- Cancel a queued build or a running build: `sd builds cancel ID`; a queued or running build's items are parked, so auto-pickup skips them until Unpark (sd:9222); a running build's answer names the pending request in `cancel_requested`, and a repeat refuses until the run stops (pack sd:9375); a blocked row's cancel parks nothing; a queued lead takes its queued members with it, and the answer lists each member's row under `members` (pack sd:9266); a blocked lead takes its blocked members with it the same way, none left out of the bundle, so its branch still enqueues (sd:11049); a member cancelled on its own leaves its bundle, and once the bundle ran, its next run holds the branch before a builder starts if the branch carries earlier work, as after a subset Retry (pack sd:9709); a lane entry on the bundle's branch drops a citation of it and lists it under `## Left open`, and refuses it as the entry's item, an `--item` or a retried saved close (`member_cancelled_alone`); the run checks again before prepare and before the merge, and fails the entry with that code; `sd-ship merge` enforces it right before it publishes, on every path

Capture defaults to Task. Followup, Comment, Question, Decision and Proposal
require a Related item; the short inline CLI hint follows that selection.
`sd task note` defaults to Comment and accepts all five note kinds through
`--kind`. Use `--kind action` for work still owed that should appear in Today.

A capture typed on an area's page (Home, HOA, a plugin page that stands for an area), or on a page under one, with no
repo picked is that area's own item, as `sd task add --no-repo --area <id>` files it. With a repo picked, or on any
other page, the row is placed by its repository, and one with neither is Personal's.

`followup` is an item kind only: `sd task add --kind followup` files one that
has no parent item and is worked in its own right, so it survives the item it
was filed against being deleted. Work still owed on an item is an `action`
note, which `sd note resolve` closes; migration 056 (sd:11276) renamed that
note kind from `followup`, so the word has one meaning. The item is otherwise
a task -- it takes
the registered checkout enclosing cwd (`--no-repo` files it against none), and
`sd task edit` changes its title, body, priority, due date and checkout.
`proposal` is a word in both lists with only one live half: the
note exists, the item kind is reserved and nothing creates it, so neither
`sd task add --kind` nor `sd task edit --kind` offers it. The other three --
Comment, Question, Decision -- are notes and nothing else. `docs/sd-db-reference.md`
holds the full table of both closed lists.

The `sd` launcher is installed at `~/bin/common/sd` and is also managed by the
system repository's bin-links installer.

Run writing commands from the root of a content repository: the checkout that
holds `content/`, `profile/` and `templates/`. JSON item responses carry a revision;
`--if-revision` requires the state you inspected. Browser forms always carry it.
Parked pieces and their followups stay out of Today, Tasks and resumed-session
followups. The Writing view can show parked pieces explicitly and revive them.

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

Use `dismiss` for an observed row with no item that will never settle, such as
a pull request whose repository was re-created and now 404s. It acknowledges
the row's active events and moves it to `closed`. New attention shows it again
until acknowledged; a lifecycle change (open, closed, merged) ends the dismissal.
Nothing dismisses a row automatically. A row with an item closes through its task.

A comment stays on you after you reply, and its reason then ends in "you replied
after this". sd does not guess which comment a reply answers. Acknowledge on the
row clears every attention event of that row, not only the comment; to close one
comment alone, run `ack` with its event.

A closed pull request leaves Awaiting you: only its "Closed without merge" event
stays, when someone else closed it. A comment, label or draft change on it is
no longer owed.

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

The ordered list uses the shared dashboard projection. It keeps unknown and
stale observations visible. Local task completion remains an explicit task
operation; an upstream merge does not complete the task, and neither does an
upstream issue closing. Any row whose last observation reads closed takes the
terminal `closed` lane, which sorts after every open row: a closed issue, and a
pull request closed without merging, which awaits no one. A later observation
that reads open returns that pull request to `awaiting_them`; a merged pull
request stays in `merged`. Active attention still wins: a row with an
unacknowledged event, such as `Closed without merge`, stays in `awaiting_you`
until that event is acknowledged.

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
- A released entry's lane review splits the item from that round on: a blocker on a file an earlier review of the item also blocked becomes a "Review follow-up" item, and the rest lands. It still blocks when it can lose data, leak a secret or cross a trust boundary, or when any blocker cites a file no earlier review blocked (sd:15444).
- `sd-ship` runs at most 8 automatic review passes on a branch; the next needs `--additional-review-for`. A branch whose review began before the cap of 8 keeps the cap of 15 it began under, so its 16th pass needs the request. `--restart-review REASON` starts the review again when a reviewed head is no ancestor of the branch, as after an amend; the passes it sets aside still count toward the cap.
- The answer is one line per blocker, `N: fix|file|reject - reason`, and nothing else. Any other form or a partial answer is refused, with an example, and the question stays open. An answer saved in another form before this rule rules nothing: the next Retry blocks before it builds, and the question is open here again and says why.
- An advisory gets a one-line note, a filed item (`--ref advisory:<date>:<slug>`), or the Sunday advisory sweep. The Queue on [Today](/today) has a Show advisories toggle.
- The Queue's External filter, off by default, shows the items whose ref names a Jira or GitHub issue (`jira:KEY-N`, `github:owner/repo#N`). Each such row, and its Details, says who filed the issue and who owns it, `unknown` when the last sync did not say.

## Recovery

`sd writing recover` reconciles an interrupted registration journal. It
restores only files still matching this operation's output and preserves
concurrent edits for explicit reconciliation. Database restore stages and
validates the snapshot before replacing a live database; it does not unlink
live WAL files. Migration 057 installs a snapshot from before or during
the file cutover with its rows, which held each piece's stage then.
`sd restore resume` ends the restore hold once its blocked builds and
frozen bills are reconciled; it refuses while a checkout holds a piece file
the restored store has no row for, until `sd writing register` adds one.

`sd shadow sync --strict` fails when any configured tracker's interval
remains incomplete; a tracker whose variables are unset is reported as not
collected and does not fail the run. It retains collected rows and holds the
cursor for a later retry. The recovery flags bound GitHub only: given either,
every other tracker prints `skipped (recovery window is GitHub's)`.
Bound recovery with `--since` and `--until`, using timezone-aware ISO timestamps
such as `2026-09-06T10:00:00Z`. Bounds are inclusive UTC seconds; fractional
seconds round down. The end cannot exceed the current time. Equal bounds
request one second. Complete historical intervals retain a later cursor.
Complete intervals separated from the cursor also retain it, preserving the
uncovered gap. Both cases report successful coverage and cursor retention.

`--max-requests` accepts a positive integer. `--max-seconds` accepts a positive
finite number. Omitted controls use the library defaults. Invalid controls
refuse before database access. If coverage exceeds these limits, retry a
smaller interval or increase the limits; strict mode continues to report
failure until coverage is complete.

After the syncs, an ordinary run makes one pass of the issue loop (pack sd:15778).
For a repository whose GitHub issues setting is `file`, each new outside issue becomes one planning task,
listed under Queue's External filter, with the issue's text kept as outside text in a note.
An issue you opened yourself is never filed.
When that task is done, the pass posts one comment on the issue and closes it: completed, or not planned for a
cancelled task. The comment names the reason you gave and the merged pull request and commit links;
a text that fails the File issue check, which reads the checkout's branch and worktree names too, is left out or
replaced by one neutral line. The issue still closes, and a `held:` line and the task's closing note say what was held.
A failed comment or close prints `not done, retried next run`, fails a `--strict` run and records nothing closed.
A recovery run makes no pass. Its lines start `shadow sync[issue loop]:`; a pass with nothing to do prints none.

Two refusals print one `sd:` line on stderr and collect nothing more.
Exit 3 means a satellite ran the verb; run it on the hub.
Exit 4 means another shadow sync holds the lock; retry when it finishes.

The dashboard launcher uses the command pack's installed library in an isolated
interpreter. Health verifies schema, loaded process identity and hashes of the
running build; changing installed code requires a restart. Provisioning refuses
to replace a newer schema library with an older committed system version.
A source commit or merged pull request alone does not establish the installed runtime.

## Limits of the controls

Job actions apply only to recognized installed launchd jobs. Unknown runtime
output disables controls. An accepted request is not a completed job; the UI
shows the observed state separately. Repeated requests are suppressed until
the observation changes. The pack has no runner command;
`sd-ship` records reviewed delivery and verified remote merges.

# References

## Where answers live

- `sd task show N`: every note on an item, its rulings and questions too. On the dashboard: [Tasks](/tasks).
- [Decide](/decide): the questions that wait on you.
- Watched repositories: a weekly run of `sd skill intake --review-watched` files one question per changed repository on its watch item, adopt, watch or untrack; its pin moves after the question. The run exits non-zero, and names the repository and why, when a step fails, a watch is lost (its pin left the branch) or a pin write is refused.
- Skill study: a run of `sd skill intake --study` reads one watched repository in depth, never-studied first, then the one studied longest ago that changed, and files one question of adoption ideas on its watch item, starting `Studied at`; it moves no pin. Decisions lists that question, and the weekly watch review's, while the watch item stays parked.
- [Reports](/reports): the job reports and alerts.
