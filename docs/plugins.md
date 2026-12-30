---
title: Plugins
nav_order: 4
---

# Plugins

A plugin is a folder with a manifest, `sd-plugin.json`.
It adds dashboard pages, settings, skills and commands, and the core stays unchanged.
This page covers the manifest, a page module, the sidebar, config keys, and one small example.

An installed plugin runs inside the dashboard, with your rights. Install only code you trust.

## The manifest

`sd-plugin.json` sits at the top of the plugin folder. A key that the manifest reader does not know refuses by name.

| Key | Rule |
|---|---|
| `prefix` | Required. Two to eight lowercase letters, unique among your plugins. `sd` and the core settings namespaces are reserved. |
| `interface` | The interface version the plugin was written for, a whole number. Left out, it reads as 1. See [Interface versions](#interface-versions). |
| `name` | The display name, in place of the prefix. One line, 40 characters at most. |
| `description` | What the plugin adds and for whom. One line, 300 characters at most. |
| `dashboard` | `pages`: a folder inside the plugin that holds the page modules. No other key: `actions` refuses, as nothing ran one. |
| `config` | The settings the plugin accepts. Each key has a `description` and may have a `pattern`. |
| `channels` | The ways the plugin delivers one message to you, each `{id, label, send}`. `send` is the command as a list, with `{title}` and `{body}`. A message that starts with a hyphen gets a space in front unless `--` stands before it. |
| `skills`, `agents`, `bin` | Names whose files `sd_install.py --user` installs: `skills/<name>/SKILL.md`, `agents/<name>.md`, `bin/<name>`. |

`kinds`, `store`, `workflow`, `issues` and `vendor` are for plugins that keep notes of their own.
[Domain packs](domain-packs.md) covers each of those blocks.
Every path in a manifest is relative, stays inside the plugin, and must exist when you install.

## A page module

Each module in the `pages` folder is one page. It defines `PAGE`, a `Page`, as the core pages do.
A module without `PAGE` fails the load, so keep helper code in `pages/lib/`, a folder with no `__init__.py`.

The fields of `Page` a module may set. The first four are required:

- `section`: the page's name in the sidebar. It must differ from the name of every registered core page and of every other loaded plugin page.
- `routes`: the addresses the page serves, each under `/<prefix>`. The sidebar opens the first. A part with no page of its own sets `routes=()` and `html=""`, and may then set only `api`, `commands`, `settings`, `messages` and `preview`.
- `html`: the page's HTML file, inside the `pages` folder.
- `item`: a reference to the work item behind the page. The core does not check it.
- `api`: the page's API routes, each an `Api` at `/api/<prefix>` or under `/api/<prefix>/`.
- `count`: the path of the read whose document carries the page's sidebar badge, `attention`: `{state, n, what}`. `attention(states, what)` builds one from the rows' states.
- `live`: true runs the `count` read again after each sidebar request, for a page that reads the database alone. Otherwise the badge is what the page's own last read carried.
- `more`: further addresses the page serves with another HTML file, each `(full-match regex, html)` under `/<prefix>/`.
- `commands`: the POSTs the execution journal records, each a `Command(pattern, label, what, run, runs)` from `sd_dashboard.command_journal`. `key("repo")` names a run by its payload; `run` is a `Settle` that reads how a detached run ended.
- `uploads`: raw upload routes, each an `Upload(path, suffixes, limit)` under `/api/<prefix>/`. The core stages the bytes and the page's POST names them.
- `settings`: rows that the plugin's Settings view lists and saves, each a `Setting`.
- `actions`: Run actions, each an `Action(name, label, check)`. `name` is `<prefix>.<verb>`, and `check(connection, values, jobs)` answers the step to run or raises `ValueError`.
- `raw`: GETs outside `/api/`, each an `Api` with a read alone under `/<prefix>/`: a redirect, a download or a file. It answers a page's session alone. `session=False` on that `Api` opens it to a request with no session, such as a sandboxed page's own loads: it then gets no database connection, and its address must hold a token that only a read with a session hands out.
- `preview`: the id of a work item still in progress. The page loads only where the preview switch names that item; left out, it always loads.
- `area`, `issues` and `events`: the sidebar place, the Tickets rows and the Activity kind, all below.
- `messages`: what the plugin feeds the Messages page, [below](#feed-messages).

The loader sets `name`, the module's own name; a module does not.

`Api(path, read, write)` is one route.
`read(read)` answers a GET with a document, or with `(status, document)`; `read.connection` is the database connection.
`write(payload, principal)` answers a POST: it returns a callable that takes a write connection, or raises `ValueError`.
With `post=True` on the `Api`, `write` gets the request in place of `principal`: its `path`, `principal`, `fleet_backend`, `operations_backend` and `services_backend`.
For a path with an id, give `pattern`, a full-match regex, and `example`, a path it matches, in place of `path`.
A route refuses a query string unless `query` is true. `limit` is the most bytes its POST may hold; without it the server's 64 KB bound holds.
`Setting(key, text)` is one row. Its key is `<prefix>.<name>` or `dashboard.<name>`, and it must not repeat a manifest `config` key.
`lines` true makes the row a list, saved whole; `pattern` is a value's full-match regex; `problems(text)` names what else is wrong with a text.
`place_views(area)` adds an area page's Tasks, Briefs and Reports reads.
Files in `pages/static/` serve at `/ui/<prefix>/<name>`.
Mark each element that draws a credential (a signed link, a token, a sign-in code) with `data-secret`, and give a command whose line holds one `secret: true`: a feedback snapshot leaves both out.

The dashboard reads plugins once, at its start.
A plugin that breaks a rule above is skipped whole, and its view in Settings, under Plugins, says why. The other pages keep serving.

## Read state

A page's document says how its read went in two top-level fields, the same on every page:

- `state`: `read` when the source answered in full; `unset` when a needed setting or folder is not there; `down` when the source is set and did not answer; `partial` when some of it was read and some was not.
- `reason`: one sentence a person can act on. For `unset`, what to set and where. For `down`, what did not answer and at which address. For `partial`, which parts were not read. Empty for `read`.

The page reads its document with `shell.read`. When its `adopt` returns no `state`, the reader draws the document's own: `unset` as an empty state titled "Not set up", `down` as an error titled "Not reachable", `partial` as a partial state titled "Partly read", each with the `reason` and the route. A `read` document draws none.
A page that returns its own `state` from `adopt` keeps it, so use that only for a state the two fields cannot say.

## Where a page appears

With no `area`, the page sits in a Plugins group, before Fleet, or under the area that the plugin's own `area` [config key](#config-keys) names.
`Area(icon, ...)` moves it. `icon` names one of the dashboard's icons. The other fields are optional:

| Field | Effect |
|---|---|
| none | The page is a dashboard of the Areas group, by name. |
| `group` | The page joins that group: Now, Work, Knowledge or Fleet. |
| `after`, `before` | The entry the page follows or leads. With no `group`, the page joins that entry's group. |
| `under` | The page becomes a sub-entry of that sidebar entry, such as Files. Name a sub-entry, such as Documents, and the page sits beside it. |
| `key` | One letter for the page's `g` shortcut. |
| `realm` | The id of the area the page stands for. The Area dropdown on each dashboard then lists it. |
| `type` | What kind of area `realm` is: `work` or `personal`. Left out, it is personal. |

The type of an area decides two things, whatever the area's id is:

- Metrics counts the rows of a `work` area as work, in the week's areas and in each bill's split.
- Tasks offers the Work sweep on a `work` area. The Personal sweep stays on Personal, the core's own area.

`sd_dashboard.places.area_types()` gives each area's type by its id. A page reads it in `window.SHELL_AREAS`, as `type`.
A page with another `type`, or with a `type` and no `realm`, breaks the rules, so the plugin is skipped.

Your own order, from the Sidebar view of Settings, wins over `after` and `before`.
A page's sub-menu is `window.PAGE_VIEWS` in its script, a list of `{id, label, key}`.
The sidebar lists a view named Overview first, then the rest by name. Give a start view that sums up the page that name.

`Page(issues=fn)` adds rows to "Your tickets" on the Tickets dashboard. `fn(read)` returns rows of `{key, title}`.
A row may also carry `tracker`, `ref`, `url`, `state`, `reason` and `updated_at`. Tickets is a built-in plugin: while it is off, nothing calls `fn`.

`Page(events=fn)` adds one kind to Activity and one lane to the Timeline on Today, named after the page. Both need the built-in plugin Activity on. Activity gives it a lamp, a filter and a count.
`fn(read)` returns rows of `{key, time, title, state}`. A row may also carry `detail` and `url`.

- `key` names the row within your plugin, once per row. Another plugin may use the same key.
- `time` is an ISO timestamp. Without an offset it is UTC.
- `state` is `ok`, `caution` or `warning`.
- `url` is an http or https address; any other is dropped, and the row stays.

Return the last 7 days. Activity keeps the 24 hours or 7 days that its reader asked for.
A row with no usable time, an unknown state, no key or title, or a repeated key is left out, and Activity says how many.
`fn` runs in a thread with a read connection of its own, `read.connection`. A read that raises, or takes more than 5 seconds, makes your kind read unknown with the reason. The other kinds still show.

## Config keys

A plugin declares its keys in the manifest. Nothing accepts a key that is not declared.

```bash
sd config set hello.greeting "Good morning"
sd config get hello.greeting
```

The plugin's view in Settings edits the same keys.
A value must match the whole `pattern`, and a pattern that does not compile refuses the manifest.

A plugin that declares a key called `area` lets the operator place its pages: the value is an area's id, such as `personal`.
Each page that declares no `Area` then sits under that area's entry, and the plugin's rows on Tickets, Messages and Activity are that area's.
Use it where public code must not name a private area. The dashboard reads a new value within 10 seconds, with no restart.
With no value, the page stays under Plugins. With an unknown area it stays there too, and the page names the value. An `Area` in code wins over the key.

An area plugin names its own repositories in a key called `repos`: globs, comma-separated, where `~` is the home folder.
A plugin registers its message tracking in a key called `watchers`: watcher names, comma-separated. Messages then lists those watchers under the plugin's area, and `sd reports messages add` takes their runs.
The key counts for a plugin whose page names a `realm` in its `Area`.
A row from a matching repository belongs to that area. A row that no area claims is Personal.
A capture typed on the area's page, or on a page under it, with no repo picked is filed as that area's own item, as `sd task add --area <id>` files one.

## Model runs and their budget

Start a headless `claude -p` run with `realm_sweep.ask(argv, cwd, timeout, out, plugin="<prefix>")`, where the prefix is the plugin's own.
`argv` starts with the `claude` command, and its prompt asks for a last line of `RESULT: ok` or `RESULT: failed, <why>`.
`ask` returns `(code, reason, [])`; code 0 is a run whose last line is `RESULT: ok`.
With `plugin`, each run leaves one cost row, and the built-in plugin Metrics shows the plugin's spend this month.
The operator can set a monthly budget for the plugin in Settings (`dashboard.plugin_budgets`), with Metrics on or off. At or over it, `ask` starts nothing, returns 1 and names the date the runs start again.
It also starts nothing when the budget does not read. A run that is killed, or whose reply holds no cost, counts as a run of unknown cost and adds no dollars.
Without `plugin`, a run is in no budget and on no list, so always pass it.

## What a plugin may import

Plugin code runs in the dashboard and imports the pack's own modules: `sd_dashboard` and the database library, `sd_db`.
A plugin's own command also imports the pack's command modules, such as `sd_lib`.
The table lists what the public plugin repository imports today, not every importable name. The pack's tests import each one, so a rename fails there and not in your plugin.
A name outside the table can change without notice. Ask for it to join the table before you rely on it.
A plugin keeps rows of its own with `record_state(connection, "watermark", key="<prefix>:<name>", body=...)`, one row per key.
`plugin_rows(connection, prefix, under)` reads the rows whose key starts with `<prefix>:<under>`, and `drop_plugin_rows` deletes them. Leave `under` out for all of them.
A name with a leading underscore is private.

| Module | Names |
|---|---|
| `sd_dashboard` | `adversarial`, `documents`, `notes_screen`, `pack_bin`, `pack_library`, `realm_sweep`, `research_slides`, `runner_environment`, `setting_rows`, `source_intake`, `sweep` |
| `sd_dashboard.adversarial` | `source_reviews` |
| `sd_dashboard.claude_env` | `SHELL_ENV` |
| `sd_dashboard.command_journal` | `UNKNOWN`, `Command`, `Settle`, `holder_item`, `key`, `moment`, `tail` |
| `sd_dashboard.documents` | `PUBLISHED`, `REPO_ROOT`, `config_dir`, `pipe_lines`, `roots`, `within` |
| `sd_dashboard.documents_screen` | `views` |
| `sd_dashboard.management_screen` | `LOG_BYTES`, `job_log`, `log_tail`, `unreadable` |
| `sd_dashboard.notes_screen` | `close_session`, `mail_intake`, `workspace` |
| `sd_dashboard.operations_screen` | `one_snapshot` |
| `sd_dashboard.places` | `area_of`, `area_types`, `briefs`, `checkout`, `placer`, `realm_of`, `realms`, `reports`, `task_rows`, `tasks` |
| `sd_dashboard.publish_drain` | `alive`, `iso`, `write_json` |
| `sd_dashboard.realm_sweep` | `ACCOUNT`, `DENIED`, `EXIT_ERROR`, `EXIT_OK`, `REAP_SECONDS`, `RULE`, `WITH_TOKEN`, `account`, `alive`, `ask`, `claude_binary`, `held`, `write_record` |
| `sd_dashboard.research_slides` | `SLIDES_TIMEOUT`, `call` |
| `sd_dashboard.run_actions` | `Step` |
| `sd_dashboard.setting_rows` | `text` |
| `sd_dashboard.source_intake` | `SHA`, `STAGE_BYTES`, `SUFFIXES`, `repo_root`, `research_checkout`, `state_dir`, `stored_name` |
| `sd_dashboard.sweep` | `DASHBOARD`, `judged`, `lock_held`, `since`, `spawn`, `state_dir` |
| `sd_dashboard.tasks_screen` | `has_lead`, `owed_by`, `repo_labels` |
| `sd_dashboard.v2` | `github_routes` |
| `sd_dashboard.v2.github_routes` | `read_contributions` |
| `sd_dashboard.v2.pages` | `Action`, `Api`, `Area`, `Page`, `Setting`, `Upload`, `attention`, `place_views` |
| `sd_db` | `SdDbError`, `channels`, `config`, `connect`, `hub`, `operations`, `paths`, `projection`, `repos`, `runner_exec`, `workflow`, `writes`, `writing` |
| `sd_db.channels` | `drop_url`, `outbound`, `record_url` |
| `sd_db.config` | `SecretError`, `read_env`, `secret`, `setting` |
| `sd_db.database` | `refuse_hub_only`, `transaction` |
| `sd_db.errors` | `SdDbError` |
| `sd_db.hub` | `configured` |
| `sd_db.operations` | `LaunchdBackend`, `job_state` |
| `sd_db.paths` | `expand` |
| `sd_db.plugin_state` | `drop_plugin_rows`, `plugin_rows` |
| `sd_db.progress` | `CANCELLABLE_TASK_KINDS` |
| `sd_db.projection` | `ProjectionRefusal`, `designated_rows`, `mark_writing`, `plan`, `record_row`, `request_for` |
| `sd_db.repos` | `RepoRefusal`, `registered`, `repo_channels`, `row_for`, `set_declaration` |
| `sd_db.runner_exec` | `open_output` |
| `sd_db.untrusted` | `RULE`, `wrap` |
| `sd_db.workflow` | `AREAS`, `SWEEP_WAIT_QUESTION`, `StaleItem`, `WorkflowError`, `add_item_note`, `capture_task`, `item_area`, `item_state` |
| `sd_db.writes` | `SETTING_VALUE_LENGTH`, `SettingStale`, `add_note`, `now`, `read_settings`, `record_state`, `set_item_fields`, `set_note_body`, `set_setting`, `set_view`, `unresolved_state` |
| `sd_db.writing` | `mirror_texts`, `piece_out`, `piece_parked` |
| `sd_fleet` | `agents_placeholder`, `owner_slug` |
| `sd_lib` | `BIN_ROOT`, `GIT_TIMEOUT_SECONDS`, `git_output`, `import_sd_db`, `imports_agents`, `main_worktree_root` |
| `sd_workflow_files` | `yaml_uncommented` |

## Interface versions

The interface is what this page and [Domain packs](domain-packs.md) describe: the manifest, the `Page` contract, the import table and the shared `/ui/` files.
A manifest's `interface` names the version the plugin was written for, and the pack compares it with the versions it serves:

- **The pack's own version:** the plugin installs and loads.
- **An older one the pack still serves:** it installs and loads, with a warning. `sd plugin list` and Settings show it.
- **A newer one:** `sd plugin add` and `sd plugin update` refuse. Update the pack, or pin an older commit of the plugin with `sd plugin update <prefix> --commit SHA`.
- **One the pack no longer serves:** both refuse. Update the plugin, by the table below.

An installed plugin can fall out of range when the pack moves. Only its pages stop, and its view in Settings, under Plugins, says why; the other plugins go on.

The version rises when a form plugins use is replaced or removed. A new manifest key, `Page` field or importable name does not raise it.
Each pull request that raises it adds a row here. The names in the pack are `INTERFACE` and `INTERFACE_OLDEST`, in `lib/sd_pack/sd_main_base.py`:

- An old form that still works beside its replacement: raise `INTERFACE`. A plugin on the old version warns.
- An old form that is removed: raise `INTERFACE_OLDEST` past the last version that used it. Do it after the plugins moved.
- A break that keeps no old form: raise both.

| Version | What changed | What to do |
|---|---|---|
| 1 | The contract this page describes now. | Write `"interface": 1`. |

## A minimal example

Four files in `~/code/hello/`. The manifest, `sd-plugin.json`:

```json
{
  "prefix": "hello",
  "interface": 1,
  "name": "Hello",
  "description": "Adds the Hello page: one greeting line.",
  "dashboard": {"pages": "pages"},
  "config": {
    "greeting": {"description": "The line the Hello page shows", "pattern": "[^\\u0000-\\u001f]{1,80}"}
  }
}
```

The page module, `pages/hello.py`:

```python
from sd_dashboard.v2.pages import Api, Area, Page
from sd_db import writes


def _read(read):
    found = writes.read_settings(read.connection, ["hello.greeting"])
    return {"greeting": found.get("hello.greeting")}


PAGE = Page(section="Hello", routes=("/hello",), html="hello.html", item="hello",
            api=(Api("/api/hello/page", _read),), area=Area("package"))
```

The page, `pages/hello.html`. The `/ui/` files are the dashboard's shell, which draws the sidebar:

```html
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Hello</title>
<link rel="stylesheet" href="/ui/fonts.css"><link rel="stylesheet" href="/ui/tokens.css">
<script src="/ui/theme.js"></script><script src="/ui/markup.js"></script>
<link rel="stylesheet" href="/ui/shell.css">
</head>
<body data-page="Hello">
<script src="/ui/icons.js"></script>
<div class="shell"><main>
  <header class="head"><div><h1>Hello</h1><p id="greeting">Reading…</p></div></header>
</main></div>
<script src="/ui/sections.js"></script><script src="/ui/hello/hello.js"></script><script src="/ui/shell.js"></script>
</body>
</html>
```

The script, `pages/static/hello.js`:

```js
document.addEventListener('DOMContentLoaded', async () => {
  const answer = await fetch('/api/hello/page', { headers: { Accept: 'application/json' } });
  const doc = await answer.json();
  document.getElementById('greeting').textContent = doc.greeting || 'No greeting yet.';
});
```

## Feed Messages

`messages=` takes a function. Messages calls `messages(read)` on each read of its page and draws the answer beside the other sources':

- `watchers`: a list of groups, each as `sd_db.messages.read` gives it, with `watcher`, `unread`, `mark` and the lists `messages`, `mentioned`, `attention` and `recent`. A group's `owner`, a plugin prefix, picks its area; without one it is Personal.
- `problems`, `list`, `mentions` and `digest`: optional. They are the watch list's bad lines, the setting rows Messages links to, and the newest digest brief.

Mark read posts `{watcher, to}` to the plugin's own write at `/api/<prefix>/read`. A plugin that sets `messages` without that write is skipped.
A source that fails, or answers in another form, is named on the page as Partly read; the other sources still show.
The built-in Slack plugin, at `plugins/slack/`, is the example.

## Built-in plugins

A built-in plugin is an ordinary plugin folder that ships in the pack, at `plugins/<prefix>/`. The folder's name is its prefix.
Messages, at `plugins/messages/`, Designs, at `plugins/designs/`, Notes, at `plugins/notes/`, Briefs, at `plugins/briefs/`, Skills, at `plugins/skills/`, Vault, at `plugins/vault/`, Sessions, at `plugins/sessions/`, Metrics, at `plugins/metrics/`, Tickets, at `plugins/issues/`, Jira, at `plugins/jira/`, Decide, at `plugins/decide/`, Machines, at `plugins/machines/`, Activity, at `plugins/activity/`, Publishing, at `plugins/publish/`, Experiments, at `plugins/project/`, and Slack, at `plugins/slack/`, are built in; each is also a plugin to read as an example.
Sessions, Jira, Publishing, Experiments and Slack have no page.
Sessions answers Fix, and turning it off also takes away each button that starts a Claude session.
With Jira off, no sync asks Jira, no list shows a Jira ticket, and a task has no File Jira issue.
Publishing answers Publish to and Publish now on Documents and Briefs. Experiments answers the Experiments field on a task.
Slack feeds Messages; with it off, Messages stays and says that nothing feeds it, and `sd reports messages` refuses.

A new install, made with `sd_install.py --solo`, starts with every built-in off. On any other machine each one is on until you turn it off.
In Settings, under Plugins, **Built in** lists each one with Turn off or Turn on.
In a terminal the same two verbs do it:

```bash
sd plugin remove messages    # turn it off; its settings and rows stay
sd plugin add messages       # turn it on
```

Use the name, not a folder: `sd` turns on the copy of the pack that it runs from. It refuses the same folder in another checkout of the pack.
For a plugin folder of your own with that name, write `./messages`.

- Off, its pages, their API and its sidebar entry are gone after a dashboard restart. Its own commands, such as `sd reports messages`, refuse at once and write nothing.
- The machine config's list `plugins_off` holds the names that are off. No list means that every built-in is on.
- It has no update of its own: it moves with the pack, and `sd plugin update` leaves it alone.
- A plugin that you installed with the same prefix keeps it, and the built-in stays out until you remove that plugin. While the built-in is on, a new plugin cannot take its prefix.

## Install a plugin

```bash
sd plugin add ~/code/hello          # register it; `sd plugin list` shows it
sd plugin update hello              # move its checkout to its upstream
sd plugin remove hello              # drop it
sd plugin api /api/hello/page       # print a page's read as JSON, with no browser
```

`sd plugin update` first shows what changes: the commits, the files, and each `sd-plugin.json` that changes.
On a terminal it then asks before it moves the checkout. With no terminal it moves without a question.

Or open Settings, then Plugins, in the dashboard:

- **Available** lists each plugin in your registered repositories that is not installed.
- **A plugin folder** takes any folder on the machine that holds an `sd-plugin.json`.
- **Plugin repositories** takes a git address. It clones the repository and lists its plugins under Available.
  Nothing in it runs until you install a plugin.

Install and Update ask first, and name every command the plugin may run.
Latest is the newest commit of the repository's default branch.
When Latest does not read, the question says why and offers the tagged versions.

Restart the dashboard after an install, an update or a remove.
With `dashboard.sh serve` in a terminal, stop it and start it again.
The Restart control in Settings works only for the installed dashboard service.
If the plugin does not show, see [A plugin does not load](troubleshooting.md#a-plugin-does-not-load).
