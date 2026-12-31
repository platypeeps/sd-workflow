# Today

Today is the first page, at `/` and `/today`: the same
`/api/now` rows the classic Now drew, as an annunciator and a ranked ledger. Its
capture is the shell's, as on every page: a task or followup through `POST /api/items`,
a note on the selected item through `POST /api/items/<id>/notes`.
It reads `/api/now` through the shell's reader (`read.js`): of two refreshes
only the newer one draws, and a failed read clears every row and its commands.
Status mail, backups, HOA water and Wants you wait for collectors.
Snooze hides a row until the next 08:00, for 1 hour or for 1 week, chosen in its
dialog (sd:3450); it posts
`/api/snooze`, and the row waits under Snoozed with an Unsnooze (sd:1896).
A row whose problem reads otherwise shows again before its time.
Your work lists the items `sd today` lists, from the same `/api/now` document; each row has the same Snooze,
keyed `today:item:<id>`, and the item shows again early when its status or due date changes (sd:3271).
`sd today` still lists a snoozed item.
Clean up, beside Needs you's tally, runs `sd reports sweep` (sd:9759), as the nightly job does: it closes each
alert that cleared, pull alert a later complete read no longer sees and answered question, each with a note
naming why, and keeps any row it cannot prove. It asks first; Details shows what closed.
The decision queues are one queued Needs you line (sd:8013, `now_screen.triage_rows`): how many store rows wait
in Blog Ideas, Tips, Market Watch and Topics, each a link to the page that decides it. It is apart from Decisions. With the Decide plugin off Today links no Decide view (sd:16357).
Retry on a failed or interrupted job posts `/api/jobs/<job>/retry` with the job's revision from the same read, as
Jobs does (sd:3386); a job that changed since is refused and Now is read again. With the Jobs plugin off (sd:16360) the row keeps
its commands, and nothing on Today links Jobs.
After exit 127, command not found, Retry asks first and names the exit (sd:3392).
A blocked lane entry's Retry and Approve post `/api/queue/move` as Queue's do. A refused or unanswered one reads
Today again, then a line above Needs you says why until the next press: for a 409, that the queue changed, when it
was read again, and that a press now acts on that read (pack sd:7315). Nothing retries by itself.
A job row also has Show log, which prints the job's log in Details, and Print, the `launchctl print` line to
copy; Print is the row's act after exit 127. Both are the declarations Jobs and Activity use (sd:3449).
A flaky head is a look row on the Lane lamp (pack sd:7663; Metrics' Flaky tests until then): a head the
gate failed at, then passed at, in the last 7 days (`metrics_screen.flaky`). Two or more fold into one group
row that opens to them. A head's Details name its repo, head, failures and pass, with Open item and Snooze;
the group's Snooze all 1w writes one snooze per head, and a new failure at a head shows it again. A lane read
that failed is a partial lane row, so the lamp reads unknown.
An open preview item whose size is not fine is a look row (sd:16351, `now_screen.preview_rows`): why, what to do, and
Open item. A size that did not read is a queued row. A snoozed one shows again when its state changes. While preview
mode's own switch, 15925, is off, Today measures nothing and draws none.

## Queue view

The Queue view (`#view=queue`, key q, pack sd:7234) holds what Queue's Overview, Today's Queues and In motion
showed; `/queue` is a 404 since sd:11307. An old `#view=queues` or
`#view=motion` link opens it too.

It has one row per repo, all closed. A click opens a repo's rows under it and closes the one that was open; a click
on the open repo closes it. The rows, in order:

- working: the live items of `/api/now` (a worktree, a lane entry, a running `sd-*` command, a herdr agent or a Fix
  note, pack sd:3466), the open build runs of `GET /api/queue/builds` (`builds.panel`: working, waiting,
  stalled or lost), the lead's teammate runs with worktree, branch, due time and last beat (pack sd:7221),
  a builder's gate in the lane, and the runner's queued and running builds no run holds
  (`GET /api/queue/runner`, pack sd:7115 and sd:7217);
- merging, next and blocked: the lane entries of `GET /api/queue` (`queue_screen.document`); an unmanaged
  repository's run at `enqueued` waits on the operator to mark its draft pull request ready: a blocked row with its
  link, counted in review on you, until its PR row covers it (sd:11152);
- suggested: what sd-next offers next, at most nine per repo (pack sd:7222, sd:7314, sd:8008): `/api/now`'s
  `queues.suggested`, ranked by `sd_db.today.suggested` (ready items in the backlog's order, then planned items
  soonest first, then unscheduled ones highest priority first), less any item that is live, in the lane or held by a
  build. Each row says why: `ready`, `planned for <date>` or `unscheduled P<n>`; one that is not ready shows its
  status and offers its next status, not Build. Its task is its `/api/tasks` row, read while Suggested shows, so
  that act is on before its Details are read (pack sd:7334).

An ended build run, and a cancelled or landed lane entry, is no row (sd:16123): the Queue is what moves.
A blocked build stays, with Retry, Send to builder and Cancel. An open item in none of the lists is on Tasks.

The view choice (Table, Flow, Stages) is the icon menu after the filter box, as on Tasks; it shows on this view alone.

Each row's marker is its state glyph and its type in words; a repo's glyph is its worst row's.
A repo row's detail holds nine boxes, in the flow's order (sd:12570): merging, review, next, building,
working, blocked, advisory, suggested and parked; the tally above the table follows it, PR waits after merging.
Each box's title is its count and the line the Detail head's label for it carries, on hover and for a screen
reader; Help's Queue section lists the same lines. They count all the repo's rows of those
types, so a filter hides no count. Review counts the pull requests waiting on a review, and blocked the other
blocked rows, so no row counts twice. A box is lit only when its count is not zero; blocked lights the warning
lamp, review the caution lamp when a PR waits on you; the cell's label says every box in words. A repo whose lane was not read says
"lane not read" in place of the boxes, not 0.
Suggested is on by default (pack sd:7314). On, a repo that has only those rows shows too. `?show=` keeps the
choice: no key is the default, and an empty `show=` keeps every filter off.
No list holds an idea kind (pack sd:7699): ideas live on Writing.
Advisories (sd:10915) shows or hides the advisory items, those whose ref starts `advisory:` (one
prefix for every filing path, sd:11244), in Suggested and Parked; hidden by default. It is no `?show=` key: a press posts the
setting row `dashboard.queue_advisories` to `/api/settings/row`, so the choice follows the operator to every
session and machine. A read of them that failed hides none and is named under the table.
Its button sits right after Suggested and is drawn as Suggested is (sd:11198). Each repo row's Adv box,
right before Sug (sd:12570), counts that repo's open advisory items, hidden or shown.
Each is one advisory row, hidden until the box is pressed, as a parked row is: the box opens the rows it counts.
Its rows come from `/api/tasks`, as the Parked box's do: a lane read that failed keeps the box,
and a tasks read that failed shows it as not read, never 0.
The view reads its three documents when it first shows, on each Today read after, and every 30 s while it shows.
A source that was not read is named under the table.
Read again on this view first posts `/api/queue/prs/check` with the items its PR rows show, at most 20 (sd:8375):
the server reads each linked pull request on GitHub and records it as the nightly sync does.
The read that first records a merge writes `PR <url> merged at <sha>` on each open item linking it, here or in the sync.
It changes no status, unless the merge commit's trailer block says `Closes: sd:<item>` and nothing holds the item (sd:8455).
A pull request it could not read, or one merged while its item is open, is named under the table.
The 30 s poll reads only the database.

A live row's click shows its Details with Open item, Show build and Fix (sd:6714).
Up, down, top, hold, release and cancel, a blocked row's Retry and Approve and a running
row's Release post `/api/queue/move`, which runs `sd-ship lane move|hold|release|cancel|retry` and nothing else.
Each write carries the revision, head or claim the view showed, and the verb checks it again under the queue's lock,
so a stale write is refused (409). A failure that is not a refusal answers 502 with an unknown outcome, and the view
reads the lane again. The line above the table says the outcome in the words Needs you uses (pack sd:7315). The full rules are in `queue_screen`'s docstring.
A build run's Cancel asks first and posts `/api/builds/<id>/cancel`; it parks the run's items, so auto-pickup
skips them until Unpark (sd:9222), or blocks the bundle when the reap cannot confirm the stop; a blocked build's Retry
and Send to builder post `/api/queue/builds/retry` (pack sd:6020).
Queue's Last 7 days moved to Metrics' Lane times view (pack sd:7233).

The Timeline view is one chart on one time axis (pack sd:7681): Today's
Landed, Jobs, Briefs (while the Briefs plugin is on, sd:16354) and Live lanes from `/api/now`'s `track`, which carries 7
days of marks, then, while the Activity plugin is on (sd:16359), one lane per Activity kind (Merges, Runs, Reviews,
Commands, and one per plugin page with events, sd:16126) from `GET /api/activity?range=7d`, read when the view first shows
and on each Read again after. The 24h and 7d tiles pick the window the axis,
the marks and the table draw; `?range=7d` keeps the longer one. A kind whose
read failed draws a hatched lane with the reason, even in a window with no
mark. A tick links to its event on Activity, at 7 days when the tile says 7d. The key's Landed counts the last 24 hours.
Under the chart, and under the day ring, a legend shows each mark style drawn now (sd:16283).
Each ring of the day has its own colour, and its legend names every ring, marks or none (sd:16306).
The Builders ring draws the open runs (`builders`) and the ended ones (`runs_day`, sd:16445), a bundle as one arc and
a requeued build as one arc for each run; an ended run says landed, ended, failed, blocked or cancelled, and a failed read of either hatches the ring.

A page that sits under Today keeps Today's views in the rail beside it, as
links (`SHELL_VIEWS` in `/ui/sections.js`, sd:15969).

Pinned views (sd:14637) come after Timeline, one per `pin|` line of
`documents.conf` whose page is served now, which `/ui/sections.js` writes
as `TODAY_PINS` to a signed-in page. Each holds its label, an Open in its own
tab link and, from its first show, the page in a frame sandboxed with
`allow-scripts allow-downloads` and no `allow-same-origin`. Read again
reloads a frame that has shown and reads the page's `Last-Modified` by
`HEAD` for its Written line; a failed read says why there.

## In Help (10)

- [Today](/today): what is going on, then what needs you. Two or more open pr-attention reports are one closed row there; open it for each pull request. From a terminal on the hub, `sd today snooze <row id> --until 2d` snoozes a row and `--clear` shows it again.
  The strip of nine tiles is on Needs you alone. Its Running tile holds the builder runs at Build or Review, the changes in the lane, the late runs and the count landed today. It is amber when a run is past its due time, and a press opens the Queue view.
  Running now, first in the Queue view, draws each open builder run and each lane entry at its stage (Build, Review, Gate, Merge), with the count landed today. A ring holds the share of a run's time left to its due time; past it the ring is dashed with a triangle. N more opens the table under the track, which lists the same rows by due time; Collapse hides it. The Queue's filters do not filter it.
  The Timeline view opens with the day dial: a 24-hour ring, midnight at the top, with bands for meetings (when the Calendar plugin is installed), job slots and builder runs. The hand is the time of the read. Hover a mark to see what it was and, for a failed job, why; launchd keeps the last result only. The rows beside it hold the same facts and are the links; a hatched band was not read, and the key says why. A finished builder run stays on its ring from its start to its end, drawn by how it ended: landed, ended with no landing yet, failed, blocked or cancelled; a bundle is one arc, and a build that ran again has one for each run. Each ring has its own colour, and the legend under it names the ring and each other mark style drawn now; the chart below it has a legend of its own. Beside the chart are five counts: Landed 24h, Landed today (since midnight), Landing, Due this week and Blocked. The chart's Range is 1 hour, Today (midnight to the read), 1 day or 7 days.
  A `pin|<key>|<file>|<label>` line in `documents.conf` adds a view after Timeline that frames that served `*.app.html`; it loads on its first show, reloads on Read again and names when the file was written.
