# dashboard

This directory contains the workflow dashboard and the legacy collector
tabs (`sd_tile.TABS`). They are separate surfaces.

The dashboard moved here from the system checkout. It still reads
the operator's config from `<config>/project-dashboard/` (`<config>` is
`$SYSTEM_TOOLS_CONFIG`, default `~/.config/system`), and runs the machine
tools of the system checkout, `$SYSTEM_TOOLS_ROOT`, default `~/repos/system`.
That checkout is optional: [RUNTIME.md](RUNTIME.md) says what shows without it.

**The workflow dashboard** (`sd_dashboard/`) opens on the new design's Today. An
item's page is `/items/<n>`; `/item/<n>`, the retired server-drawn page, redirects
there. The classic screens and the old addresses (`/backlog`, `/queue`,
`/operations`, `/review`, `/v2/`) answer 404. Its production launcher uses the
command pack's provisioned Python interpreter and the pack checkout's `lib/sd_db`;
it refuses any other copy of `sd_db` or a mismatched database schema.
`./dashboard.sh serve` starts it on loopback;
`./dashboard.sh serve --sample` serves sample rows from a temporary folder (sd:15849),
and its strip walks one change from task to merge (sd:16458);
`./dashboard.sh test` runs its tests. Capture an ordinary task, edit its title,
details, priority and due date, change its status, and add or resolve notes.
The CLI and the page call the same `sd_db.workflow` functions. Saving uses a
revision checked inside the write transaction: an old tab gets a conflict
instead of overwriting a newer change.
Tasks triages in bulk: pick rows, then set a priority or Close them with one reason (`sd task cancel`).
Each row is written with its own revision, and the toast names the rows refused as stale and the rows that failed.


## Pages

Help, `sd_dashboard/v2/help.md`, lists every page and what it is for: it is the operator's map. Each page's entry is the `## In Help` section of its file in `docs/pages/`.
What each page reads and writes is in the [dashboard reference](REFERENCE.md#pages).

## Install and serve

Install it as a LaunchAgent with the preview-then-apply steps in [RUNTIME.md](RUNTIME.md),
which also covers configuration, rollback and the private front door.
Run it in the foreground with `./dashboard.sh serve`, and its tests with `./dashboard.sh test`.

*No frontend build step, and there will not be one.* No `package.json`, no
`node_modules`, no bundler config under this folder: one hand-written
stylesheet and one hand-written script in `sd_dashboard/static/`, served from
disk. The `pyproject.toml` beside this file builds a wheel of the Python so
that consumers install the package instead of adding this folder to
`PYTHONPATH`; it brings no asset pipeline with it and touches none of the
above. Everything the dashboard did not write is escaped text and Markdown is
an allow-listed subset (`markup.py`); behind both, every response carries a
`Content-Security-Policy` with no inline script and `frame-ancestors 'none'`,
so no page anywhere may frame the dashboard. One exception: a served
`*.app.html` that a `pin|` line in `documents.conf` pins to Today carries
`frame-ancestors 'self'`, so the dashboard alone may frame it, sandboxed.

## More

The [dashboard reference](REFERENCE.md) holds the rest, each part once:

- [the server, its assets and its tests](REFERENCE.md#server-assets-and-tests);
- [Documents](REFERENCE.md#documents), [Designs](REFERENCE.md#designs) and [Watches](REFERENCE.md#watches);
- [the legacy collectors](REFERENCE.md#legacy-collector-reference), their [tabs](REFERENCE.md#tabs) and [files](REFERENCE.md#files);
- [macOS TCC and the two interpreters](REFERENCE.md#macos-tcc-and-the-two-interpreters-that-read-the-vault);
- [the environment](REFERENCE.md#environment) and [what is left on disk](REFERENCE.md#what-is-left-behind-on-disk).
