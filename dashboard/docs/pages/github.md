# GitHub

GitHub is at `/github` (sd:5781), in the rail's Work group, in four views.
They were Today's GitHub and Issues views until sd:5781; an old
`/today#view=github` address opens here with its query. Its views are Pull
requests, Dependabot, Tracked and Protection. Protection (sd:11202, Health's
GitHub view until then) is `GET /api/github/protection`: branch protection per
registered repo and secret scanning per public managed repo, from the stored
sync. The page's rail badge counts its findings and each repo with open
Dependabot alerts: warning for a critical or high one. The alerts themselves
show only in the Dependabot view. A row snoozed or ignored on Machines stays
hidden; the Snoozed list under the view restores it with Unsnooze or Unignore.

Pull requests (sd:5608) lists the operator's open pull requests, and those
merged or closed in the last 7 days, from `GET /api/today/github`
(`today_github.document`), which reads only what `sd shadow sync` and the
Contributions collector stored. It is one table, 25 rows a page (sd:5899),
grouped by repo with one group open at a time, as Today's Queue is
(sd:7664): the first group, or the selected row's, opens on load.
Show mine, the default, keeps rows assigned to the operator or opened by
them; Show all adds the rest. State open, the default, hides merged and
closed rows; with closed shows them. Ticket's no ticket (sd:16098) keeps the
operator's own pull requests that close no issue and name no Jira issue the
database holds, in title, branch or text; one whose text or closed issues no sync has read is counted, not listed. A plugin sets where one is needed: `<plugin>.owners` lists
GitHub owners, `<plugin>.exempt_repos` the repos of theirs that need none.
With no such setting the control does not show. A pull request row opens its Details:
Open on GitHub, Open item, Adversarial review, Copilot review, Merge
(sd:5668) and Close original (sd:5669), each through the routes the README
names.

Your issues and Intake moved to the Issues page (`/issues`, pack sd:7682);
an old `/github#view=issues` or `#view=intake` address opens there with its
query, while the Tickets plugin is on. See `issues.md`.

## In Help (60)

- GitHub, at `/github` from the GitHub plugin: your pull requests, open and recently merged; No ticket keeps yours that name no issue, for the owners a plugin's settings list. Contributions, Dependabot, Tracked and Protection are its other views. Its merged and closed rows are counted on Metrics, under Settled.
