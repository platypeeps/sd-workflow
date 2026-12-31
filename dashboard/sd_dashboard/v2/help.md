# Getting started

## Say this to a session

- "what next", "what do you need from me" or "status across all repos": the status in five tables, then the waiting questions one at a time. Reports only; it records your answers.
- "next here": the same, for the repository the session stands in.
- "grill": the weekly grill questions, one at a time, when Today shows a Grill ready row; a weekly scheduled run of sd-next's `references/kiss-audit.md` files them.
- `/sd-next <phrase>` runs any phrase in the table above as the skill, by name.
- `! <cmd>` runs a command yourself, in the session's shell; the session sees its output.
- Something does not work? [Troubleshooting](https://platypeeps.github.io/sd-workflow/troubleshooting.html) lists each message, its cause and its fix; Chat answers from it too.

## Pages

- [Today](/today): what is going on, then what needs you. Two or more open pr-attention reports are one closed row there; open it for each pull request. From a terminal on the hub, `sd today snooze <row id> --until 2d` snoozes a row and `--clear` shows it again.
  The strip of nine tiles is on Needs you alone. Its Running tile holds the builder runs at Build or Review, the changes in the lane, the late runs and the count landed today. It is amber when a run is past its due time, and a press opens the Queue view.
  Running now, first in the Queue view, draws each open builder run and each lane entry at its stage (Build, Review, Gate, Merge), with the count landed today. A ring holds the share of a run's time left to its due time; past it the ring is dashed with a triangle. N more opens the table under the track, which lists the same rows by due time; Collapse hides it. The Queue's filters do not filter it.
  The Timeline view opens with the day dial: a 24-hour ring, midnight at the top, with bands for meetings (when the Calendar plugin is installed), job slots and builder runs. The hand is the time of the read. Hover a mark to see what it was and, for a failed job, why; launchd keeps the last result only. The rows beside it hold the same facts and are the links; a hatched band was not read, and the key says why. A finished builder run stays on its ring from its start to its end, drawn by how it ended: landed, ended with no landing yet, failed, blocked or cancelled; a bundle is one arc, and a build that ran again has one for each run. Each ring has its own colour, and the legend under it names the ring and each other mark style drawn now; the chart below it has a legend of its own. Beside the chart are five counts: Landed 24h, Landed today (since midnight), Landing, Due this week and Blocked. The chart's Range is 1 hour, Today (midnight to the read), 1 day or 7 days.
  A `pin|<key>|<file>|<label>` line in `documents.conf` adds a view after Timeline that frames that served `*.app.html`; it loads on its first show, reloads on Read again and names when the file was written.
  - Briefs, at `/briefs`, under Today, built in, off on a new install, and turned on or off in Settings, under Plugins: the routine briefs, new first, one source per series; series that share the text before their first comma are one source; Mark read, or Mark all read; an area's page shows the same read state. Range goes from 1 day to 30 days, then All, the newest 1,000. Today lists the new ones of the day in one line; the rail counts the new ones of the last 7 days, the range the page opens with. Read opens a brief on its item page. Off, Today's briefs line and Timeline lane, Jobs' Cadence and an area's Briefs view go too.
    Topics, the button at the right end of its bar, opens the research topics the briefs follow, at `/briefs/topics`: Add topic, Remove, Restore and Delete.
- Decide, at `/decide`, built in, off on a new install, and turned on or off in Settings, under Plugins: the questions and rulings that wait on you, Scoring, and the Ideas and Followups queues; the Area pick narrows all but Scoring and the News leads. Off, Tasks lists the ideas and followups, and `sd task note` answers a question.
  On Scoring, Suggest labels asks the `fallback` provider role (`sd providers configure`) to pick an option for each selected row, up to 25 a press; it shows the pick and a reason under the provider's name and never labels: its digit or a click on it labels as before.
- Messages, at `/messages`, built in, off on a new install, and turned on or off in Settings, under Plugins: the messages the watchers flagged, one group per watcher, to read and mark read; the built-in Slack plugin feeds it, and with Slack off the page says so; Needs me shows the new ones that name you or answer a thread you wrote in, with nothing from you since; Mentions me and Range (1 hour, 1 day, 7 days, by the time sent) narrow it too; a group shows 25 threads a page, and its Mark read marks every page; Expand all and Collapse all act on every group; the newest Slack digest links at its top. The Area pick shows one area's watchers: a plugin lists its own in its `watchers` key (`sd config set <prefix>.watchers a, b`), and the core list's are Personal.
- [Tasks](/tasks): every item but the ideas and followups Decide lists, with its notes, status and controls.
  Each item has its own page at `/items/<n>`; an old `/item/<n>` link opens it there.
  A preview item's page also shows a Preview panel, once preview mode's own switch (`sd.preview` names 15925) is on: whether the item's switch is on, the address of each repository's preview, its size, and its slices: building, in the lane, waiting or landed.
  Its four controls change one row each. Start preview names the item in its repository's preview, and Stop preview takes it out; Health's Services starts and stops the preview itself. Turn on for everyone and Turn off ask first and name each page, route and job. A page shows or hides once the dashboard restarts, and the panel gives the line until then. Turn on for everyone needs a started preview, and every repository of the item under the managed policy.
  Size counts what is not on main yet and says Fine, Getting big or Too big, with what to do; it blocks nothing. It is Not known while a figure did not read. An open preview item that is not Fine has a row in Today's Needs you.
  Its Details' Apply proposals queues a skill review's proposals as one build; Run registered command runs a `commands.yaml` entry on the item, its output in Activity while that plugin is on.
  Add note there writes a comment, action, question, decision or proposal, and Resolve closes one; a note typed in Capture is a comment.
  A note that starts `claimed:` is refused while another session's claim, under 24 hours old, holds the item, as `sd task note` refuses it.
  Move to takes an optional reason, recorded on the move; a Done on a task whose branch has no recorded merge needs one. Priority's "not recorded" clears a priority.
- GitHub, at `/github` from the GitHub plugin: your pull requests, open and recently merged; No ticket keeps yours that name no issue, for the owners a plugin's settings list. Contributions, Dependabot, Tracked and Protection are its other views. Its merged and closed rows are counted on Metrics, under Settled.
- Tickets, at `/issues`, built in, off on a new install, and turned on or off in Settings, under Plugins: Your tickets, the GitHub issues and Jira rows assigned to you, filed by you or watched, and Ticket Intake, the issues to file as items, in pages. A bulk action reaches only the picked rows on screen: a filter, another page or another group drops a pick. Off, no area page counts or links to tickets, Settings lists no ticket categories, and the names stay.
- Writing, at `/sdw/writing` once the sdw plugin is added: each writing piece and its stage; a gate row's refresh runs research, fact-check or the review. Today shows "Writing: N in review, N ready to publish" while a piece waits on you at Review or Ready.
- Research, at `/research` from the research plugin: the research repositories and their documents.
  A queued copy that carries `hold` is never sent: Publish now is off with its reason until the next render that is queued replaces it. A queued copy that could not be read is not sent either, and the run names it.
  Without the plugin, Publish to and Publish now refuse, an adversarial review of a source is refused, Render is off, and no brief, piece or document is queued for Notion or Drive; each says so.
- Learning, at `/vault/learning`, built in as Vault, off on a new install, and turned on or off in Settings, under Plugins: the vault's books, articles, courses and videos in one list; Kind picks one of them. Off, Notes shows no daily note and no Vault section.
- [Documents](/documents): every document and generated report on disk.
- Notes, at `/notes`, built in, off on a new install, and turned on or off in Settings, under Plugins: the last seven days, with merges, items and, while Vault is on, the daily note and the vault's areas, and quick notes to keep.
- Watches, at `/sdw/watches` from the sdw plugin: the company and product watches.
- Studio, at `/songs/studio` from the Studio plugin: the creative projects and their files.
- Calendar, at `/calendar` from the Calendar plugin: your Google calendars for today, the next 7 days or the next 30.
- Gen-AI lab, at `/lab` from its plugin: the trace projects of the local Phoenix.
- Home, at `/home` from the home plugin: the house tiles, the property Map and the Koi pond.
- Mail has no page of its own: the mail plugin (`sd plugin add <its folder>`) serves Draft email and Run sweep on Tasks, Draft nudge on Decide, and the mail threads on Today. Without it those controls say the plugin is not registered, and Today shows a mail row only when a repository names a mail alias.
- An area's own page, from the plugin that stands for the area: Overview, Tasks, Briefs and Reports, and any view the plugin adds, such as Votes or Phone line. The plugin's `<prefix>.repos` setting names the area's checkouts.
- Skills, at `/skills`, built in, off on a new install, and turned on or off in Settings, under Plugins: the skills the command pack ships (Catalog, Sources, Usage) and the repositories watched for ideas (Watched).
- Metrics, at `/metrics`, built in, off on a new install, and turned on or off in Settings, under Plugins: what the work costs and how fast it is. Settled counts the contributions GitHub merged or closed, per day and per repository. The other four are groups under the readings: Spend, Delivery flow, Review quality, and Cost and attention; each shows up to three headline lines, its tables closed under them. Delivery flow's Lane queue plots each merge's lane time over the last 1, 7 or 30 days, for the repositories you check. Review quality adds the share of blocking rounds that repeated an earlier blocker and of pull requests a person merged, and Save snapshot saves those shares as a local file that names no repository. Cost and attention adds a waste line: what the last 30 days spent on cancelled builds whose own branch did not land and on items cancelled after they were built, with the repeat rounds and the lane retries; a run with no recorded cost reads as unknown. With `dashboard.metrics_bill_split` on (Settings, Dashboard), Spend shows each bill's work, personal and unassigned dollars. Spend and budget ends with Plugins this month: each plugin's model runs, dollars and budget. Set the budgets in Settings, Dashboard, one `mail 10` line per plugin (`dashboard.plugin_budgets`); a plugin at or over its budget starts no further model run until the next month, in UTC. A run that names no plugin is neither counted nor stopped. The budgets stop runs with Metrics off too. Its Areas line shows each area's spend per shipped item.
- Machines, at `/machines`, built in, off on a new install, and turned on or off in Settings, under Plugins: are the machines well? Overview shows the hub over its satellites, with each one's state and its last refresh. This machine holds one machine's lamps by area: disk, services, ports, containers, doctor and AWS. Services lists the outside services you depend on. Sessions lists the Claude sessions here. Off, no page links to it; Jobs and the GitHub plugin's pages keep their readings. Two GitHub plugin pages hold the rest: Repos, at `/github/repos`, has each repository's settings; Checkouts, at `/github/checkouts`, has the worktrees and branches, and its Missing checkouts lists a registered repo no host holds, with its `sd db repo remove` line, withheld while an open item names it, and a checkout a host's last reading cannot confirm.
- Activity, at `/activity`, built in, off on a new install, and turned on or off in Settings, under Plugins: merges, runner work and jobs of the last 24 hours. Off, the Timeline on Today draws none of its lanes, and a registered command's output has no page. A plugin page that reports events adds a lamp and a filter under its own name, and a lane to the Timeline on Today; a hatched one was not read, and the page says why. Its Landed wall draws what landed on each day of the last 53 weeks, a square a day: press a day or step with the two arrow buttons, then Show its items; the Area pick narrows it, and the days fold out as a table. Its Day view draws one day's runs on a time axis, a lane per repository and a bar per build from its start to its end: a bar opens its item, a line marks a run's due time with hatching past it, and the arrow buttons step back up to six days; the runs fold out as a table.
- Jobs, at `/jobs`, built in, off on a new install, and turned on or off in Settings, under Plugins: what runs on a schedule, and what it said. Off, the runs still file reports: Today lists the open ones with Acknowledge, and a failed job with Retry. Reports lists the job reports and alerts, newest first, with Acknowledge. Schedules lists the scheduled jobs with their last 7 days, Run now and Cancel, and the credentials they need; a routine job's Details show its prompt, its stage, Edit routine and the prompts it replaced; Pause routine and Resume routine move the stage, and a paused routine's runs skip. Facets shows what each job states about itself, a row per job: what it owns, its scope, cadence, key result, when it speaks to you, its review date, status, time limit, spend and proof. A dashed box is a gap; press a facet's line to list the jobs where it is open. Cadence draws a lane per brief source with a tick per brief, so a quiet day shows.
- Designs, at `/designs`, built in, off on a new install, and turned on or off in Settings, under Plugins: the drawn pages of your design checkout, with their screenshots, and the products with a brief and no page.
- [Settings](/settings): the `sd.*` keys; under Sidebar the order of each sidebar group's dashboards, with Up and Down (in a sub-menu the default is Overview first, then by name; Today's starts with Needs you and Queue); under Plugins each plugin with its description, Update and Remove, its declared keys, the built-in ones with Turn off or Turn on, and the plugins you can install; the sweeps; and each GitHub owner's policy preset.
- [Personal](/places?realm=personal), under Areas: what no plugin's area claims: its apps and sites, and links that open Tasks, Ideas, Followups, Briefs, Reports and Tickets with Personal picked.
- Plugin pages: a plugin whose manifest names `dashboard.pages` adds its pages under `/<prefix>`, listed in the rail where each page's `Area` says (the Areas group, another group, or under an entry), else under the area its plugin's `area` setting names, else in the Plugins group, and in the command palette. This machine lists one it skipped, with why. A static `.html` it ships, such as a diagram, opens at `/ui/<prefix>/<name>.html` and runs only the pinned diagram scripts. `sd plugin api /api/<prefix>/...` prints a page's read as JSON on the hub, with no browser.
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
Resolve the one that holds it on Jobs, under Reports; `--resolve-actions` closes every open action. Migration 056 (sd:11276) renamed it from the `followup` note kind.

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
- To show the dashboard to someone, run `dashboard/dashboard.sh serve --sample` in the pack's checkout. It serves sample tasks from a temporary folder on a free port, beside a dashboard that runs. Each page says Sample data, a control that would start a job is off, a page that reads this machine is off, and Ctrl-C removes the folder. Under the Sample data line, Run step takes one sample task through a commit, `sd-check`, `sd-review`, `sd-ship prepare` and `sd-ship merge`. The commands are real; the reviewer is a stand-in that runs no model, and GitHub is a folder in the sample. The task keeps a note for each step. A step does not reload the page, so text you type stays; reload to see the change in the rows.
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
- A manifest's `interface` names the pack contract the plugin was written for. A warning means the pack still serves it, so update the plugin when you can. A refusal means its pages stop: update the side the message names.
- A built-in plugin ships in the pack's `plugins/` folder. A new install (`sd_install.py --solo`) starts with every one off; on any other machine each is on until you turn it off. Messages, Slack, Designs, Notes, Briefs, Skills, Vault, Sessions, Metrics, Tickets, Jira, Decide, Machines, Activity, Publishing, Experiments and Jobs are the seventeen so far. Slack has no page: it feeds Messages, with its watch list, its mention names and its digest. Sessions has no page: it is Fix on Tasks, Reports, Today and Jobs, Run and Adopt on Skills, and each other button that starts a Claude session; off, none of them is drawn. Jira has no page: it is the Jira tickets on Tickets, Tracked and Today, their sync, File Jira issue on Tasks and a repository's Jira project on Repos; off, none of them is drawn, nothing asks Jira, and the stored tickets and open Jira alerts stay. Publishing has no page: it is Publish to, Publish now and the Destination filter on Documents and Briefs, and the copies a brief or a writing piece queues; off, none of them is drawn, and a publication that was under way when you turned it off finishes after you turn it on. Experiments has no page: it is the field in a task's Details; off, it is not drawn. In Settings, Plugins lists each under Built in with Turn off or Turn on; `sd plugin remove messages` turns one off and `sd plugin add messages` turns it on again. Off, its pages, their API, its files and its sidebar entry are gone after a restart, `sd reports messages` refuses, and its rows and settings stay. It has no update of its own: it moves with the pack.
- `sd plugin remove <prefix>` drops it and asks before it deletes this machine's settings for it; it keeps the shared database rows, which another machine may read, a key the core reads and a prefix another plugin names.
- A plugin page also declares the commands Activity records for it, its uploads' file types and size limit, and the rows Settings lists for it under Dashboard. It can also add its own Run actions, and links under `/<prefix>/` that open or download something, such as Home's link to Home Assistant. With the plugin gone, its rows leave Settings but keep their values.
- The Writing and Watches pages come from the sdw plugin, under `/sdw`, and Studio from the Studio plugin, under `/songs`: the core holds no copy, so their rail entries open a page only once `sd plugin add` registered it (sd:11262).
- Restart the dashboard after an add, a remove or an update that changed a manifest or Python, the hub's own updates included, whose log line then says `restart pending`: it reads plugins at its start. Text a page reads on each request, such as a list of sources, needs no restart. Machines, under This machine, shows the commit each plugin was read at while that built-in plugin is on.
- Settings, under Plugins, does the same from the page: Install lists each `sd-plugin.json` in a repository checkout, or one folder below it, that is not registered yet, and takes any other folder by its path; each plugin row has Update and Remove, which act on that row's folder, so two plugins that share a prefix stay apart. Install and Update ask first and name every command the plugin may run. Latest is the newest commit of the repository's default branch, whatever branch the checkout is on; when Latest does not read, the question says why and offers the tagged versions. A change shows Restart pending and a Restart dashboard control, which asks first, runs the start check a changed build runs, and reloads the page once the new dashboard answers; when that check fails, the dashboard keeps serving and Restart says why. Save an edited list first: Restart refuses while one is unsaved, as the reload would drop it. A plugin or checkout on a volume that does not answer, such as an ejected disk, is one row that says so; the others and Restart still work.
- A manifest's `description` says in one line what the plugin adds and for whom; Settings and `sd plugin list` show it, or No description.

