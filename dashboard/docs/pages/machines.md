# Machines

Machines is at `/machines`, the page of the built-in plugin Machines
(`plugins/machines/`, sd:16361): are the machines well? Four views, each
with its own lamp strip. Overview draws the hub over its satellites, each with its
state and last refresh; Sessions lists this machine's Claude sessions. This
machine holds the machine's areas; Services holds the outside services you
depend on. The badge is the health summary's. `/health` answers the service's
own JSON check to a client that is not a browser's navigation; a browser gets a
404 there.

With the plugin off, `/machines` and `/api/machines` are gone and no page links
there. What [Jobs](jobs.md) and the GitHub plugin's pages read too stays in the core:
`/api/management`, `/api/health/<view>` for theirs, and the two scripts below
(`v2/fleet_routes.py`).

A script draws the views whose panel the document holds and acts only while one
of them shows, so one script serves this page, Jobs and the GitHub plugin's
pages.

## Overview and Sessions

`management.js` (sd:2118) draws Overview and Sessions here and the GitHub
plugin's Repos page: the managed repositories with their review, protection
and runtime columns, the checkouts' git state, sessions, services and launchd
jobs. The ship lane's builds are on Queue's
Overview (pack sd:7115, sd:7217). `GET /api/management`
(`management_screen.document`) builds one document from reads v1 already
makes. Each source is read on its own, so one that fails is a named reason, not
an empty list. Nothing fetches, pulls or calls GitHub: protection is the
nightly collector's reading. Each job carries its last run from the
cron-jobs wrapper's stamp file and the end of its log; a log that cannot be
read is no log, with the reason.
Writes go through the routes the server already answers: job retry and cancel,
service start, stop and restart, and the `sd db repo` verbs, which refuse a
stale revision and, on a satellite, refuse with `HubOnly`.
A repo's page shows its Dependabot consent (sd:3984), the row's `dependabot`
column: yes or no, written with `sd db repo dependabot`. A repo of an owner the sweep allows
and one the sweep denies by name show that rule and no toggle.
It also shows `github_issues` (sd:4840), the policy's `issues` key (pack sd:6849, pack sd:15778): off, read, ask or file,
written with `sd db repo github-issues`; a declaration that does not read shows it unread, with no toggle.
Issue intake beside it is the policy's `issues_scope` key (pack sd:7672): all or mine, written with
`sd db repo issues-scope`; mine lists only intake issues that reach the operator. Open item goes to
the item's row on Tasks. Land on a checkout's row (sd:5104, `land.py`) reads
`GET /api/repos/land/preview`, asks with what would land, then posts `/api/repos/land` with that preview's revision:
one commit per item, a `land/sd-<n>` branch and worktree when the checkout is on its default branch, then
`sd-ship lane enqueue`. Standard setup (sd:5610, `standard.py`) reads `GET /api/repos/standard/preview`, the plan
`sd fleet standard --json` gives, and posts `/api/repos/standard` with its digest. Turning `managed` on opens it with
Manage only or Apply standard; a managed repo's Standard setup row checks it. Alerts the operator turned off stay off.
The classic Jobs and Repos areas were retired in
sd:3402; Services, Sessions and Protection stay as palette screens.
Repos filters through Activity's bar (sd:5504): its segments, the text as a
token, then Clear all; the title line counts its rows while a filter hides some.

## This machine and Services

`health.js` (sd:2115) draws This machine and Services here, Schedules on
[Jobs](jobs.md) and the GitHub plugin's Checkouts page (sd:15977). `GET /api/machines` (`health_screen.document`) lists eight of the
design's nine areas in its order, then Doctor (sd:3393); it leaves out
Attribution (sd:3011). Each has a reader. Three read what the dashboard had: Worktrees (registrations whose
directory is gone, from the fleet child Sessions reads), Ports (`ports_screen`'s reader, which the retired Operations > Ports used, with
its counts and warnings) and Protection (`protection.rows`, drawn as a matrix
with one column per repository and a table carrying the same cells; an unread
repository shows no cell).

