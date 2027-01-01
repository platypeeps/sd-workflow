# Domain packs

A domain pack is a repository that registers itself with the pack and then
extends the framework from outside it. It keeps its own manifest, its own
`<prefix>-*` skills, its own tools, and its rows in the shared database. The
pack installs nothing into it and reads nothing out of it except the manifest.

`sd plugin list` names every registered root; this page does not keep a count.
Three made-up examples show the range:

| Prefix | Repository | Declares |
|---|---|---|
| `acmew` | `acme-writing` | four `kinds`, a vault `store`, three `config` keys, four templates, no skills |
| `acmeops` | `acme-ops` | `dashboard.pages` with two pages and nothing else |
| `acmeclub` | `acme-club` | `issues`, two `config` keys, seven `acmeclub-*` skills, no kinds |

They differ that widely on purpose. A domain pack declares the surfaces it
uses and leaves the rest absent; absence is the default everywhere, and every
optional block refuses at *registration* rather than at use time when it is
present and malformed.

## Registration

```bash
sd plugin add ~/repos/<repo>      # the checkout, or its sd-plugin.json
sd plugin list                    # what every registered root declares, read now
sd plugin update [<prefix>]       # move its checkout to its upstream; validate, or go back
sd plugin remove <prefix|root>    # drop it; asks before deleting this machine's settings
```

Plugins in one checkout share its `HEAD`, so an update moves every one of them
and validates each; a refusal puts the checkout back. It shows the commits and
the files first, and on a terminal asks before it moves. `list --json` names each
plugin's `checkout` and `head`. After any of the three verbs, restart the
dashboard: it reads plugins once, at its start (sd:12087).

`add` validates the whole manifest and appends the checkout to `plugins` in the
machine config — `$XDG_CONFIG_HOME/sd-ai-command-pack/config.json`, else
`~/.config/…` (`source:lib/sd_pack/sd_lib.py::machine_config_path`). Nothing else is
written, and nothing is copied.

Two consequences worth knowing before you go looking for a re-register verb:

- **`list` re-reads the manifest every time** (`source:lib/sd_pack/sd_main_plugin.py::describe`), so an
  edit to `sd-plugin.json` takes effect with no second command. A manifest that
  has gone bad since registration is reported as a row with an error, not
  dropped silently.
- **A root already registered refuses** (`source:lib/sd_pack/sd_main_plugin.py::add`), as does a prefix
  another root holds. A root leaves with `sd plugin remove`, which keeps a
  setting the core reads and a prefix another root names. It deletes only
  the settings of the prefix the root registered with, as `add` recorded it
  in `plugin_prefixes`. It keeps the workflow database's rows too: another
  machine may register the plugin.

## The manifest

`sd-plugin.json`, at the root of the checkout. Each block below has a closed
vocabulary — R11-D14 — enforced in one reader: a key inside `kinds`, `config`,
`store`, `issues`, `vendor` or `workflow` that its table does not name refuses by name.

The top level is closed too. `validate_manifest_keys` refuses a key outside
`MANIFEST_KEYS`, so `configg` for `config` refuses by name. Registration still
proves only that each block is well formed, not that it holds what your skills
need. Read it back with `sd plugin list --json`, or run the command your skills
run — `sd config get <prefix>.<key>`.