# Configuration

## Hub and satellites

- A hub refresh publishes the hub-pin tag. The pin now: {live:hub_pin}.
- The hub and each satellite run repo-sync-follow every 5 minutes and move to the pin.
- The hub-pin tag also moves a satellite's plugin checkouts: the follow run fast-forwards each registered one to the commit the tag names, never past it. One that is dirty, detached, on another branch or locked stays, and the job's log names it. A plugin merge alone does not move the tag, so it arrives with the next move of `system` or the pack.
- machine-setup runs nightly at 03:15 local time. It rewrites the prompt files and the CLAUDE.local.md keys. A refresh request runs it now.
- Jev is opt-in: machine-setup runs `jev off` on a machine whose profile `.optional` does not name `jev`, satellites too. Name it there to keep Jev on.
- `~/.claude/CLAUDE.md` is generated: `agent-prompt.sh` writes `system`'s `prompt/shared.md`, then the config repository's `agent-prompt/local.md` overlay. Edit those, not the generated file.
- Hub failover: `sd config get sd.hub_name` names the machine that holds the hub role; `sd db fence` answers only whether this machine holds it, from its own database. A satellite promoted after a hub failure holds it until `machine-setup.sh promote --undo` hands the role back.
- To check: `agent-prompt.sh status`, and each satellite's last follow run on Jobs, under Reports (a failed follow files a report).

