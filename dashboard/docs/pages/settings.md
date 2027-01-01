# Settings

Settings is at `/settings` (sd:3438). Its Fleet section (sd:3989) comes
first: the `sd.*` keys one value serves on every machine, `sd_lib.FLEET_KEYS`
in the pack (`fleet_owners`, `copilot_review`). `GET /api/settings`
(`settings_screen.document`) reads what `sd config list sd` reads, in process, and shows each
key's value, its source (workflow database, `config.json` on this machine, or
unset) and its description; a key whose pattern is a list of words gets a
select. A change saves at once: `POST /api/settings/fleet {key, value, before}`
makes the write of `sd config set sd.<key> <value>` in process, `before` being
the value shown. A value changed since the page read it refuses with 409, and
the page reads the values again (sd:15942). A refusal keeps what
was typed and gives sd's reason. A set whose answer is lost may have
committed, so the page says the outcome is unknown and reads the values
again. A failed list names its reason and draws no row.

This machine (sd:16666) comes next: `sd.builder_sandbox`, on or off for the
unattended builders this machine starts. It has the same read and the same
post, but the pack keeps it in this machine's `config.json`, so it has no
shared row. The section names the machine, and unset shows as off. Each builder
reads it at its start, a build's next fix round too; one that runs keeps what
it started with. A stored value that is neither `on` nor `off` shows as it is, and
a choice replaces it. The next row, `sd.builder_sandbox_exempt` (sd:16741), lists
the repositories whose builders run without the sandbox while it is on, as
checkout paths with commas between. `sd config unset` empties it; an empty field
is refused.

Dashboard (sd:5109) holds the lists other pages read, one workflow database
row each (`sd_db.writes.set_setting`), never a config file, and the adversarial
review's model and effort. A single value posts `/api/settings/row {key, value,
before}`, `before` being the value shown; an empty value unsets the key. A row
changed since the page read it refuses with 409, and the page reads the values
again.

The mail sweeps' filters, such as the Work sweep's Gmail search, are the mail
plugin's settings (sd:16368): they are on its view, under Plugins.

The rows are:

- `dashboard.realms`: Tasks' and Writing's realm views, one
  `realm|<id>|<label>|<glob>` line each, such as
  `realm|work|Work|~/repos/example-work/*`. A task is in the first realm whose
  glob matches its repo path; no match is Personal.
- `dashboard.report_families`: Reports' families, one
  `family|<key>|<label>|<icon>|<job>,<job>,...` line each, such as
  `family|backups|Backups|hard-drive-download|db-backup-nightly`. A family
  whose key is an area's id holds that area's Reports and Briefs; one
  whose key is a realm id makes that realm a place page (sd:5663, `place.md`).
- `dashboard.hoa_thresholds`: HOA's trend levels, one
  `<series>|below|<number>` or `<series>|above|<number>` line each, series
  `tank`, `runtime` or `aquifer`.
- `issues.categories` (sd:11204): Issues' Jira categories, one name a line,
  in group order. They stay in the view row Issues reads, not a setting row.
  A blank or repeated line (case ignored) is refused; a removed line leaves
  its issues uncategorized. Rename stays on Issues: it moves the issues too.
  Listed only while the Tickets and Jira plugins are both on.
- `adversarial.model` and `adversarial.effort`: unset means `gpt-6-astra` at
  `high`.

A row wins: once the database holds one, the old file under
`<config>/project-dashboard/` is not read, and a cleared row stays cleared.
Until then the old file answers, and the page names it as the source, so the
first Save is the import. A list saves with `POST /api/settings/list {key,
text, before}`, `before` being the digest of the source and text shown. A text
the parser cannot read is refused with each problem; a list changed since the
read is a 409. A row that does not read leaves each page unknown, never "not
configured", and no file is read in its place.

The rest is what this browser keeps. The theme is Dark, Light or System
(`theme.js`); Dark is the default. The sections rail is Narrow, Default, Wide
or Widest, or any width from 176 to 384 px dragged at its edge
(`shell.railWidth`, sd:3445). A change saves at once and says Saved. Both live
in the browser's storage, so another browser keeps its own.

## In Help (260)

- [Settings](/settings): the `sd.*` keys one value serves on every machine; under This machine, the sandbox for the unattended builders it starts, on or off, and the repositories exempt from it; under Sidebar the order of each sidebar group's dashboards, with Up and Down (in a sub-menu the default is Overview first, then by name; Today's starts with Needs you and Queue); under Plugins each plugin with its description, Update and Remove, its declared keys, the built-in ones with Turn off or Turn on, and the plugins you can install; and each GitHub owner's policy preset.

## In Help (280)

- Plugin pages: a plugin whose manifest names `dashboard.pages` adds its pages under `/<prefix>`, listed in the rail where each page's `Area` says (the Areas group, another group, or under an entry), else under the area its plugin's `area` setting names, else in the Plugins group, and in the command palette. This machine lists one it skipped, with why. A static `.html` it ships, such as a diagram, opens at `/ui/<prefix>/<name>.html` and runs only the pinned diagram scripts. `sd plugin api /api/<prefix>/...` prints a page's read as JSON on the hub, with no browser.
