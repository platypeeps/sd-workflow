---
title: Built-in plugins, a Starter set for a new install, and the operator's own parts out of the core
created: 2026-12-26
item: sd:15816
---

# Design: built-in-plugins

This page plans pack sd:15816. It holds no code.
The operator ruled the shape on 2026-12-25: built-in plugins with on and off in Settings, Plugins.
A new install gets a Starter set: Today, Tasks, Documents, Settings and Help. The operator's own machines keep every part.
The parts that fit one operator leave the core: the association area by name, Jira, Notion and Drive publishing, Obsidian notes, and herdr sessions.
A switch that only hides a page was refused. A part that is off runs no code and no job.
The record raised thirteen questions. All are ruled, one by the operator and twelve by the lead. The rulings are in one table at the end.

## Problem

The core serves every page to every install, and it names one operator's tools.

| What main holds on 2026-12-26 | Figure |
| --- | --- |
| Page modules in `dashboard/sd_dashboard/v2/pages/` | 20, all registered on every install |
| Pages the Starter set names | 5 |
| Sidebar entries the core names for plugin pages it does not ship (Writing, Research, Watches, Studio) | 4, each drawn as not built |
| Files and lines that name the association area | 38 files, 168 lines |
| Files and lines that name Jira | 49 files, 468 lines |
| Files and lines that name Notion | 20 files, 121 lines |
| Files and lines that name Drive | 38 files, 138 lines |
| Files and lines that name Obsidian | 20 files, 62 lines |
| Files and lines that name herdr | 17 files, 141 lines |
| Entries in `tests/test_operator_neutral.py` that allow the writing plugin's kinds in the core | 17 |

The counts are `grep -rIiE` over `dashboard/sd_dashboard`, `lib` and `bin`: lines where the name starts a word.
The survey on the item counted a preview branch, so its figures differ. Drive there also matched `driver`.

The code already has most of what the ruling needs.

- A plugin is a folder with a manifest, registered in the machine config's `plugins` list (`source:lib/sd_pack/sd_main_plugin.py::registry`).
- The dashboard loads each registered plugin's pages once, at its start, and skips a bad one alone (`source:dashboard/sd_dashboard/v2/plugins.py::load`).
- A page that is not loaded has no route, no API, no badge read, no setting row and no Run action. Each of those is built from the loaded pages.
- Settings, Plugins installs, removes and restarts (`source:dashboard/sd_dashboard/settings_screen.py::request_plugins`).
- Its Install list reads manifests from checkouts (`source:dashboard/sd_dashboard/settings_screen.py::available`).
- A plugin page whose name the sidebar already lists keeps that entry's group, icon and key (`dashboard/sd_dashboard/v2/static/shell.js`, `GROUPS`).
- An area plugin names its own repositories in its `repos` key (`docs/plugins.md`).
- `sd_install.py --solo` is the one command of a new install (`source:bin/sd_install_machine.py::solo_mode`).

Nothing ships a plugin inside the pack, and nothing turns a core page off.

## Terms

| Term | Meaning |
| --- | --- |
| Part | One page, verb group or library module that this page gives one class: core, built-in or external. |
| Core | What every install runs. It has no switch. |
| Built-in plugin | A plugin folder that ships in the pack, under `plugins/<prefix>/`. It is on or off per machine. |
| External plugin | A plugin in a plugin repository. The operator installs it, as today. |
| Starter | The state of a new install: the core alone, every built-in off. |
| Full | The state of every machine that exists today: every built-in on. |

## Approach

A built-in plugin is an ordinary plugin. Only its place and its switch differ.
Each optional page moves from `v2/pages/` into `plugins/<prefix>/` with its HTML and its own scripts.
The same loader reads it, under the same rules.

Rejected: a field on `Page` that names a switch, with the page left in `v2/pages/`. It needs a second on and off path beside the registry.
Its import still runs for a page that is off. The preview switch of pack sd:15925 uses that shape for unfinished work, which is another job.

Rejected: a mode setting, `starter` or `full`. It cannot say which single part is off.

### What differs from an installed plugin

| Subject | Installed plugin | Built-in plugin |
| --- | --- | --- |
| Root | A checkout the operator registered | `plugins/<prefix>/` of the pack that runs |
| Manifest | `sd-plugin.json` | The same file and keys. No new key. The prefix is the folder's name. |
| Registry | Its root is in `plugins` | No entry. `registry` adds each shipped built-in that is not named off, after the installed roots. |
| Turn on | `sd plugin add ROOT`, or Install | The same verb and control, by name: `sd plugin add NAME`. It takes the prefix out of the off list. |
| Turn off | `sd plugin remove`, or Remove | The same verb and control. It puts the prefix in the off list. |
| Update | `sd plugin update` moves its checkout | It moves with the pack. A plain update skips it. A named one refuses. |
| Loader checks | All of `_problem` and `_undeclarable` | All of them. A built-in passes as a stranger's plugin does. |
| Prefix | Any free one | An installed plugin that already holds it keeps it. The built-in then lists as not installable. |
| Version | Its checkout's head | The pack's head. A worktree's dashboard loads its own built-ins. |
| Listing | A row of `sd plugin list` | The same row with one word, built-in, and a `builtin` field in the JSON. Settings reads it for its Built in group. |