Each view is its own read, `GET /api/health/<view>`, or
`GET /api/machines/<view>` for this page's two, and
`GET /api/jobs/schedules` for Schedules, the Jobs plugin's (sd:16360)
(`health_screen.part`): Checkouts (Worktrees, Branches, Missing
checkouts), This machine (`machine`: Disk,
Services, Ports, Containers, Doctor, AWS), Schedules (`jobs`: Credentials)
and Services (`status`). This machine also draws `GET /api/machines/toolbox`, this Mac's
launchd jobs, other agents and drift (Management's Machine view until
sd:11202), less its Containers table. Missing checkouts (sd:13614) lists a
registered repo no host holds: this Mac read live, each other host from the
`checkouts` list in its `machine-health:<host>` reading. The other hosts are
every host the database names: a repo's lane host, and a host with a machine
reading, a build dispatcher's beat or a slot mirror. One with no reading, or
whose reading lists none or is older than its interval, makes the area
unknown. A checkout is a path with a `.git`. One that only a host whose
reading did not read the repo's current registration may hold is listed as
not confirmed on that host. A missing row's
Prune registration copies `sd db repo remove ... --who --reason`, which
previews first and refuses an open item (P3) and a host that holds the
checkout or has no fresh reading (P8); an open item withholds the line. Protection and Security moved to the
GitHub page's Protection view (sd:11202). A view whose read fails marks its own areas unknown
with the reason; no other view is touched. The lamps on top come from
`GET /api/machines/summary` (`health_screen.summary`; `/api/health/summary` while
the plugin is off), which is also the rail badge: it reads the database-only areas now and shows every walker's last
answer with its time, so it never waits on one. A walker with no answer younger
than 60 seconds (the doctor's 10 minutes) gets a scan started in the background,
which the next view read joins. If that scan fails, the area keeps its last rows
marked stale, with the failure and their time; with no rows, the failure is its
error. Worktrees reads the server's fleet snapshot: its
time is when that snapshot's read began, and after a failed refresh the area is
stale with the reason. A stale area's lamp is unknown unless a row is worse.
`GET /api/machines` is every area in one document.

The page declares its views in `window.PAGE_VIEWS` for the shell's view switch,
which owns `#view=<id>`; each view's reader starts the first time it opens. Each
view counts the rows that want you, from the summary; a view with an area not
read shows no count. With no view named the page opens the view an `?area=`
value names, else the page's first. A lamp of another view opens that view with its
area alone. The filters are Activity's bar (sd:5504): Show and State as
segments, Area as a pick, the picked areas and the query as tokens, then Clear
all; an area's title line counts its rows while a filter hides some. State
starts on warning, caution and unknown, so each area leaves out its ok and
queued rows and says how many; with no State pressed every row shows, and
Clear all returns State to its start (sd:7207). A State other than the start
goes in `?state=`; an old `?show=all` link opens with no State pressed. Show
ignored (`?show=ignored`) lists the ignored rows instead of the areas. A
finding's detail is one line in the table; Details carries the row in full.

Dependencies, Security and Credentials read rows nightly jobs stored; the page
calls no service and reads no credential.

- Dependencies (sd:2205) and Security (sd:2206) read the `alerts` the nightly
  `sd shadow sync` stores in each managed repository's `repo_protection` row.
  Dependencies is a row per repository with open Dependabot alerts, a warning
  when one is critical or high or the list ran past its first page; an
  archived repository is left out, and one with Dependabot alerts off is
  allowed and listed in an ok row (sd:5595). Security
  is a row per public repository with open secret-scanning alerts (warning) or
  with scanning off (caution); a private repository is not scanned, by policy.
  A repository whose alerts were not re-read in 48 hours is a caution row.
  The sync reads one page of 100 alerts, so a longer list shows as `100+`.
- Credentials (sd:2203) reads the latest `credentials:nightly` heartbeat that
  `sd db credentials` writes from `credentials-nightly.job`: the GitHub PAT
  (present, accepted, expiry), `gh auth status`, `HA_TOKEN` against `HA_URL`,
  and `claude mcp list`. An expiry lights caution 30 days ahead and warning 7
  days ahead; a heartbeat older than 48 hours is a caution row.
- In all three, a read that failed is an unknown row naming the reason, never
  a count of zero.

Disk and Branches (sd:2202, sd:2204) are read by `health_collectors`, each
inside an 8-second budget; past it the area says it stopped rather than
waited on.

The readers that wait on subprocesses (Disk, Worktrees, Branches,
Ports, Containers, Doctor) run at once, so the slowest decides how long the page
waits, not the sum of their budgets. The registry they walk is read first,
on the request's thread, and handed to them as paths. `PAGE_SECONDS` (13)
bounds the whole document, and the page does not wait for a reader still
running at it. Each area runs one scan at a time: a later request joins a
scan still running instead of starting another, so a stalled mount holds one
thread, not one per refresh. Meanwhile the area shows its last answer under
"Not re-read", or is its error if it has none.

- Branches lists, per registered repository, the local branches
  `origin/HEAD` already contains, the default branch left out. A merged
  branch a worktree has checked out is its own queued row, since
  `git branch -d` refuses it. A repository with no `origin/HEAD`, or one git
  cannot read, is named in an unknown row, never counted as clean.
  Merged worktrees (sd:5105) is one row: the registered worktrees whose
  `HEAD` is the head a merged lane entry names for that worktree. The lane
  squash-merges, so only its entry ties a tree to a merge; a fresh worktree
  at `origin/HEAD` is not one. Each tree says why it stays, if it does: a
  process works in it (`lsof -a -d cwd -Fn`, and no answer keeps every
  tree), uncommitted or untracked files, ignored files other than build
  output and tool caches, or a branch other than the merged one.
  A repository whose `git worktree list` failed is named in an unknown row
  (sd:5120), never read as having no merged worktree.
- Disk draws a bar per volume from `df -kPl` (the data volume and each volume
  under `/Volumes`; local file systems only), with a row for each volume past
  80% (caution) or 90% (warning). It lists the three biggest subfolders of
  the machine's own `sd.bulk_storage_root` (sd:16073), from one `du -k -d 1`
  in what is left of the budget; a machine that names none has
  no row. A local folder `du` cannot finish shows its drive's used and
  free from one `df -kP`, read before the `du`, at the volume thresholds
  (sd:5879): `du` on a 2.1 TB drive does not finish in the 8 s budget. A
  folder `du` cannot finish with no `df` answer, or that is not mounted, is
  an unknown row, and so is a setting that was not read. It finds registered worktrees
  whose `HEAD` is in `origin/HEAD` and that still hold `target/`,
  `node_modules/` or `.venv/`, the rule of 2026-09-25; it reads their
  presence and `git status --porcelain` in each: a worktree with uncommitted
  changes keeps its folders. One more row (sd:16026) lists every registered
  worktree's build folders, merged or not, largest first, from one `du -k -s`
  per folder; a folder `du` did not measure is named with the reason.
- Services lists each long-running user LaunchAgent from `sd services
  list`, with Restart, Start and Stop. A run-once or scheduled user agent shows
  only when its last run failed (a non-zero exit or a failure signal), as a
  warning with its last exit and no controls (sd:5882); a healthy one stays
  off the page.
- Containers (sd:5840) lists each running container: its name, image,
  status and uptime, compose project and working directory, and its bind
  mounts under the checkout root (`REPO_ROOT`, default `~/repos`), so a
  container that holds a checkout shows. It reads the `CONTAINER` lines of
  the one `docker ps` that `machine-setup.sh candidates service` runs for
  Ports; Ports and Containers share that one collection per request. A
  Docker that is not installed, not running or not fully read makes the
  area unknown with the reason, never empty. Like Services it has no lamp,
  only its chip and section. It has no start or stop control.
- Doctor runs `local-machine-setup/machine-setup.sh doctor` in a child process
  with a 180-second deadline and reads its `ok`, `WARN` and `FAIL` lines: a row
  per WARN (caution) and FAIL (warning), then one row with the rest. A run
  without the doctor's closing line, or whose exit disagrees with it, is the
  area's error, never clean. An answer stands for 10 minutes; a failed run
  drops it. The page waits 2 seconds on a run in flight, then says it is still
  running.

This machine has a chooser (sd:9757): this machine, the hub, first, then each
other machine with a stored reading, by host name. The viewer's pick is kept
in the browser. With one machine there is no chooser (sd:11303). Each satellite's scheduled job runs
`sd services list --record SECONDS`, which stores its Disk volumes and
folders and its Services as the `machine-health:<host>` heartbeat; the hub
reads that row and never reaches the machine. A chosen satellite shows only
Disk and Services, read at the reading's time, with no controls and no
build-output rule; a reading older than its SECONDS is stale, and a host
with no reading is unknown. `GET /api/machines/machine?host=<name>` answers it.

Prune registrations, Delete merged and Remove build output run from the page
(sd:3393), behind a confirm that names the registrations, branches or folders.
Each posts `/api/health/cleanup` with the row and its `revision`, a digest of
what the page showed. The server reads that subject again and answers 409 when
it differs, so nothing is written. Then git's own guards hold:
`git worktree prune` keeps a locked registration, and `git branch -d` refuses
an unmerged branch. A registration git could not read refuses the prune. Build
output goes only from a worktree read again just before: the same head, still
in `origin/HEAD`, and clean; a symlink is never followed. A step whose result
is not known answers 502 with `outcome: unknown` and what landed, and the page
reads the view again; a check before a step that could not be read is unknown
too, never a refusal. A write where git or a check refused every step wrote
nothing and answers 400. None of them runs in the shell's bulk. `health_cleanup`
holds the writes.

Remove merged (sd:5105) checks each tree again, then deletes origin's branch
with a lease on the merged head, detaches the tree, deletes the local branch
with `update-ref -d` on that head, and runs `git worktree remove` without
`--force`, which takes its build output with it. Build output is a cache
folder, or `target/`, `node_modules/` or `.venv/` at the tree's top, or a
`target/` or `node_modules/` below it beside the manifest that rebuilds it
(`Cargo.toml`, `package.json`; sd:15861): a `.venv/` below the top, a folder
of such a name anywhere else, or a file of that name, is the operator's and
keeps the tree, unless the repository's `generated` declaration names it
(`sd db repo declare`; sd:15821). The tree stays on disk until
the last step, so a stop between steps leaves it in the next read, and the
next run finishes it. A branch that moved, here or on origin, keeps the tree.
Clean all safe heads Checkouts: its confirm lists every row whose own cleanup
would run, with what each removes, then it posts them in turn, each with its
own revision. A refused row wrote nothing and the run goes on; an unknown
outcome stops it.

There is no Vault mirror area: briefs and base rows have no vault copy (sd:11254, sd:11255).

Attribute, Show biggest, Show use and Inspect listener are CLI lines for Copy,
and Re-check reads the document again. Sync from GitHub posts `/api/shadow/sync`, as
Contributions does, and reads the view again when the run ends (sd:2894).

Snooze, on every row that is not ok, hides the row until the next 08:00, for
1 hour or for 1 week, chosen in its dialog (sd:1896, sd:3450). It posts `/api/snooze`, as Today does, and the
row waits under Snoozed with its time and an Unsnooze until then. A snooze
holds only while the row reads as it did: more alerts, a worse state or another
count shows it again. A snooze read that fails hides nothing and says so.

Ignore, beside Snooze, is a snooze with no end (sd:5470): it posts `until`
`forever`, so only a changed problem or Unignore shows the row again. An
ignored row is not under Snoozed; Show ignored lists it, with its Unignore.

## In Help (220)

- Machines, at `/machines`, built in, off on a new install, and turned on or off in Settings, under Plugins: are the machines well? Overview shows the hub over its satellites, with each one's state and its last refresh. This machine holds one machine's lamps by area: disk, services, ports, containers, doctor and AWS. Services lists the outside services you depend on. Sessions lists the Claude sessions here. Off, no page links to it; Jobs and the GitHub plugin's pages keep their readings. Two GitHub plugin pages hold the rest: Repos, at `/github/repos`, has each repository's settings; Checkouts, at `/github/checkouts`, has the worktrees and branches, and its Missing checkouts lists a registered repo no host holds, with its `sd db repo remove` line, withheld while an open item names it, and a checkout a host's last reading cannot confirm.
