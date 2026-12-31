# Help

Help is at `/help` (sd:10917), the last entry of the rail's Fleet group (`g f`).
It answers two questions: what to say to a session, and how the fleet works.
`GET /api/help` (`help_screen.document`) reads files and settings and writes
nothing.

The phrase table comes from the "Operator runs" list in
`skills/sd-next/SKILL.md`. Each row is one quoted phrase, its description in
parentheses, the `Budget:` line of the reference file the list names, and
whether the run queues work. A new run in that list shows with no page edit.

The rest of the page is `sd_dashboard/v2/help.md`: `## ` sections of
paragraphs and `- ` bullets, with `code` and links to dashboard views (a path
that starts with `/`). Two tokens put live values in the text:

- `{live:<name>}` reads one of `help_screen.LIVE` now: `machine_cap`,
  `load_cap`, `load5`, `gate_slots`, `threat_model` (the `threat-model` key of
  the pack checkout's `CLAUDE.local.md`) and `hub_pin` (the system
  checkout's `hub-pin` tag).
- `{item:<n>}` reads that item's status and title, such as the pause item.

Two more put a list in, so two branches that add a page do not edit one line
(sd:16538). `{pages}` is the text under each `## In Help (<place>)` heading of
the files in this folder, by place. `{parts}` is the built-in plugins, from
the pack's `docs/_parts/`, which the documentation site draws its own lists
from. A new built-in plugin adds its file in both folders.

A value that does not read shows "unknown" with the reason, and the head
names it. An unknown token, a link off the server, or text before the first
section is a problem the page names; the test suite fails on each.

Gap from the item: each satellite's last follow run is not read; the page
links Reports, where a failed follow files a report.

## In Help (290)

- [Help](/help): this page.

## In Help (300)

- Feedback, at the foot of the sidebar on every page, files what you type as a private task in the repository of that page's code.
  It adds a snapshot unless you clear the box: what you could see on the page at the press, and nothing hidden, no closed dialog and no password. An upload link, a sign-in address or code and a command that holds a token show as "[credential, not copied]"; one inside a note or a log you had on screen is copied as you saw it. The task's Details show it at the window's size, scaled to fit, on the machine that filed it. Nothing deletes a snapshot.
  Open a public issue instead opens the repository's new-issue page; it carries no snapshot.
