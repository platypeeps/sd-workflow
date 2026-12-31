# Places

A realm place is at `/places?realm=<id>` (sd:5663): the page of a realm in
`dashboard.realms` whose id is also a family key in
`dashboard.report_families`. Both are setting rows on Settings, so the
repository names no realm. The rail lists each realm place under Places,
after the plugins' areas, with its family's icon and no `g` key. A realm whose
line or family line did not read gets no entry. `/ui/sections.js` carries
the realms as `SHELL_REALMS`, each with `place`, the family's icon or null.

The page has an Overview, then an area page's Tasks, Briefs and Reports
views (`places.js`, `places.py`). `place.js` names the page after the realm
and points each view at `GET /api/place/<id>/overview`, `/tasks`,
`/briefs` or `/jobs`, read only when shown. With the Briefs plugin off the
Briefs view and the Overview's Briefs link are not drawn (sd:16354), nor its
Ideas and Followups links with Decide off (sd:16357), nor its Reports link
with Jobs off (sd:16360):

- Overview (sd:6162, sd:6164): the realm's tiles from
  `<config>/project-dashboard/place-tiles.conf` (`place_tiles.py`;
  `place-tiles.conf.example` is the template). A tile is an app or a site:
  Visit opens its link in a new tab, and each read asks the link once and
  says whether it answers. Each `act` line is a button with its last run:
  running, done with its exit code and output, or not known. A button posts
  `POST /api/place/tiles {realm, tile, action}`; the server runs only the
  command the file names, so the page never sends one. A tile whose folder
  is not on this machine shows why, and its buttons run nothing.
- Tasks: the open items `places.realm_of` puts in the realm, the rows of
  Tasks under that Realm.
  Under them, Issues (sd:6164, `places.realm_issues`): the open GitHub and
  Jira issues Issues' Your issues reads (`/api/issues`) whose repo
  the realm owns, each with its source and a link to its tracker. An issue
  outside the issue sources counts by its registered checkout; an upstream
  one stays off, and with the Tickets plugin off none lists. An issue Hide hid (sd:6175) stays off until Show hidden.
- Briefs: briefs whose repo a glob of the realm matches, and briefs whose
  series, lower-cased with spaces as hyphens, names a job of the family.
- Reports: reports of the family's jobs, from the newest 200.

A realm that neither the list nor a plugin names, or a family list never
set, makes the view unknown with the line to add, such as
`family|acme|Acme|map|<job>,<job>,...`. A realm or family list that
did not read is `error`, never an empty list. The id Tasks reserves for
every area, `all`, answers 404. Without `?realm=` the page lists
the realm places. Only the Overview buttons write; a brief's Details carry
the Briefs page's commands.

Open | All (sd:5752): Tasks, Briefs and Reports show their open rows; All
adds the week's done tasks (`places.task_rows`, the Tasks page's bound), the
seen briefs or the acknowledged reports, and the address keeps it as
`?tasks=all`, `?briefs=all` or `?reports=all`. Each row's act is its
acknowledge: a task's Done (or Done → next occurrence for a repeating one), a
brief's Seen, a report's Acknowledge, each with Undo. Seen is Today's mark,
the snooze `today:brief:<stem>` held until the brief's text changes, so a
brief seen here or on Today is seen in both; Not seen clears it.

## In Help (190)

- An area's own page, from the plugin that stands for the area: Overview, Tasks, Briefs and Reports, and any view the plugin adds, such as Votes or Phone line. The plugin's `<prefix>.repos` setting names the area's checkouts.

## In Help (270)

- [Personal](/places?realm=personal), under Areas: what no plugin's area claims: its apps and sites, and links that open Tasks, Ideas, Followups, Briefs, Reports and Tickets with Personal picked.
