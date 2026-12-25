# Management

Management is at `/management` (sd:2118): the managed repositories with their
review, protection and runtime columns, the checkouts' git state, sessions,
services and launchd jobs. The ship lane's builds are on Queue's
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
Schedules and the Deploys services table moved to Health > Jobs and Health >
Machine (sd:11304); Deploys links there, and an old `#view=schedules` link opens
Health > Jobs.