## Load and capacity

- Builder cap (`sd.machine_cap`, `sd.repo_cap`): {live:machine_cap}.
- The cap counts the runs that hold a builder. A run at a lane step (enqueued, checking or cleaning) holds no slot: `sd builds list` shows it as `landing`, not `running` (sd:13980).
- Run limit (`sd.run_limit`, off until you set it): at most that many builder runs start in any 24 hours, on all machines together (sd:16528). Builds, their retries, drafts and teammate runs count, from their start; a Fix session does not. At the limit a queued build or a retry waits and starts by itself, auto-pickup queues nothing, a new teammate run is refused, and what runs finishes. The Queue names the limit and when the next start may come. `sd config unset sd.run_limit` lifts it.
- No new builder starts while raw load1 or load5 is above {live:load_cap} (sd:11491). load5 now: {live:load5}.
- Gate slots (`sd gate status`): {live:gate_slots}.
- The usual heavy hitters: gates, builds, and the Docker VM (an end-to-end test database). See Machines, under This machine.
- Auto-pickup queues ready items as builds on its own. `sd builds pickup on|off --reason TEXT` switches it for every repository; bare `sd builds pickup` shows its state and the paused repositories. A repository pause, under Pauses below, holds one repository and leaves this switch as it is.
- Every auto-pickup or pause write needs `--reason TEXT`: on or off without one is refused. The row stores who wrote it and why, and the title of the Queue's Auto-pickup button shows both (sd:12628).
- Auto-pickup turns itself off when the last two of its own build runs, counted since it was turned on, both ended blocked. It notes why on the later one's item; turn it on again on the Queue once you looked at them. A run that reached the lane ends the count; hand-queued builds do not count, nor does a cancelled build or one the claim refused before it started.