`registry` resolves a built-in's root from its own file's place, not from a stored path.
So a preview, a worktree and the serving checkout each load the built-ins of their own commit.

One loader rule widens for every plugin: an API or a badge read at `/api/<prefix>` itself is the plugin's, as `/api/<prefix>/...` is.
Most core pages read `/api/<name>`. Without this, each moved page renames its main read for no gain.
A page whose address or API sits under another name moves to its prefix. The old address answers 404. No redirect.

### On and off

On and off live in the registry file, the machine config that holds `plugins`.
One field joins it: `plugins_off`, a list of built-in prefixes. It is written by `write_config`, under `config_lock`, as `plugins` is.
A missing field names nothing. So every built-in is on.

This is one new field in a file that exists. It adds no file, no table and no setting row. Ruling 4 chose it.

Rejected: a setting row in the database. Each reader of the registry would need a database read, and a hub that is down would make the answer unknown.
Fifteen call sites read `registry`: thirteen in `lib/sd_pack`, the installer and Settings. With a field, twelve do not change.
The two that write the list back, `add` and `dropped`, take the stored list and not the built-ins. `plugin_update` leaves built-ins out.

A failed read of the machine config is unknown. `machine_config` raises `ConfigError`. No reader turns that into all on or all off.

What off turns off:

| Surface | When the part is off | Why it holds |
| --- | --- | --- |
| Page address | 404 | `v2.PAGES` holds loaded pages only |
| API, raw and upload routes | 404 | `v2.api`, `v2.action`, `v2.raw` and `v2.upload` walk loaded pages |
| Routes in the server's own table | 404 | The slice moves each of the part's routes out of `ROUTES` into the page |
| Sidebar entry, palette line, `g` key | Not drawn | New rule in `shell.js`: an entry with no address is left out. Today it draws as not built. |
| Sidebar badge | Not read | `Badges` walks loaded pages |
| Import | The module is not imported | `collect` reads the folders of loaded plugins alone |
| Setting rows | Not listed in Settings. The values stay in the database. | The rows move from `setting_rows.py` to the page's `settings` |
| Run actions | Refused as unknown | `v2.run_actions` reads loaded pages |
| A verb of the part | Refuses with one line that names the part and Settings, exit 2. It writes nothing. | One check beside `registry` |
| Scheduled job | The pack schedules none for a part. A machine's own job that runs the part's verb fails each run, in sight, until the job goes or the part is on. | The verb's refusal |
| Skills, agents, commands of the part | Pruned on the next `sd_install.py --user` | `plugin_payload` reads `registry` |
| A core page's link to the part | Not drawn | The page asks `SHELL_PAGES` first |
| Hooks | None of these parts owns one. The pack's hooks are the installer's own table, and stay core. | `HOOK_SPECS` in `bin/sd_install.py` names no part |

The dashboard reads plugins at its start. A change shows after one restart, and Settings names what waits, as for any plugin.

A library module of a part stays importable. Off means no entry point reaches it.
A module that `docs/plugins.md` lists for plugins to import stays in `sd_dashboard`. It does not move into a built-in.

### Starter and Full

Neither needs a list or a flag.

- Starter is the core. The five pages of the ruling stay in `v2/pages/`, with Personal's place page: Personal is always there (ruling 2).
- Full is a machine config with no `plugins_off`.
- A new install is Starter because `--solo` writes `plugins_off` with every prefix that `plugins/` holds at that commit.

The pack enumerates `plugins/` from disk. A written list would repeat the folder names and go stale.

### Existing installs and new installs

One fact decides: whether `--solo` finds a workflow database when it starts.

| Machine | What it has | What happens | Result |
| --- | --- | --- | --- |
| The operator's hub and satellites | A database, or a hub to reach | Nothing is written. No step by hand. | Full |
| A new install, `sd_install.py --solo` with no database | Nothing | `--solo` writes `plugins_off`, then makes the database | Starter |
| A second `--solo` run | A database | Nothing is written | As it was |
| An install by `--user` and `sd db init`, with no `--solo` | No field | Nothing is written | Full |
| A machine rebuilt from its config backup | Its old machine config | The field comes back with `plugins` | As it was |