| Key | Required | What it buys | Validator |
|---|---|---|---|
| `prefix` | yes | two to eight lowercase letters, unique across registered plugins; `sd`, `se` and the core settings namespaces are reserved | `validate_prefix` |
| `channels` | no | the ways the plugin delivers one message to you, each `{id, label, send}`; `send` is the command as a list, with `{title}` and `{body}` | `validate_channels` |
| `name` | no | what the plugin is called where it is listed, in place of its prefix: one line, up to 40 characters | `validate_name` |
| `description` | no | one line, up to 300 characters, saying what the plugin adds and for whom; `sd plugin list` and Settings show it, or No description | `validate_description` |
| `interface` | yes | the [interface version](plugins.md#interface-versions) the plugin was written for, 1 when left out, which the pack refuses; the pack warns or refuses on a mismatch, and `sd plugin lock` pins it | `validate_interface` |
| `kinds` | no | notes this plugin stores, their fields and their status ladders | `validate_kinds` |
| `store` | no | which driver holds those kinds, and where | `validate_store` |
| `config` | no | the settings this plugin will accept, declared up front | `validate_config` |
| `issues` | no | `repo`, as `owner/name`, so a reader of `sd plugin list` need not guess | `validate_issues` |
| `dashboard` | no | `pages`, a folder of page modules | `validate_pages` |
| `vendor` | no | upstream content this checkout carries a copy of, named and hashed | `validate_vendor` |
| `workflow` | no | the kinds kept as rows, each ladder word mapped to a row status | `validate_workflow` |
| `skills`, `agents`, `bin` | no | names under `skills/<name>/SKILL.md` and `agents/<name>.md` that `sd_install.py --user` copies into `~/.claude` beside the pack's, and executables under `bin/<name>` it links onto PATH beside the pack's commands; a name the pack or another plugin installs refuses | `validate_payload` |

All validators are in `lib/sd_pack/sd_main_manifest.py`. An empty block is refused rather than treated as
absent — `"kinds": {}` is a block somebody meant to fill.
A `null` under `skills`, `agents` or `bin` refuses too. `sd_install.py --user` then refuses and
keeps what the plugin installed; it removes those files only when the key is left out.

### `kinds`

Eight keys describe one kind, and a ninth spelling is a typo that refuses by
name. `fields` and `initial-status` are the two a kind cannot be missing; the
other six are optional and the verb that needs one refuses at use time.

| Key | Means |
|---|---|
| `fields` | the frontmatter keys the note carries, each `^[A-Za-z0-9_-]+$` — **no spaces**, so "care interval" is `care-interval` |
| `initial-status` | the status `sd store add` creates the note in |
| `transitions` | the status graph, as `{from: [to, …]}`. A self-transition refuses: it is a move that reads as a state change and does nothing |
| `human-only` | `{action: status}` for transitions a machine may not make. `sd store set` refuses them and says so, unless `--approval` names a list the operator approved (below) |
| `protected-fields` | fields no machine may ever write. For a human judgement — `acmew` protects `my-rating` — not for a fact an agent should be able to record |
| `unique-fields` | fields whose value may not repeat across notes of the kind |
| `floor` | a numeric minimum per field |
| `sections` | `order`, the `## ` headings in sequence, plus `template`, a file inside the checkout. Either alone is unusable |

Cross-checks run at registration, and they are the ones worth designing around:
`protected-fields`, `unique-fields` and `floor` may name only declared `fields`;
`initial-status` and every `human-only` target must be a status some transition
mentions. A ladder therefore needs `status` in `fields` to act on — declaring
`transitions` without it refuses.

### `store`

```json
"store": {"driver": "db"}
```

The driver is `db` and the only key (the `vault` driver was removed; a manifest
that names it refuses and says to set `db`). `root` and `bases`, which named the
vault folders of the retired base pages, refuse by name with this form
(sd:11254). `store` without `kinds` refuses.

Under `db` the database rows are the only home; nothing is written to the vault. Every `sd store` verb reads and writes rows through `sd_db.records`,
`status` is the row's stage, and every kind needs a `workflow` map. `sd store` refuses
`human-only` moves and `protected-fields` writes; the
operator makes them on the dashboard. `sd plugin list --json` reports each
kind's checked rules under `rules`, which is where the library reads them.

For many rows at once, the agent asks and the operator approves the list. File
one question note with `sd task note N "<question>" --kind question`:

```text
Decline these old tips? They scored under 7.
Move to declined: 4591@0f3a9c5d7e1b2468, 4592@8c1d2e3f4a5b6978
Option: Approve (Recommended)
Option: Leave them
```

After each id comes `@` and the first 16 digits of the `revision` that
`sd store get <kind> <title> --json` or `sd task show <id> --json` reports. File
the question on an item that is not in the list: a note changes its item.

Once the operator picks `Approve` on the dashboard, run
`sd store set <prefix>.<kind> 4591,4592 status declined --approval <note>`.
Every row moves, or none does. It refuses an answer that is not the operator's
dashboard answer, a row or a stage outside the list, a row no longer at its
listed revision (any edit, note or resolved note), and a row this approval
already moved.

### `config`

```json
"config": {"google_account": {"description": "…", "pattern": "^[^@\\s]+@…$"}}
```

`description` is required — `sd config list <prefix>` prints it, and the skills
that read a setting are told to show that output rather than paraphrase it.
`pattern` is optional and must compile at registration, so a bad regex cannot
wait for the first `set` to be discovered.

Values are not in the manifest. They live in the machine config under
`config.<prefix>` (`source:lib/sd_pack/sd_main_plugin.py::SETTINGS_KEY`), namespaced so a plugin cannot
shadow a root key, and are read back with `sd config get <prefix>.<key>`.

**This is where a machine fact goes.** Anything carrying a home directory, a
Google account, a Drive id or a mount point is a setting; the tree holds the key
name and never the value. What it cannot express is a rule spanning two keys —
`acmew`'s "the publishing folder and the writing folder must differ" is business
logic and stays with the plugin.

### `workflow`

```json
"workflow": {"tip": {"status": {"inbox": "planning", "published": "done"},
                     "due-field": "due"}}
```

Each key is a declared kind, and the block needs a `store`. `status` is required and
maps every word the kind's ladder can hold — `initial-status`, every
`transitions` key and every target — to one of the row statuses in
`ROW_STATUSES` (`source:lib/sd_pack/sd_lib.py::ROW_STATUSES`). A word the map misses and a mapped
word the ladder cannot hold each refuse. `due-field` is optional and must be
one of the kind's `fields`. A plugin without the block imports nothing.

### `issues`, `dashboard`, `vendor`

- `issues.repo` is printed by `sd plugin list` and read by nothing else. That is
  the point: a reader of the listing should not have to guess where a plugin's
  issues live.
- `dashboard.pages` names a folder inside the plugin whose modules each define
  `PAGE`, as the core pages in `dashboard/sd_dashboard/v2/pages/` do, beside
  their HTML and a `static/` folder. Routes sit under `/<prefix>` and
  `/api/<prefix>/`; static files serve at `/ui/<prefix>/`. A page that fails
  to load is skipped, and Settings says why. `PAGE` also declares what the core
  does for the page: `commands`, the POSTs the execution journal records, each
  with the reader that says how its run ended; `uploads`, its raw upload
  routes with their suffixes and byte limit; and `settings`, the
  `<prefix>.<name>` or `dashboard.<name>` rows Settings lists and saves
  (`source:dashboard/sd_dashboard/v2/pages/__init__.py::Page`). One that does
  not check skips the plugin. `tile` and `tabs` refuse: nothing
  reads them (sd:12087). `actions` refuses too: nothing ran one, and a page's
  own route does the work now. `acmeops` declares two pages and no more.
- `vendor.<name>` takes `source` and `path`, both required, the path inside the
  checkout — an absolute path, a `..` segment, or a symlink that resolves out of
  it all refuse. `sd plugin lock` hashes exactly what is declared.

### `sd-plugin.lock`

`sd plugin lock` writes the interface number, the manifest digest — of the bytes
on disk, so a reordered key is drift — and a hash per vendored tree.
`sd plugin lock --check` is the half with a consumer: a plugin's own CI asserting
that neither moved without the lock moving with them. A domain pack with no CI
gets nothing from the file. To see whether a root carries one, run
`sd plugin lock --check <root>`: it names the missing file, or reports a match.

## The halves that are not the manifest

**Project-local skills.** `<repo>/.claude/skills/<prefix>-*/SKILL.md`, one
directory each: seven in `acme-club`, none in `acme-writing`. They are the
domain's own verbs and the pack never installs, renders or lists them —
`skills/paths.json` governs this repository's `sd-*` skills and says nothing
about a domain repo's. Name them `<prefix>-<verb>` so a reader of the directory
can tell them from the machine-wide ones. A skill the plugin wants on every
session goes under its manifest's `skills` instead.

**Library modules.** A module in the plugin's `lib/` named `sd_<prefix>` or
`sd_<prefix>_<rest>` is one core can call: the dashboard's `pack_module` looks
in core first, then in the `lib/` of the plugin registered under that prefix,
and names the plugin when it is not registered. A running dashboard reads an
updated module at its next restart.

**Templates.** One file per kind with `sections`, anywhere inside the checkout;
`acme-writing` keeps them in `templates/`. The path is checked at
registration and must be a regular file — a directory there satisfies "it is
there" and fails when somebody renders a note.

**Tests.** The interesting thing to test is not the manifest, which the
validators already cover, but whether the skills still describe commands that
run. `acme-club/tools/check-skills.py` extracts every command block from its seven
`SKILL.md` files and executes them; the manifest regression described below is
exactly what it caught, three runs before anyone read the line.

**Rows.** A domain repo's work reaches `sd today` and the dashboard through the
shared database, by repository path. That needs no manifest key. `kinds` and
`store` are for artifacts the plugin keeps as database rows;
`workflow` names those kinds and maps each ladder word to a row status.

## What a domain pack may not do

- Take the prefix `sd` or `se`, or one another root holds.
- Use a driver other than `db`, or name `store.root` or `store.bases`.
- Reach outside its own checkout in `vendor.*.path` or `sections.template`.
- Write into this repository. The pack renders out; nothing renders in.

## The failure this page exists to prevent

A domain pack's manifest was rewritten and lost its `config` block. The
three skills that run `sd config get acmeclub.google_account` as a real step began
refusing with `acmeclub declares no config keys`; the value was in the machine config
the whole time, so nothing was lost but the declaration. `check-skills.py`
printed `FAIL(1)` three times a run and nobody read it.

A manifest has no checker beyond registration — and registration would not have
caught it, because `add` never reads a block it does not know — and, until this
page, no document to be read against. Two smaller versions of the same thing are on record in
that pack's own log: a `protected-fields` entry that made a fact an agent should
record unwritable, and field names with spaces that `FIELD_PATTERN` refuses.
Declare the surface you use, read `sd plugin list` after editing, and run the
commands your skills claim.
