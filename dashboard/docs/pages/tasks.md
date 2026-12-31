# Tasks

Tasks is the second page, at `/tasks` (sd:2124): the rows v1 `/backlog` reads,
as a board, an Eisenhower matrix and a list, filtered by kind and repo (two
comboboxes, sd:3441), priority and due. The board's Done column holds only items done in the 7 days before the read
(`status_since`, sd:5305); the list keeps every done item. `GET /api/tasks` (`tasks_screen.document`) gives each row its revision
and the statuses the library allows it. `GET /api/tasks/<id>`
(`tasks_screen.details`) splits the `sd task show --json` reading into status
history and notes, and adds the item's builds and its external context. A
command that runs posts to the route v1 already answers, and its toast comes
after the write lands. The Details edit the title, description, status, priority, due date, repo and
quadrant in place (the description saves on leaving it, sd:3467), each change one write with its toast (sd:3439); a field the
row cannot take is off with the reason. A card's priority and due date are
dropdowns that make the same writes; Pick a date opens Edit (sd:3440). Status, priority, due, repo and recurrence edits
carry Undo; resolving a followup note and cancelling a build ask first.
The Area select (pack sd:8021) sets the item's own area, Personal, a plugin's area or a realm (pack sd:8062), or
clears it with None, as `sd task edit N --area <area>` and `--clear-area` do; it asks first, and its Undo sets the
area back.
Completing a repeating task asks first and names the outcome (sd:2250): the next
occurrence's date, or that sd sets it, or, for a rule sd cannot walk, that the
series ends, on the danger button. The page reads through the shell's reader,
`read.js` (sd:2484): a landed write rereads, a row the read no longer lists runs
no command, and a failed reread keeps the rows and says the write landed.
Tasks queues no runs since the runner stopped (sd:3041). A build's Cancel
posts `/api/builds/<id>/cancel` with the revision the Details read.
Every page opens an item at `/tasks?row=<id>` (`shell.itemHref`, sd:3526); an
item the read does not list, a quiet report or one done before the week,
opens in its Details all the same (sd:5462). A learning row moved to a Documents
view (pack sd:6262) is not listed, under Parked either; its Details say so.

A vault base row (sd:3977) also carries its `base` (`fields.kind`), `stage` and `score`; other rows have none.
The Base filter and the list's Stage and Score columns show once a row has a base; Score sorts highest first.
A base row's Details show its stage select, declared fields and body.
`POST /api/items/<id>/stage` and `POST /api/items/<id>` send a base row to `records.edit_row` under its kind's rules;
every other row keeps its handler.

The item's own page draws the document's `preview` as a Preview panel (`preview.panel`, sd:16350): the
item's switch, its addresses, its size, its slices and its controls. It is `null` for an item no switch and no `preview` declaration names
that Start preview cannot name either,
and for every item while preview mode's own switch, 15925, is off.
Its size (sd:16351, `preview._size`) is the lines, paths and commits the item's open and unlanded branches have over main, the slices
that wait for review, the last landing and that landing's lane time. In a team's repository it also names the pull
requests that wait for a reviewer; a GitHub sync that was cut leaves that figure unread. The seeds beside `preview.LINES` make it big or too big; a figure that did not read is
named, and then the size is never fine. A run's branch that landed outside the lane and was deleted waits no longer once main holds the tip
its run ended at, or its lines in commits that name the item (`preview._landed_by_hand`); a run with no recorded tip stays waiting.
Its four controls (sd:16352) post `{item, action}` to `/api/tasks/preview` (`preview.request`), which works the write out again from the rows at
the press. `start` and `stop` write the `preview` declaration of the item's repository; `on` and `off` write the live `sd.preview` row, `on` only where
the policy mode of every repository of the item is `managed`. One that no longer applies answers 409 and writes nothing. A preview server offers
none. No control gives an `sd` line: `sd db repo declare` and `sd config set` replace the whole row, so a copied line would undo a change made since.
The first turn-on of 15925 itself has no panel yet: use Settings.

An item's Experiments field (sd:4639) shows its designation for the team experiments database (pack sd:3982).
It is the Experiments plugin's (sd:16364): off, the item shows no such field, and a published row keeps its link.
`POST /api/project/items/<id>/experiment` sends the values `sd task edit <id> --experiment` takes to `projection.designate`;
a pack without the projection turns the field off. Published links the row once a drain records its URL.