`--solo` writes the field before it makes the database. A run that stops between the two starts again as a new install.

When a later slice moves a part, an existing machine has no entry for it, so the part stays on.
A Starter machine had that part as a core page until then, so it stays on there too. Nothing a machine had goes away.

### Inventory: pages

Each row is one page module of main. The files are under `dashboard/sd_dashboard/`. Callers were read with grep over `dashboard/sd_dashboard`, `lib` and `bin`.

| Page, by what it does | Where it lives | Who calls it | Data it owns | Class |
| --- | --- | --- | --- | --- |
| Today: what wants the operator now | `v2/pages/today.py`, `now_screen.py`, `queue_screen.py` | The sidebar, `/`, two table routes | None. It reads items, lane rows and reports. | Core |
| Tasks: the work items | `v2/pages/tasks.py`, `tasks_screen.py` | The sidebar, six table routes, the item page | Items and notes | Core |
| Documents: a repository's documents | `v2/pages/documents.py`, `documents_screen.py` | The sidebar, Files | `documents.conf` pins | Core |
| Settings | `v2/pages/settings.py`, `settings_screen.py` | The sidebar | Setting rows, the registry | Core |
| Help | `v2/pages/help.py`, `v2/help.md` | The sidebar | None | Core |
| Places: Personal's page, and a realm's | `v2/pages/place.py`, `places.py`, `place_tiles.py` | The sidebar's Areas group; 19 modules import `places` for the area rule | `dashboard.realms`, tile runs | Core |
| Messages: what the watchers flagged | `v2/pages/messages.py`, `lib/sd_db/messages.py` | The sidebar, `sd reports messages add` | Message rows, 2 setting rows | Built-in |
| Designs: the design products | `v2/pages/designs.py`, `designs.py` | The sidebar, `server.py` for design files, `studio.py` | View state | Built-in |
| Notes: what happened each day | `v2/pages/notes.py`, `notes_screen.py` | The sidebar, `run_actions.py` | None. It reads merges, decisions and the vault. | Built-in |
| Briefs, and the cadence strip | `v2/pages/briefs.py`, `cadence.py`, `briefs_screen.py` | The sidebar, Today's line, the place pages | Routine brief rows, read marks | Built-in |
| Decide: questions and scoring | `v2/pages/decide.py`, `decisions.py`, `review_screen.py` | The sidebar, a live badge, `shell.js` | Decision notes, review labels | Built-in |
| Skills: the skill catalogue and intake | `v2/pages/intake.py`, `skills_screen.py`, `skill_intake.py` | The sidebar, one table route | Skill rows | Built-in |
| Tickets: issues from each tracker | `v2/pages/issues.py`, `issues.py`, `issue_filing.py` | The sidebar, a plugin's `issues` rows | Shadow rows | Built-in |
| Learning: books and videos | `v2/pages/learning.py`, `learning_screen.py`. It serves Documents' file. | Files | None. It reads the writing plugin's rows. | Built-in, by pack sd:15850 |
| Activity: runs, builds and jobs | `v2/pages/activity.py`, `activity_screen.py` | The sidebar, two table routes | Execution rows | Built-in |
| Reports: job reports | `v2/pages/reports.py`, `reports_screen.py` | Under Activity, one table route | Report items | Built-in |
| Metrics: cost and flow | `v2/pages/metrics.py`, `metrics_screen.py` | The sidebar, two table routes | 1 setting row | Built-in |
| Health: machines and services | `v2/pages/health.py`, `health_screen.py` | The sidebar, one table route | None | Built-in |
| Management: repositories and satellites | `v2/pages/management.py`, `management_screen.py` | The sidebar, four table routes | Repository rows | Built-in |

That is 20 modules: 6 core, and 14 in 13 built-ins. Brief Cadence is `cadence.py`, a second module of Briefs.
The last five pages are the Fleet group as main holds it.
Pack sd:15977 is built and not landed. After it the group is four entries: Activity, Jobs, Machines and Metrics.
Health and Management are gone: Machines holds their views. Reports and the cadence strip are views of Jobs. Briefs sits under Today.
So the 13 page built-ins become 12 once it lands: Reports, Health and Management give way to Jobs and Machines.

### Inventory: the operator's own parts

