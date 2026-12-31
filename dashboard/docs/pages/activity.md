# Activity

It is a built-in plugin (sd:16359), in the pack's `plugins/activity/`. Turned
off in Settings, under Plugins, the page, its reads and its files answer 404
after a restart, the sidebar has no entry, Today's Timeline draws none of its
lanes, and Tasks names no Activity after Run registered command.
`sd_dashboard/activity_screen.py` stays in the core, as Notes reads its merges,
and so do the job retry and the reconcile this page posts.
A command's output is `GET /api/activity/executions/<note>?offset=`; the older
address, `/api/executions/<note>`, answers 404.

Activity is at `/activity` (sd:2111): one timeline of the last 24 hours, as an
annunciator and a ledger banded by hour. Its lane per kind moved to Today's
Timeline (pack sd:7681), so Activity has no Cadence view. `GET /api/activity`
(`activity_screen.document`) reads only what the library already records:
merges are the delivery notes `sd-ship` writes, runs are runner builds
and launchd jobs placed at their log time, and commands are the execution
journal v1 Operations > Commands listed, older records too for the "All read"
range; palette and runner runs alike (sd:2183). Reviews are the review each
merge carried, read from the same delivery note's `review_selection` and
`review_clearance` (sd:2211); a review fewer readers answered than were asked says
so, as "1 of 2 asked" (`asked_reviews`, sd:15852). Clean or advisory is ok, blocking findings whose
dispositions were accepted are a caution, and a merge with no review record is
counted, not drawn. A review that never reached a merge is not recorded, and a
review's time is its merge's. The design's deploy and mail kinds are left out:
no repository records deployments, and the operator ruled out a mail reader
(sd:2212). A kind whose every source failed to read draws a hatched lamp,
unknown rather than zero. Each plugin page with an `events` read (`Page.events`,
sd:16126) adds one kind, named after the page, with its lamp, filter and count;
the document lists them in `pages`. That read runs in a thread for 5 seconds at
most: one that raises or takes longer is a hatched lamp with the reason. Rows
with no usable time or an unknown state are left out, and a note under the
timeline counts them. `?range=7d`, from Today's Timeline at 7d, reads
7 days and shows as a removable token; a range press or Clear all reads the
24 hours again. The rail badge counts the 24 hours either way. The timeline's filters are one bar: state
and range as segmented controls, a Repo list that filters as you type, and the
picked kinds, repos and query as removable tokens, then Clear all; the lamps
filter by kind. The shell draws that bar for every table page
(`shell.list.fbar`, sd:5463); the count sits on the Timeline title line. Job retry posts the job's revision
and asks first after exit 127, command not found, naming the exit (sd:3392). Its toast says "Retry
started" only when launchctl accepted the request; a refusal names launchctl's
message, and a timeout or a lost answer says the outcome is not known, as
Schedules words it (sd:3391). Show build runs `sd builds get` through
`/api/actions/run` and Details shows its output (sd:6682). Show output reads the
execution record, page by page past 64 KiB (sd:2416). Reconcile, on an
unfinished palette record, posts `/api/palette/<note>/reconcile`, which observes
the target and never replays the command (sd:3391). With Show output it takes
over v1 Operations > Commands, which sd:3402 retired. The page reads through
the shell's reader, `read.js` (sd:2489): a landed write rereads, and a failed
reread keeps the rows and says the write landed.

## In Help (230)

- Activity, at `/activity`, built in, off on a new install, and turned on or off in Settings, under Plugins: merges, runner work and jobs of the last 24 hours. Off, the Timeline on Today draws none of its lanes, and a registered command's output has no page. A plugin page that reports events adds a lamp and a filter under its own name, and a lane to the Timeline on Today; a hatched one was not read, and the page says why. Its Landed wall draws what landed on each day of the last 53 weeks, a square a day: press a day or step with the two arrow buttons, then Show its items; the Area pick narrows it, and the days fold out as a table. Its Day view draws one day's runs on a time axis, a lane per repository and a bar per build from its start to its end: a bar opens its item, a line marks a run's due time with hatching past it, and the arrow buttons step back up to six days; the runs fold out as a table.