# Architecture

## How work flows

- An item starts in planning. Triage makes it ready. A builder takes it in progress. The lane merges it, and it is done.
- An item built in slices lands more than once. A build whose commits only refer to it (`Refs: sd:N`) lands, and the merge makes the item ready again, so auto-pickup may take the next slice. To hold it, park it or make it wait on another item (sd:16349).
- An item that waits on another is blocked. Parked is a status of its own: Park keeps the status it left, and Unpark brings that back. A parked item waits until Unpark, or until Retry when a build parked it; a recurring one waits until its opening day; no build takes either. A due date is a deadline: it holds no build.
- Auto-pickup leaves an item alone after its teammate run ends, until that run's branch lands: a merged lane entry, a merged linked pull request or done. To offer it again without that, move it from In progress to Ready, or press Build (sd:15958, sd:15975).
- An item with a question still waiting on you builds nothing fresh: the Build, auto-pickup and the claim skip it before any worktree. Answer or resolve the question, then Build it (sd:13626).
- A Build queues one build per item, and the claim bundles a repository's queued items. `sd builds build A B C --closed` names a closed bundle: one build takes exactly those items, each built fresh, and no other queued item joins it. It waits its turn like any bundle, and the Queue marks its rows `closed bundle`. The press refuses, writing nothing, when one bundle would not take them all or another open bundle holds one (sd:14119). It builds whole or not at all: when a member cannot build at the claim (a question or a dependency since the press, a cancelled build, a moved item), every build of the press ends blocked and its items are parked until you Build them again. While the lane holds one member, the whole bundle waits and the repository's other queued items still build.
- An item whose title or body names a design, `docs/work/<date>-<slug>/`, adds a new mechanism: that name is the only sign, and nothing sets a mark. It builds alone. Its build reaches no review, and `sd-ship lane enqueue` queues nothing, until the pull request's body or each design.md it names holds a failure table (sd:15879).
- Before a design's first build, a fresh read-only agent reads its `design.md` once and notes what it would still ask, at most three questions, all at once. With a question, the item is ready again and waits; answer it, then Build it, and the builder reads your answer. Each other item that names the design waits on the same question, and its builder reads the same answer (sd:16479). With none, the build goes on. A later build of the same design asks nothing (sd:16453).
- State what an item must do after `Done when:`, `Check:` or `Acceptance criteria:` in its text, or under `## Acceptance criteria` in its design. The review reads that list: a point the code plainly misses blocks the build that finishes the item, and is advisory on a slice unless it loses data or leaks a secret. A decision note's `Waive:` line drops a point (sd:16533).
- An item closed without a build is done, with the reason in a note.