| Part | Where it lives | Who calls it | Data it owns | Class |
| --- | --- | --- | --- | --- |
| The association area, by name | `places.FOLDER`, `places.AREAS`, `places.RESERVED`, the votes read and write in `places.py`; `source:lib/sd_db/workflow.py::AREAS`; `source:dashboard/sd_dashboard/metrics_screen.py::HOME_AREAS`; three keys of `source:lib/sd_pack/sd_main_base.py::CORE_SETTINGS`; the area pick in `task-details.js`; one scope in `chat.py`; `lib/sd_db/votes.py` and `lib/sd_pack/sd_votes.py` | Tasks, Today's queue, Metrics and chat pass the area's checkout to `realm_of` | The `vote` table, the `area` field of items | External: the area's own plugin, which exists |
| Jira | `lib/sd_db/shadow_jira.py` (763 lines), `jira_moves.py` (347), branches of `shadow_sync.py` (1458) and `issue_filing.py` (1050), `sd.jira_recent_days`, the `jira-project` repository setting | `sd shadow sync`, the lane's ticket moves, the priority sweep, Tickets, `sd status` | Shadow rows of that tracker, issue links on items | Built-in tracker, after pack sd:15845 |
| Notion and Drive publishing | `publishing.py` (782), `publish_drain.py` (415), `lib/sd_db/publication.py` (564), `publication_journal.py`, `publication_render.py`, `source:lib/sd_db/channels.py::CHANNELS`, the two `sd.notion_*` folder keys of `source:lib/sd_pack/sd_lib.py::FLEET_KEYS` | Documents and Briefs (Publish now), `sd_writing.py`, the backup of the journal | Publication claims and the journal, `repo.channels` values | Built-in publish targets |
| Obsidian notes | The daily-note read in `notes_screen.py`, `lib/sd_db/config.py::obsidian_vault`, `lib/sd_db/sources/vault.py`, the `obsidian://` scheme in `markup.py` | Notes, routine briefs' links | None. It reads the vault's files. | In the Notes built-in. The rest is pack sd:15850's. |
| herdr sessions | `fix_session.py` (544), `active_sessions.py` (496), `v2.herdr`, five Run actions of `source:dashboard/sd_dashboard/run_actions.py::ACTIONS`, `commands.js`; `source:dashboard/sd_dashboard/fix_session.py::HERDR` names a wrapper in the companion repository | Fix on Tasks, Reports and Today; Working now; Start next | Launch notes on items | Built-in |

### Inventory: what the survey missed

| Part | Where it lives | Who calls it | Class |
| --- | --- | --- | --- |
| The writing plugin's kinds, named in the core | `notes_screen.QUICK_KIND`, `learning_screen.py`, the Topics read of `briefs_screen.py`, the idea, watch, topic, tip and learning Run actions | Notes, Learning, Briefs, `/api/actions/run` | External: the actions become that plugin's `Page.actions` |
| Four sidebar entries for plugin pages | `GROUPS` in `shell.js` | Every page | Core. They stay as slots, and an entry with no address is left out. |
| The studio screen | `studio.py` (671 lines). Its actions join the core's `ACTIONS` at import. | `server.py`, `run_actions.py`, `routes.py` | External: the studio plugin |
| The Home area's id | The same lines as the association's: `places.AREAS`, `places.RESERVED`, `workflow.AREAS`, `HOME_AREAS`, two keys of `CORE_SETTINGS` | The same callers | External: the home plugin, which exists. It leaves in slice 6 (ruling 12). |
| The mail sweeps' settings | `realm_sweep.py`, eight `sweep.*` rows | Settings | External: the mail plugin |
| The slides helper | `research_slides.py` | `publish_drain.py`, `realm_sweep.py` | External: the research plugin |
| The experiments projection | `lib/sd_db/projection.py` (704 lines), the two `sd.notion_experiment*` keys | Tasks, `sd status`, `sd-ship` | Built-in, off. It writes to a team's tables, so it is a team feature. |
| The digest's name | `DIGEST` in `v2/pages/messages.py` | Messages | Pack sd:15850 |
| The tailnet transport | `lib/sd_db/tailnet.py`, `hub.py`, `serve.py` | Every hub and satellite call | Core. It is how machines talk. |
| Review providers | `providers.yaml`, `lib/sd_pack/sd_registry.py` | `sd-review` | Core. The provider registry already switches each one. |
| The forge class | `source:lib/sd_db/forge.py::PROVIDERS` | Tickets, the lane | Core |

Totals on main: 17 parts become built-in: 13 pages, and Jira, publishing, sessions and the projection. Six become external.
Nine stay core: six pages, the transport, the review providers and the forge class. The four sidebar slots are part of the shell.

### Related items

**Pack sd:15850, Slack and the vault as plugins.** It starts when slice 1 is on main, as it edits inside two built-ins.
This page moves the Messages and Notes pages whole. Pack sd:15850 then splits their sources out.
For Messages that is the Slack rows, the digest's name and the watcher lists.
For the vault it is the vault root, `sources/vault.py`, the daily-note read, the link scheme and Learning's lists.