Waits on (pack sd:9570) lists each item `sd task edit <id> --blocked-by` named, with its status and repo, read-only.
An item that waits on nothing shows no section.

v1's `/backlog` screen was deleted in sd:2622, and its redirect to Tasks in
sd:11307: `/backlog` and `/classic/backlog` are 404s.

Realm sub tabs (sd:6263; sd:5753 had made Realm a filter) narrow every layout to the rows of one realm or place:
Each realm `dashboard.realms` names (Work, the first tab, opens), Personal, or a plugin's area (an unknown `#view=` or `?realm=` opens Personal), and each tab carries its count of open rows (a done or cancelled row is listed, not counted, sd:8018). The filters
apply inside each tab. Each row carries `realm` from `places.realm_of` and `area` from `places.area_of`, the item's
own area. The area pages' Tasks views use the same rule: the items of the checkouts the area's plugin names in its
`repos` key (sd:16355), and those whose own area it is. A report is in no area's Tasks. An item's own
area, set with `sd task edit N --area <area>` and cleared with `--clear-area` (pack sd:8010), wins over that rule: the
row carries `area_set` and sits in that area's tab alone. The areas are personal, each plugin's and each `dashboard.realms`
id, read when the edit runs (pack sd:8062), so a Work repo's task tagged personal sits in Personal alone; a tag whose
realm has no tab falls back to the repo rule. A row whose realm
has no tab, a report or a row read without a realm list, sits in Personal, so pack sd:7216 dropped the All tab. The shell
keeps the tab as `#view=<id>`; a `?realm=<id>` link shows that tab, and an old `#view=all` opens Personal.
Today's and Metrics' drilldowns count every realm and link `?realm=all`: the list holds every realm's rows, no tab is
current, and the head says All realms. A filter keeps `?realm=all`; picking a tab leaves it.

Personal, and each area whose plugin declares it of type work (sd:16132), carry Run sweep (sd:5096, sd:5097) in their subhead, with the realm's last run.
It posts `/api/tasks/sweep {"realm"}`, which has the mail plugin start the sweep in the background, one run per realm
(`sd_mail_sweep`, sd:13652; with no `mail` plugin registered the subhead says so and Run sweep is off); a second start of a running realm is a 409. The run reads that realm's Google account, mail and Drive,
and for Work also Notion, Jira and GitHub; it files a `<day> - Work sweep` or `<day> - Personal sweep` brief and sd
followups, and saves Gmail drafts. It sends nothing and commits nothing. Its filters are the
`sweep.<realm>.*` settings in the workflow database, which Settings edits under Sweeps (sd:5109); `/api/tasks`' `sweeps` and `GET /api/tasks/sweep/status` read each realm's last run.
Each source keeps its own checkpoint: a done run that could not read one says "not read: jira", and that source
is read again from its older time next run.

## In Help (50)

- [Tasks](/tasks): every item but the ideas and followups Decide lists, with its notes, status and controls.
  Each item has its own page at `/items/<n>`; an old `/item/<n>` link opens it there.
  A preview item's page also shows a Preview panel, once preview mode's own switch (`sd.preview` names 15925) is on: whether the item's switch is on, the address of each repository's preview, its size, and its slices: building, in the lane, waiting or landed.
  Its four controls change one row each. Start preview names the item in its repository's preview, and Stop preview takes it out; Health's Services starts and stops the preview itself. Turn on for everyone and Turn off ask first and name each page, route and job. A page shows or hides once the dashboard restarts, and the panel gives the line until then. Turn on for everyone needs a started preview, and every repository of the item under the managed policy.
  Size counts what is not on main yet and says Fine, Getting big or Too big, with what to do; it blocks nothing. It is Not known while a figure did not read. An open preview item that is not Fine has a row in Today's Needs you.
  Its Details' Apply proposals queues a skill review's proposals as one build; Run registered command runs a `commands.yaml` entry on the item, its output in Activity while that plugin is on.
  Add note there writes a comment, action, question, decision or proposal, and Resolve closes one; a note typed in Capture is a comment.
  A note that starts `claimed:` is refused while another session's claim, under 24 hours old, holds the item, as `sd task note` refuses it.
  Move to takes an optional reason, recorded on the move; a Done on a task whose branch has no recorded merge needs one. Priority's "not recorded" clears a priority.