![An item's life: planning, ready, in progress, the lane, done; blocked and parked wait](/ui/help/work-lifecycle.svg)

# Tips and tricks

## Queue states

- The Queue on [Today](/today) shows each item once, in the box of its current state: a build, lane entry or PR wait before parked, suggested and advisory. A lane entry stopped prepared, waiting on a person's review, counts in review.
- The boxes, and the tally above them, read as work moves, left to right: parked first, as set aside before any step, then from suggested to merging, then blocked and advisory; the tally is the sum of the lit boxes over the repos listed, and an off filter's count is what its press would list; hover a label for its line:
  - `prk` Parked: set aside by hand or by the nightly prune.
  - `sug` Suggested: ready, due or planned, with no build yet.
  - `wrk` Working: a build queued for a builder slot, a live session or a lane gate.
  - `bld` Building: a builder is writing the code now.
  - `nxt` Next: built and lead-reviewed, queued in the lane, waiting its turn.
  - `rev` Review: the lane's merge review and gate run on the pull request.
  - `mrg` Merging: the lane runner claimed it and is merging it into main.
  - `blk` Blocked: a failed build or review, or a wait on another item.
  - `adv` Advisory: a review advisory filed for a later fix.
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
  - Parked: the item is set aside, by hand or by the nightly prune. The Parked filter lists these rows, but not the watch items of watched repositories, which only Tasks' Parked lists.
- Each move:
  - Suggested to Working: Build on the row, `sd builds build N`, or auto-pickup queues its build.
  - Working to Building: the dispatcher claims the build once a builder slot is free and the load is under the limit.
  - Building to Next: the builder reports, the review passes, and the item is enqueued in the lane.
  - Next to Merging: the lane runner claims the first entry. The arrows and Top change the order; Hold skips an entry until Release. The lane holds an entry itself after repeated hub faults, and it waits for Release too.
  - Merging to merged: the gate and the review pass, and the lane merges. The item is done and leaves the boxes and the Queue; the count landed today is on Running now.
  - Merging to Review: where merges are by hand (`runner_merge` is `manual`), the lane stops after its gate and review, and the entry waits prepared. A build in a repository with no lane waits in Review too, until you mark its draft pull request ready.
  - Review to merged: Approve queues the entry again with the merge granted, and the lane merges it at its turn.
  - Building to done or back to Suggested, with no commit: a builder that finds nothing to change reports the reason, and the item is done with it. One that needs your answer leaves its question, and the item is ready again once you answer (sd:16345).
  - Building or Merging to Blocked: the build fails, a review ends past the round cap, or the gate fails.
  - Blocked to Working: Retry queues the build or the entry again; Send to builder adds your finding to a blocked build, and Fix sends the lane's finding to its builder. Cancel ends it instead.
  - Advisory to Working: Build, as on a suggested row.
  - Parked to Suggested: Unpark brings back the status the item left, so a ready one is suggested again. Park sets an item aside; a parked item's blocked build or lane entry folds into its Parked row, which keeps the reason and the Retry.

## Status of the fixes

- A session reports each item by its state. See it yourself on [Today](/today) (the Queue's lane rows and builds), Activity (while its built-in plugin is on) and Decide, at `/decide`.
- The states, in order: queued, building, reviewing, fixing round N, blocked (round cap: the lead rules each blocker), lane pending, running, then merged or failed.
- A lane item takes about 25 to 35 minutes. It takes longer while the load is above the limit below.
- No new build starts for a repository while its lane holds more than 6 pending entries; an urgent item still starts. The item's note says so.

## Pauses and exemptions

- Pause one repository's builds with Pause builds on its Queue row, or `sd builds pickup off --belongs-to PATH --reason TEXT` (sd:11820). Its queued builds wait unclaimed and auto-pickup skips its ready items; Resume builds, or `sd builds pickup on --belongs-to PATH --reason TEXT`, claims them. Resume builds says on hover who paused the repository, since when and why.
- `sd builds pickup off --reason TEXT`, the global switch under Load and capacity, stops auto-pickup queuing ready items in every repository; builds already queued still start. `sd builds pickup on --reason TEXT` turns auto-pickup back on.
- Emergency stop: Stop all builds on the Queue, or `sd builds pickup stop --reason TEXT`, holds every queued build, draft, lane entry, retry and new teammate or Fix builder, in every repository on every machine (sd:16451). The button asks what happens to what runs:
  - Finish ongoing work, the first choice and the command's default: each run finishes. The Queue and the command list it, with the command that ends it where one can; stop a teammate's builder in its lead's session before you run its command, which only releases the run.
  - Stop everything now, or `sd builds pickup stop --now --reason TEXT`: each running build, draft and lane check also ends, on every machine, within minutes (sd:16550). Commits, branches and worktrees stay, a stopped lane entry keeps its place, and a merge that began finishes. Resume starts the ended builds again on their own branches, with no lost run or review round counted; cancel a build you want gone. A teammate's builder and a live session are listed with where to stop each, never ended. You can choose it after Finish ongoing work too.
  - A session that already runs, and a merge it starts by hand with `sd-ship`, are not held. Resume all builds, or `sd builds pickup resume --reason TEXT`, lifts it; auto-pickup and each repository's own pause stay as they were.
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
- Record what an item waits on: `sd task edit ID --blocked-by M`, repeated for several, sets the set and replaces the old one; `--clear-blocked-by` drops it (pack sd:9570). A done item, the item itself, a missing item or a cycle among open items is refused. No build takes the item while one it names is not done: the press refuses, auto-pickup skips it, and a queued build whose dependency reopened ends blocked at its start. A done writes nothing; the next auto-pickup tick takes a ready item. When the done item is of another repository, the build starts only after that repository's checkout on this machine holds its merge; until then the item's note names the commit it waits for. A written design waits so too, and with it the code that waits on that design (sd:16344). `sd task show` prints `waits on:`; the item's Details list it and its Queues row says `waits on sd:M`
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
- Observe jobs and builds: Jobs → Schedules, `sd jobs list`, `sd builds list`, `sd builds get ID [ID ...]`
- Wait until builds end: `sd builds watch [ID ...] [--item N ...] [--timeout MIN] [--until merged]`; prints a line per state change, then one JSON line `{ok, builds: [{id, item, state, worktree, report}]}` once each has left queued, claimed, running and in_session; `--item` follows the item's newest build, a teammate or design run too; `--until merged` also waits out a done build's lane entry and is `ok` only when each merged, and ends at once, exit 1, on an entry the lane circuit breaker holds, though another build still runs; exit 1 at the timeout (default 240 minutes, `code: timeout`) or when the database does not answer (`code: hub_unavailable`) (sd:11279)
- Inspect launchd services: Machines → This machine, or `sd services list`
- Start, stop or restart an eligible user service: Machines → This machine, or `sd services start/stop/restart LABEL`
- See weekly numbers, cost and providers: Metrics, while its built-in plugin is on
- Request a supported retry or stop: Jobs → Schedules (Run now, Cancel), `sd jobs retry NAME`, `sd jobs cancel NAME`
- Start a build: the one verb (sd:9063): `sd builds build ID [ID ...]`; a planning item is set ready first; an item whose bundle ended blocked or cancelled is retried, worktree kept; one whose lane entry failed is Fix, the lane's reason its finding; `--finding TEXT` is Send to builder, on a fresh build too, and sets an in_progress item no build holds ready in the same write (sd:12051), refused where it would start a design run; one refusal refuses the selection
- Take one item out of an ended bundle, lead included (pack sd:9709): `sd builds build ID --drop`, on the host that built it: the kept items' commits are cherry-picked onto a fresh branch and worktree from the base under a kept lead, the item builds alone, and its old commits and files stay in the old branch and worktree; a commit that cites both sides, or one that cites no item, refuses the drop; a bundle whose lane entry failed drops too, and its entry is handed back as Fix does (sd:12294), one a done lead's close cancelled too; it keeps the members Fix would send back, and a member set aside whose question waits stays parked
- At the round cap, the members the cap does not name leave the bundle in one drop and each builds alone (sd:15113): the dispatch tick drops them once the reap releases the run; the capped members build on a new lead, whose run asks the round-cap question again past its review. An item whose last 3 rounds in this build each left a blocker in one file only its commits touch leaves instead, alone, parked on a design question; the others build on with no question (sd:16342). A refused split leaves the question for the whole bundle, its reason noted on the lead
- Run one build-dispatch tick: reap, lane watch, claim, spawn: `sd builds dispatch`; the hub's job runs it, or `sd_install.py --jobs on`'s
- Supervise one build run, or list the live sessions: `sd builds dispatch --supervise RUN`, `sd builds dispatch --sessions`
- Cancel a queued build or a running build: `sd builds cancel ID`; a queued or running build's items are parked, so auto-pickup skips them until Unpark (sd:9222); a running build's answer names the pending request in `cancel_requested`, and a repeat refuses until the run stops (pack sd:9375); a blocked row's cancel parks nothing; a queued lead takes its queued members with it, and the answer lists each member's row under `members` (pack sd:9266); a blocked lead takes its blocked members with it the same way, none left out of the bundle, so its branch still enqueues (sd:11049); a member cancelled on its own leaves its bundle, and once the bundle ran, its next run holds the branch before a builder starts if the branch carries earlier work, as after a subset Retry (pack sd:9709); a lane entry on the bundle's branch drops a citation of it and lists it under `## Left open`, and refuses it as the entry's item, an `--item` or a retried saved close (`member_cancelled_alone`); the run checks again before prepare and before the merge, and fails the entry with that code; `sd-ship merge` enforces it right before it publishes, on every path

Capture defaults to Task. Followup, Comment, Question, Decision and Proposal
require a Related item; the short inline CLI hint follows that selection.
`sd task note` defaults to Comment and accepts all five note kinds through
`--kind`. Use `--kind action` for work still owed that should appear in Today.

A capture typed on an area's page (a plugin page that stands for an area, such as Home), or on a page under one, with no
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

## Contributions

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

# Troubleshooting

## Why an item went back

- The lane's catch-up merge of main voids a ruling made on the old head: the lead rules again.
- A merged change to the review tool, or a change to CLAUDE.local.md, voids a review: the item is reviewed again.
- A lane prepare that meets a conflict with main returns the build to its builder once, the conflicting files named. A second conflict fails the entry, and so does the first one on a branch no build made: then use Fix or Retry.

## What blocks a review, what is advisory

- This repository's threat model, read now from CLAUDE.local.md: {live:threat_model}
- Data loss or a leaked secret always blocks.
- A fix covers the blocker reported, not its whole class. A build counts an item's blocking rounds over all its runs and lane passes. Round 3 is the ruling round: the builder fixes a data-loss, secret-leak or normal-path blocker once and files the rest. Past round 3 the build ships: a blocker whose review trigger names no data-loss, secret-leak or trust-boundary path is filed as a follow-up item; any other, or one with no trigger, runs no fix round, asks the lead to rule it FIX, REJECT or FILE, and Retry waits for the answer. Decisions takes the answer in its box, one line per blocker (`1: fix - <reason>`); the next run's builder must copy it exactly. A fresh Build of the item, not its Retry, gives its builder an answer no run carried out yet as standing rulings.
- From an item's 6th lane entry, the lane's circuit breaker adds each new entry held, with a note on the item, and `lane watch` and `sd builds watch` end on it. Run `sd-ship lane release N` to run that one entry, or split the item; a release puts the build run back on the entry, so its merge gets the auto-pickup health check; a split that reuses its branch cancels it first (`sd-ship lane cancel N`). Queue shows such an entry as tripped, counted with the blocked ones; Today's Needs you lists it with Release, and Metrics counts its hold apart from lane wait.
- A released entry's lane review splits the item from that round on: a blocker on a file an earlier review of the item also blocked becomes a "Review follow-up" item, and the rest lands. It still blocks when it can lose data, leak a secret or cross a trust boundary, or when any blocker cites a file no earlier review blocked (sd:15444).
- `sd-ship` runs at most 8 automatic review passes on a branch; the next needs `--additional-review-for`. A branch whose review began before the cap of 8 keeps the cap of 15 it began under, so its 16th pass needs the request. `--restart-review REASON` starts the review again when a reviewed head is no ancestor of the branch, as after an amend; the passes it sets aside still count toward the cap.
- The answer is one line per blocker, `N: fix|file|reject - reason`, and nothing else. Any other form or a partial answer is refused, with an example, and the question stays open. An answer saved in another form before this rule rules nothing: the next Retry blocks before it builds, and the question is open here again and says why.
- An advisory gets a one-line note, a filed item (`--ref advisory:<date>:<slug>`), or the Sunday advisory sweep. The Queue on [Today](/today) has a Show advisories toggle.
- The Queue's External filter, off by default, shows the suggested, parked and advisory items whose ref names a Jira or GitHub issue (`jira:KEY-N`, `github:owner/repo#N`), whatever those filters say; its count is those rows, and a press on the count shows them alone. Each such row, and its Details, says who filed the issue and who owns it, `unknown` when the last sync did not say.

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
A task whose merged pull request the sync has not stored yet keeps its issue open: a `skipped:` line names the pull
request, and the pass after the next sync closes the issue. If the line stays, run `sd shadow sync --since` with a time before the merge.
A merge older than 90 days holds nothing back.
A failed comment or close prints `not done, retried next run`, fails a `--strict` run and records nothing closed.
`--max-requests` and `--max-seconds` bound the pass too, with its own full amount, as for each tracker. A pass that
spends them finishes the issue it is on, the first one at least, prints `not done, retried next run`, and the next run goes on with the rest.
Each pass starts at a random issue, so one that fails each time does not hold up the others.
A recovery run makes no pass. Its lines start `shadow sync[issue loop]:`; a pass with nothing to do prints none.

Two refusals print one `sd:` line on stderr and collect nothing more.
Exit 3 means a satellite ran the verb; run it on the hub.
Exit 4 means another shadow sync holds the lock; retry when it finishes.

The dashboard launcher uses the command pack's installed library in an isolated
interpreter. The health check verifies schema, loaded process identity and hashes of the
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
- Decide, at `/decide`: the questions that wait on you.
- Watched repositories: a weekly run of `sd skill intake --review-watched` files one question per changed repository on its watch item, adopt, watch or untrack; its pin moves after the question. The run exits non-zero, and names the repository and why, when a step fails, a watch is lost (its pin left the branch) or a pin write is refused.
- Skill study: a run of `sd skill intake --study` reads one watched repository in depth, never-studied first, then the one studied longest ago that changed, and files one question of adoption ideas on its watch item, starting `Studied at`; it moves no pin. Decisions lists that question, and the weekly watch review's, while the watch item stays parked.
- Jobs, while its built-in plugin is on: the job reports and alerts, and the schedules.
- How the pack is installed, what it writes, and its commands: [Installation](https://platypeeps.github.io/sd-workflow/installation.html).
- Local models, security, modes, defaults, standing authorization and overrides: [Configuration](https://platypeeps.github.io/sd-workflow/configuration.html).
- Reviewer roles and the provider registry: [Providers](https://platypeeps.github.io/sd-workflow/providers.html).
- The lane and gates, reviews, parallel work and shared repositories: [Current architecture](https://platypeeps.github.io/sd-workflow/current-architecture.html).
- Task commands in detail, and contribution records: [Tasks and contributions](https://platypeeps.github.io/sd-workflow/tasks.html).