**Pack sd:15848, a versioned plugin interface.** No slice here needs it. A built-in moves with the pack, so its interface cannot drift.
The external moves do need a stable interface, since two repositories then meet at two commits.
They are last in the order for that reason. If pack sd:15848 lands first, each external slice names its interface version.

**Pack sd:15849, sample data and an install with no clone.** Starter is the state that item starts from.
Built-ins ship in the pack, so an install with no clone still offers each one in Settings.
Sample data fills Today and Tasks alone, as no other page is on. The two items share no file but `bin/sd_install_machine.py`.

**Pack sd:15845, one provider table.** It lands before the Tickets and Jira slices.
Jira becomes a second class beside the one in `PROVIDERS`, loaded when its built-in is on.
The dashboard's own table folded into that class first (`source:lib/sd_db/forge.py::GitHub`), so a tracker has one home.

**The measured first run, pack sd:15790.** The decision of 2026-12-25 pairs a 15 minute first run with the Starter set.
Slice 2 is what that run measures: `--solo`, then a dashboard with five pages and Personal.
The measure itself, a fresh machine and a clock, stays with pack sd:15790.

### Deletions

Each slice deletes what it replaces, in the same pull request.

| When | What goes |
| --- | --- |
| Slice 1 | The not-built toast and `data-unbuilt` in `shell.js`. Two rows of `setting_rows.py` and their two checks in `settings_screen.py`. Messages' line in `v2/help.md`'s core list. |
| Each page slice | The module in `v2/pages/`, the HTML beside it, its scripts in `v2/static/`, its routes in `ROUTES`, its setting rows in the core lists. |
| The association slice | `places.FOLDER`, the area's id in `places.AREAS`, `RESERVED`, `workflow.AREAS` and `HOME_AREAS`, the three keys in `CORE_SETTINGS`, `/api/<area>/votes` and its write, the area in `task-details.js` and in `sd_work.py`'s help, the allowed entry for `sd_main_base.py` in `tests/test_operator_neutral.py`. `workflow.AREAS` keeps its name, as plugins import it. `sd votes` stays as a generic core verb (sd:16355). |
| The writing-kinds slice | Thirteen Run actions from `ACTIONS`, `QUICK_KIND`, and the 17 allowed entries of `tests/test_operator_neutral.py`. |
| The publishing slice | The Publish to controls and the publish-now routes of Documents and Briefs. The four `sd.notion_*` keys stay in `CORE_CONFIG` under their names (ruling 13). |
| The Jira slice | The `jira-project` branch of the repository-setting route, and the Jira branches of `shadow_sync.py` and `issue_filing.py`. `sd.jira_recent_days` stays in `CORE_CONFIG` (ruling 13). |
| The end | `docs/dashboard-tour.md` and `v2/help.md` lose each moved page from their core lists. `docs/plugins.md` gains one section, Built-in plugins. |

The `vote` table and each setting row's value stay. No slice drops a table or deletes a row.

## Non-goals

- No second user and no roles. On and off is per machine, for one operator.
- No plugin marketplace, no remote catalogue. Built-ins come with the pack. Others come from a repository the operator names.
- No redirect from an address that moved.
- No new manifest key, and no `jobs` or `hooks` key. The pack schedules no job for a part.
- No switch for a core page. Settings cannot be off, and the other four are the Starter set.
- No change to the sidebar's groups and names. A moved page keeps its name, group, icon and key.
- No change to the per-plugin filter, the repository lists or Personal. Those rulings stand.
- No team feature turned on. The projection moves to a built-in that is off.
- No split of `shadow_sync.py` or `issue_filing.py` beyond what the Jira slice needs.
- No move of the review providers or the transport.
- No renamed setting key. A moved row keeps its key, so a satellite on an older pack reads the same row.

## Failure table

