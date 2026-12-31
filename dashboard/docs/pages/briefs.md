# Briefs

It is a built-in plugin (sd:16354), in the pack's `plugins/briefs/`, with the
Topics page at `/briefs/topics`. Turned off in Settings, under Plugins, both
pages, their reads, their writes and their files answer 404 after a restart.
The core then draws nothing
that needs them: no briefs line, chip or lane on Today and no Topics link in
its decision queues, no Cadence view on Jobs, no Briefs view or link on an area
page, and no Mark read on a brief's item page, which still opens.
`sd_dashboard/briefs_screen.py` stays in the core, as Today and the area pages
read it, and so does `brief-details.js`, which an area's Briefs view draws.

Briefs is at `/briefs` (sd:2112): the routine briefs the workflow database
holds (sd:3459), as a ledger over 24 hours, 7 or 30 days; the lanes per series
are Jobs' Cadence view (sd:15977). `GET /api/briefs` (`briefs_screen.document`) reads them through the
pack's `routine_briefs.rows`, newest first and at most 200, without their
text. A row's source is the brief's series, and its time is when it was first
filed, given only when that falls on the brief's own day. A failed read is an
error with its cause, never an empty page.

Read is every row's first action: it opens the brief's item page,
`/items/<id>`, which renders its Markdown. A brief has no vault copy
(sd:11255): the dashboard is the one place to read it.

The design reads brief mail; no mail or watchdog reader exists, so the page
shows no unread state, follow-up flag or failure. Make task opens the
capture form, which files through `POST /api/items`.

Each row shows one icon per destination holding a copy (sd:5102): Drive
and Notion, from the item's `fields.published`. Details'
Publish to writes `fields.publish.<channel>` on the item and queues the brief;
Unticking asks first, queues the copy for the trash and drops the field; Undo ticks it again.
Publish now drains its requests, as on Documents.

Topics (system sd:5778) is a page of its own at `/briefs/topics` (sd:15977), which the Topics button at the right end of
the bar opens; Back to Briefs leads back, and the sidebar lists no entry for it, since Briefs is the entry it belongs to.
It holds one row per topic row, active first, from the
same document's `topics` (`briefs_screen.topics`, through `records.list_rows`). Each row shows the slug, the stage,
the newest line of its `## Memory` section with the line count, and how many lines its `## Sources` section holds;
the hub's brief routines rewrite both, and a topic without one says so. A topic opens on Tasks, where it is edited.
Add topic (sd:6703) files a candidate row; Remove moves
a topic to retired, which the brief routines skip (they read `--status active`), and keeps its Memory and Sources;
Restore moves a retired topic back to candidate; Delete removes its row through `sd db item remove`.
Each posts the writing plugin's Run action that the document's `topics.actions` names (sd:16366); with no plugin that
declares an action, its control is not drawn.
Last signal and the days in range come from each brief's `signal_topics`, which pack sd:5798 copies into its
record. Until then no brief records them, and the page says signal is not recorded, never quiet; a range with any
brief that records none counts no topic as quiet. A failed brief read shows signal as not read, and a failed topic
read says so with its cause. The Range dropdown sets the days, `?range=` in the address.

## In Help (20)

  - Briefs, at `/briefs`, under Today, built in, off on a new install, and turned on or off in Settings, under Plugins: the routine briefs, new first, one source per series; series that share the text before their first comma are one source; Mark read, or Mark all read; an area's page shows the same read state. Range goes from 1 day to 30 days, then All, the newest 1,000. Today lists the new ones of the day in one line; the rail counts the new ones of the last 7 days, the range the page opens with. Read opens a brief on its item page. Off, Today's briefs line and Timeline lane, Jobs' Cadence and an area's Briefs view go too.
    Topics, the button at the right end of its bar, opens the research topics the briefs follow, at `/briefs/topics`: Add topic, Remove, Restore and Delete.
