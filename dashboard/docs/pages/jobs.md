# Jobs

Jobs is at `/jobs` (sd:15977): what runs on a schedule, and what each run said.
It is a built-in plugin (sd:16360), in the pack's `plugins/jobs/`. Turned off in
Settings, under Plugins, the page, its reads and its files answer 404, the
sidebar has no Jobs entry, and no core page links it. The jobs still run and
still file reports, which Today and an area page list with their commands: the
Acknowledge, Reopen, Retry and Cancel routes are the core's, as are the scripts
those pages share, `health.js` and `report-details.js`, and the
`dashboard.report_families` setting. Fix on an expired login is then off, as its
Sign in is on Schedules; `sd plugin add jobs` turns the page on again.

Its views are Reports, which opens first, Schedules, Facets and Cadence. Each is drawn
by its own script, which adds the views whose panel the document holds, reads
when its view first shows, and leaves the address, the keys and Details to the
view on screen. Each view has its own lamp strip. Reports owns the page's badge
and the count in its head, so it reads when the page opens.

## Schedules

`#view=jobs`, `health.js` over `GET /api/jobs/schedules`: the launchd calendar
jobs with Run now, Cancel, Show log and Print, and each job's last seven local
days from its log; a job's Details link its reports. Under it, Credentials, the
logins the jobs need. [Machines](machines.md) has the areas, the filters, Snooze
and Ignore, which this view shares.

## Facets

`#view=facets` (sd:16400), `job-facets.js` over `GET /api/jobs/schedules`: a row
per installed job and a column per facet a standing job should state. They are
the ROCKETS seven (responsibility, operations and scope, cadence, key result,
engagement, term, status), then failure handling, spend limits and proof.
`lib/sd_db/job_file.py` reads the job's file as text and never runs it;
`job_facets.py` turns it into facets. launchd gives the cadence and the status.
Two header lines in the file are facets of their own:

    # Done when: <what a good run leaves behind>
    # Review by: YYYY-MM-DD

A facet is stated, a gap (a dashed box), something to look at (`▲`, `■`), or not
read (`▨`, with the reason). The line per facet counts the jobs that state it
and lists the others. `?kind=ai|script`, `?show=gap|look`, `?facet=<id>` and
`?q=<text>` open the view filtered, and the first three open it from a link with
no `#view=`. The read sends counts and MCP server names, never a prompt or
a tool rule. A model or a limit inside a script that a job starts is not seen.
The reader takes plain settings only (sd:16539): `NAME=value` on its own line,
with a trailing comment, `export` or `unset NAME`. A file with any other shell,
such as `$( )`, a backtick, a `case` or `A=1; B=2`, states only the comments
above that line; each other facet is not read, with the line's number. A
`JOB_COMMAND` is read where it is one plain command. In a list, a pipe or a
redirection, behind `env`, `timeout` or `sh -c`, or with a variable outside
quotes, its scope, spend and proof are not read, and Speaks says so. A
command's limits are the flags of its agent's own words, and an agent command's
proof is "not known": only a prompt's `JOB_RESULT_OK` states one. A file whose
settings the runner refuses says `refused`. Speaks names `SD_REPORT_ATTENTION`
only where the job prints it, and `notify.sh` only where the job runs it. A
facet or a job that the answer does not hold whole reads "not read", and the
other rows stay.
The view writes nothing.

## Cadence

`#view=cadence`, `cadence.js` over `GET /api/briefs`: a lane per brief source, a
tick per brief, over 24 hours, 7 or 30 days, and the same as a table. A tick or
a source opens on Briefs. With the Briefs plugin off there is no such view
(sd:16354).

## Reports

`#view=reports` (sd:2121): job-family lamps, the report ledger with filters, and
Details with a line diff against the job's previous report. The seven-day
cadence feeds the lamps and a report's Last 7 days; the ledger's head links
Schedules. A family lamp filters the ledger. A `?job=`, `?status=`, `?fam=` or
`?day=` link opens this view.
`GET /api/jobs`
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
`/api/jobs` through the shared reader, `read.js` (sd:2487). The filters are
Activity's bar (sd:5463): Status as a segment with its counts, Job and Day as
picks, a lamp's family and the query as tokens, then Clear all; the count sits
on the title line. The Job pick
lists every job the reading names, with or without a report (sd:2430).
The bulk bar acknowledges picked reports one by one. A clean run files no
report since the quiet-run rule, so the page has no clean preview or batch;
`sd reports acknowledge --all-clean` stays a CLI verb.
Retry posts the job route, as Schedules does. The old Reports area was
retired in sd:3402; the Resources views moved to Machines, Repos, Notes and Tasks in pack sd:7527.

## In Help (240)

- Jobs, at `/jobs`, built in, off on a new install, and turned on or off in Settings, under Plugins: what runs on a schedule, and what it said. Off, the runs still file reports: Today lists the open ones with Acknowledge, and a failed job with Retry. Reports lists the job reports and alerts, newest first, with Acknowledge. Schedules lists the scheduled jobs with their last 7 days, Run now and Cancel, and the credentials they need; a routine job's Details show its prompt, its stage, Edit routine and the prompts it replaced; Pause routine and Resume routine move the stage, and a paused routine's runs skip. Facets shows what each job states about itself, a row per job: what it owns, its scope, cadence, key result, when it speaks to you, its review date, status, time limit, spend and proof. A dashed box is a gap; press a facet's line to list the jobs where it is open. Cadence draws a lane per brief source with a tick per brief, so a quiet day shows.