| Step | State moved | Failure | Recovery | Test |
| --- | --- | --- | --- | --- |
| `--solo` writes the off list | `plugins_off` in the machine config | The run stops before the database is made | The next run finds no database, writes the same list and goes on | New: `test_solo_stopped_after_the_off_list_starts_again_as_starter` |
| `--solo` on a machine with a database | None | It turns parts off on a machine that had them | It writes no field when a database is there | New: `test_solo_with_a_database_writes_no_off_list` |
| A page slice merges | The page moves from `v2/pages/` to `plugins/` | The built-in fails a loader check, so a page that served yesterday is skipped | The dashboard's health row names why. The gate loads every built-in through `plugins.load` before the merge. | New: `test_every_built_in_loads_with_none_skipped` |
| A page slice merges | None on an existing machine | The machine has no field | Every built-in is on | New: `test_no_off_list_registers_every_built_in` |
| A page slice merges | The served build | The old process still serves the core page | It exits on the changed build, and launchd starts the new one | Exists: `dashboard/tests/test_server_startup.py` |
| Turn off | `plugins_off` gains a prefix | The write is cut off | `write_config` renames into place, so the old file stays whole | New: `test_a_cut_off_turn_off_leaves_the_part_on` |
| Turn off | The machine config | The dashboard still serves the part | Settings lists it as waiting for a restart, as a removed plugin | New: `test_a_built_in_turned_off_waits_for_a_restart` |
| Turn on | `plugins_off` loses a prefix | An installed plugin holds that prefix | The add refuses and writes nothing. Settings says which folder holds it. | New: `test_a_built_in_whose_prefix_is_held_refuses` |
| `sd plugin update` | A checkout | It moves the pack's checkout for a built-in | A plain update skips built-ins. A named one refuses. | New: `test_update_leaves_the_pack_checkout_alone` |
| Read the registry | None | The machine config does not read | `ConfigError`, as today. Not all on, not all off. | New: `test_an_unread_config_is_no_answer_for_built_ins` |
| Read the off list | None | It names a prefix the pack no longer ships | The name is ignored and kept | New: `test_an_off_name_with_no_folder_is_ignored` |
| Roll the pack back below a slice | The checkout | The older pack does not know the field | It ignores the field. The part is a core page again, and on. `write_config` keeps the field. | New: `test_a_config_with_an_off_list_reads_on_the_older_shape` |
| A satellite's pack is older than the hub's | None shared | It reads a row the newer hub moved | No key is renamed, so the row reads the same. Its `sd` refuses `BuildMismatch` until it follows. | Exists: `test_the_hook_sees_the_mismatch_and_a_hook_that_returns_leaves_the_refusal` |
| A plugin page names an entry of a part that is off | None | Its `under`, `after` or `before` names no entry | It sits by name in its group, or in Areas | New, DOM: `test_a_page_under_an_entry_that_is_off_sits_by_name` |
| A plugin imports a module of a part | None | The module moved into a built-in's folder | Modules that `docs/plugins.md` lists do not move. Any other import skips that plugin alone. | Exists: `test_a_check_that_raises_skips_that_plugin_alone` |
| A job files messages while Messages is off | None | The run's rows are dropped in silence | The verb refuses, exit 2, and files nothing. The job's report shows it. | New: `test_a_verb_of_a_part_that_is_off_refuses_and_writes_nothing` |
| The association slice, pack side | The core's area rule | The area's plugin does not yet name its checkout in `repos` | Its rows fall to Personal. The plugin's slice lands first, and the pack slice checks the key. | New: `test_rows_of_a_checkout_the_plugin_names_are_its_area_s` |
| The association slice | Items whose `area` field holds the area's id | The core no longer knows the id | An item's own area is read from the plugins' areas, so the id still places the item | New: `test_an_item_s_own_area_names_a_plugin_area` |
| The Jira slice | Shadow rows of that tracker | The built-in is off and rows are in the database | The rows stay. Tickets does not list a tracker with no class. The sync skips it. | New: `test_rows_of_a_tracker_that_is_off_stay_and_are_not_listed` |
| The publishing slice | A publication with a claim in the journal | The built-in is turned off between a claim and its receipt | The journal keeps the claim. Turn on, and the drain finishes it. Nothing publishes twice. | New: `test_a_claim_made_before_off_finishes_after_on` |

## Slices

Each slice lands alone, through the lane, and leaves every machine working. Sizes are rough: files touched, lines changed, lines moved.

A page slice has one shape. Slices 3 to 5, 7, 8, 10 and 11 are page slices.

- Files: the page's module, HTML, scripts and styles move to `plugins/<prefix>/`. Its routes leave `routes.py`, and its rows leave `setting_rows.py`. `v2/help.md` moves its line.
- Unit test, fail first: with the part off, each address the page declares answers 404. On main nothing turns it off.
- DOM test, fail first: with the part off, the sidebar has no entry for it and no core page draws a link to it.
- The operator sees the same page in the same place, and one more row under Built in.
- It deletes its row of the Deletions table.

1. **The switch, and Messages.** 24 files, 450 lines, 200 moved.
   Touches `lib/sd_pack/sd_main_plugin.py`, `dashboard/sd_dashboard/v2/plugins.py`, `settings_screen.py`, `setting_rows.py`, `v2/static/shell.js`, `v2/static/settings.js`, `lib/sd_pack/sd_controls.py`, `v2/help.md`, `docs/plugins.md`.
   Moves `v2/pages/messages.py`, `v2/messages.html`, `messages.js` and `messages.css` to `plugins/messages/`.
   Unit tests, fail first: the five registry rows of the failure table, in `tests/test_sd_plugin.py`; the loader takes `/api/<prefix>`, in `dashboard/tests/test_v2_plugins.py`.
   DOM tests, fail first: Settings lists Messages under Built in with Turn off; with it off, `/messages` and `/api/messages` answer 404 and the sidebar has no Messages entry.
   The operator sees Messages where it was, and one new group in Settings, Plugins.
   Deletes the not-built toast, and the two watcher rows from the core's lists.
