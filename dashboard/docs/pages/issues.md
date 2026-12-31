# Issues

The page is called Tickets, and it is a built-in plugin (sd:16363), in the
pack's `plugins/issues/`. Turned off in Settings, under Plugins, its page, its
read, its writes and its script answer 404 after a restart. The core then draws
no link to it: no ticket count on an area page, and no `issues.categories` row
in Settings, whose names stay. The GitHub plugin's page keeps Sync from GitHub,
which reads the core's `GET /api/github/sync`. The issue reads were under
`/api/github/issues` before; that address answers 404.

Issues is at `/issues` (pack sd:7682), in the rail's Work group after GitHub,
in two views: Your issues and Issue Intake. They were GitHub's Your issues
and Intake views until pack sd:7682; an old `/github#view=issues` or
`#view=intake` address, or Today's `#view=issues`, opens here with its query.
Both views keep Hide and Hidden, and Sync from GitHub, as on GitHub.

Your issues (sd:4628) lists each repo's open Jira and GitHub issues assigned
to or filed by the operator, and their GitHub issues in other repos, which
Pull requests listed until sd:5899. It folds in the open Jira tickets and
GitHub issues the operator filed this year that no issue source lists
(`issues.with_filed`, Contributions' Filed view until sd:11305); a tracker
that did not read is a row naming it. Its State filter adds their GitHub
issues closed in the last 7 days; closed Jira issues are not read. Issue Intake (sd:4840) lists each `policy.issues` read or ask
repo's open third-party issues no item carries; File as item posts
`/api/items` with the issue's `github:<owner>/<repo>#N` ref. Both are one read,
`GET /api/issues` (`issues.document`, `issues.intake`), made when either
view first shows and on Read again. A failed read is a row naming it, never an
empty list. An issue row of either view opens its Details (sd:5877): key,
title, state, tracker, assignee, reporter, opened and updated, and the item
filed under its ref, from the `shadow` row `sd shadow sync` stored; no tracker
is called. The sync stores no labels, priority or description, and Details
say so. Its actions are Open in Jira or Open on GitHub, and Open item; an
Issue Intake row keeps File as item.

Your issues groups its Jira rows by local category (pack sd:7708), one
group open at a time, as GitHub's Pull requests group by repo; Uncategorized
is the last group, and GitHub rows stay ungrouped above the groups. The
view's head links Settings, whose `issues.categories` box lists the names one
a line (sd:11204); a group's Rename and Remove change
it, and Remove leaves its issues uncategorized, with Undo. Set category, on a
Jira row's ⋯ menu, and the Category field in its Details put an issue in a
category or clear it, with Undo. The names are the tags of one view row,
`issue:categories`, and a row's category is a tag on its own view row, the
store Hide writes; `POST /api/issues/categories` saves the list and
`POST /api/issues/view` with `category` sets a row's. Nothing is
written to Jira. A view store that does not read groups nothing and says why.
With the Jira plugin off (sd:16365) no Jira row, category or link to the
categories shows, and the names stay.
The table keeps no column sort or filter, since a sort would split the groups.

## In Help (70)

- Tickets, at `/issues`, built in, off on a new install, and turned on or off in Settings, under Plugins: Your tickets, the GitHub issues and Jira rows assigned to you, filed by you or watched, and Ticket Intake, the issues to file as items, in pages. A bulk action reaches only the picked rows on screen: a filter, another page or another group drops a pick. Off, no area page counts or links to tickets, Settings lists no ticket categories, and the names stay.
