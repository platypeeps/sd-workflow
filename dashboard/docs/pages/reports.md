# Reports

Reports is at `/reports` (sd:2121): job-family lamps, the report ledger with
filters and saved views, and Details with a line diff against the job's
previous report. The seven-day cadence feeds the lamps and a report's Last 7
days; its table moved to Health > Jobs (sd:11304), which the ledger's head
links, and an old `#view=cadence` link opens there. A family lamp filters the
ledger.
`GET /api/reports`
(`reports_screen.document`) gives the newest 200 reports v1 lists, the launchd
jobs, and each job's runs per local day, read from its `cron-jobs.sh` log. A
day the job's calendar leaves out is not scheduled. The families come from
the `dashboard.report_families` setting, edited on Settings (sd:5109), one
`family|<key>|<label>|<icon>|<job>,<job>,...` per line. Without it no family
lamp is drawn and every job is listed under "Other jobs".
A family lamp follows each job's own last scheduled run before today, however
rare; a job whose last scheduled run the log does not hold makes it unknown.
Acknowledge posts v1's route with the report's revision. It is off while an
open followup holds the report. Its Undo posts `/api/reports/<n>/reopen` with
the revision the acknowledge answered; `reporting.reopen` moves the report back
to the status it was acknowledged from (sd:2395). The page reads
`/api/reports` through the shared reader, `read.js` (sd:2487). The filters are
Activity's bar (sd:5463): Status as a segment with its counts, Job and Day as
picks, a lamp's family and the query as tokens, then Clear all; the count sits
on the title line. The Job pick
lists every job the reading names, with or without a report (sd:2430).
The bulk bar acknowledges picked reports one by one. A clean run files no
report since the quiet-run rule, so the page has no clean preview or batch;
`sd reports acknowledge --all-clean` stays a CLI verb.
Retry posts the job route, as Management does. The old Reports area was
retired in sd:3402; the Resources views moved to Management, Notes and Tasks in pack sd:7527.