2. **Starter on a new install.** 6 files, 150 lines.
   Touches `bin/sd_install_machine.py`, `docs/quickstart.md`, `docs/dashboard-tour.md`, `v2/help.md`.
   Unit tests: the two `--solo` rows of the failure table. DOM test: a first-run dashboard lists five pages and Personal, and Today's Get started links Settings, Plugins.
   The operator sees nothing change on their machines. A new install starts small.
   Deletes the quick start's lines for pages a new install no longer shows.
3. **Designs.** 12 files, 250 lines, 455 moved. The design-file reads in `server.py` become the page's raw routes.
   DOM test: off, a design file's address answers 404. Deletes those two blocks of `server.py`.
4. **Notes.** 10 files, 150 lines, 400 moved. `notes_screen.py` stays in place, as `run_actions.py` imports it.
   DOM test: off, Capture idea refuses as unknown. Deletes the Notes entries of the core's help.
5. **Briefs.** 14 files, 250 lines, 630 moved. `brief-details.js` stays in the core, as the place pages draw it.
   On main the cadence strip is its second module. After pack sd:15977 the strip is a view of Jobs and moves in slice 10.
   DOM tests: off, Today draws no briefs line and a place page draws no Briefs view.
6. **The association area leaves the core.** 25 files, 600 lines, about 350 fewer in the pack.
   The area's plugin lands first in its own repository: its `repos` key names its checkout, and its page serves the votes.
   Unit tests: the two association rows of the failure table. DOM test: the Area pick lists the areas the plugins declare and no fixed one.
   The operator sees the same page and the same rows. Deletes the list under Deletions.
   The Home area's id goes in this slice too (ruling 12).
7. **Skills.** 12 files, 300 lines, 1090 moved. Its prefix is `skills`, which leaves the reserved list; the built-in then owns the `skills.*` rows (ruling 7).
8. **Decide.** 20 files, 500 lines, 1500 moved. Its ten APIs move under `/api/decide`. It is not in the Starter set (ruling 3).
9. **Sessions.** 18 files, 500 lines. Touches `fix_session.py`, `active_sessions.py`, `run_actions.py`, `routes.py`, `v2/static/commands.js` and `today.js`.
   Unit test: off, a Fix post answers 404 and writes no note. DOM test: off, Tasks, Reports and Today draw no Fix control.
   The operator sees no change. Deletes the `/fix` branch of the items route and five actions from the core's `ACTIONS`.
10. **The Fleet pages**, one slice each, after pack sd:15977 lands: Activity, Jobs, Machines and Metrics. 10 to 20 files and 250 to 600 lines each.
    Jobs takes Reports and the cadence strip with it. Machines takes what Health and Management held. Neither old page gets a slice.
11. **Tickets**, after pack sd:15845. 16 files, 400 lines, 650 moved.
12. **Publishing.** 30 files, 900 lines. The two targets become one built-in. The projection becomes a second one.
    Unit tests: the publishing row of the failure table; off, a publish-now post answers 404. DOM test: off, Documents and Briefs draw no Publish to control.
    The operator sees no change. Deletes its row of the Deletions table.
13. **Jira**, after pack sd:15845 and slice 11. 35 files, 1200 lines. It is the largest slice, and it gets its own design page if it grows.
    Unit tests: the Jira row of the failure table; off, `sd shadow sync` names no such tracker. DOM test: off, Tickets lists no row and no filter for it.
    The operator sees no change. Deletes its row of the Deletions table.
14. **The external moves**, one slice per plugin repository: the writing kinds' actions, the studio screen, the mail sweeps' settings, the slides helper.
    Each has a pack side that deletes and a plugin side that lands first.
    Unit test, pack side: the core's `ACTIONS` and setting lists name none of the moved entries. The operator sees no change with the plugin installed.

Slices 3 to 9 do not depend on each other. Any order works after slice 1.
Learning has no slice here. Pack sd:15850 moves it with the vault's lists.

## Acceptance criteria

- [ ] `make check` exits 0 on each slice's head.
- [ ] On a machine config with no `plugins_off`, `sd plugin list --json` names every folder of `plugins/`, each `readable`.
- [ ] After `sd_install.py --solo` in an empty home, the served `/ui/sections.js` names Today, Tasks, Documents, Settings, Help and Places in `SHELL_PAGES`, and no other page.
- [ ] On that install, each address of a built-in answers 404.
- [ ] On the operator's hub, the page list before slice 1 and after each slice is the same, but for an address this page says moves.
- [ ] The dashboard's health row lists 0 skipped plugins after each slice. It is on Health today, and on Machines after pack sd:15977.
- [ ] After the association slice, `grep -rIiE` for the area's id as a word finds 0 lines in `dashboard/sd_dashboard`, `lib` and `bin`.
- [ ] After the writing-kinds slice, `tests/test_operator_neutral.py` allows 0 entries for that plugin's kinds.
- [ ] After the last page slice, `v2/pages/` holds six modules.
- [ ] Turn off, restart, turn on, restart: the part's page answers 404 and then 200, and its setting rows keep their values.

## Risks

- Accepted: a Starter machine gets a later, new built-in switched on. A new core page reaches every install the same way today. Ruling 5.
- Accepted: on and off is per machine. A satellite set up later is Full, whatever the hub says. A satellite serves no dashboard, so only verbs differ.
- Accepted: a pack rolled back below a slice turns that part on again.
- Accepted: thirteen page moves change where each page's files sit. A branch that edits a page in flight meets a moved file. Each slice lists the open branches it checked.
- Accepted: the loader's rules now gate pages that were core. A rule that is too strict for one of them is fixed in the loader, for every plugin, not waived for built-ins.
- Accepted: `plugins/` is a new top-level folder in the pack.
- Not mitigated: an address that moves breaks a bookmark. The ruling is 404 and no redirect.
- The pass of `test_every_built_in_loads_with_none_skipped` is tied to the head it runs on: it loads the `plugins/` folder of that checkout through the real loader, with no fixture copy.
- The pass of the Starter criterion is tied to an empty home made by the test, so the operator's own machine config cannot make it pass.
- The 404 checks name each address from the page's own `routes` and `api`, read from the built-in, so a route left in the server's table fails them.

## Rulings

All thirteen questions are ruled, on 2026-12-26. No question stays open.

| # | Question | Ruling | Who ruled | Not taken |
| --- | --- | --- | --- | --- |
| 1 | Where do Jira, publishing, the Notes page and sessions live once they leave the core? | Built-in plugins, off for a new install. None moves to a plugin repository. | Operator | A plugin repository for all four; a split of two and two |
| 2 | Does a Starter install show Personal? | Yes. Places stays core: Personal is always there and is no plugin. | Lead | Places as a built-in |
| 3 | Is Decide in the Starter set? | No, as the Starter list was ruled. | Lead | Decide as a sixth Starter page |
| 4 | Where is on and off stored? | One field, `plugins_off`, in the machine config. A missing field means every built-in is on. | Lead | A fleet setting row; an entry per built-in in `plugins` with a once-only seed |
| 5 | Is a new built-in on or off on a Starter machine that exists? | On, as a new core page is today. | Lead | Off, with a list of the names a machine has seen |
| 6 | What does a verb of a part that is off exit with? | 2, with one line. | Lead | 0, which drops a watcher's run unseen |
| 7 | Which prefix does Skills take? | `skills`. It leaves the reserved list, and the built-in owns those rows. | Lead | Another prefix, with the page at a new address |
| 8 | Which built-in goes first? | Messages. | Lead | Designs; Brief Cadence |
| 9 | Which item moves the Notes page? | This one. Pack sd:15850 then splits the vault out of it. | Lead | Pack sd:15850 doing both |
| 10 | Do the four sidebar slots for plugin pages stay in the core's list? | Yes, hidden when the plugin is not installed. | Lead | Each plugin placing itself with `Area` |
| 11 | Does `sd plugin list` mark a built-in? | Yes: one word in the row and a `builtin` field in the JSON. | Lead | Settings comparing the root with the pack's folder |
| 12 | Does the Home area's fixed id leave the core with the association's? | Yes, in slice 6. | Lead | Home staying a core id |
| 13 | Where do the five `sd.*` keys of publishing, the projection and Jira live? | They stay in `CORE_CONFIG` under their names. | Lead | A rename to `<prefix>.<key>` with a copy step; a loader allowance for built-ins |

## Not verified

- No test ran. This page changes no code.
- Who runs `sd_install.py --user` after the hub's pin moves was not traced. The design needs no install step on an existing machine for that reason.
- The slice sizes are estimates from file lengths, not from a trial move.
- The companion repository's job catalogue was read by name only. Which jobs feed which part is each slice's own check.
- The survey's zero counts for the operator's private names were not run again.
- The branch of pack sd:15977 was not read. Its entry names come from that item's notes.
- Callers were read by grep on module names. A caller that builds a module name at run time is not in the tables.
