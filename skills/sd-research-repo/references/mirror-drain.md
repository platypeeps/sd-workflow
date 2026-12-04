# Draining mirror requests

Step 8 of the sd-research-repo workflow, for a document that publishes outward.

For a document carrying a `notion=` or `drive=` key, `render` left a request
in `~/.claude/pending-mirror-syncs/`. Drain it: read each JSON file, mirror
the request's `content` to the container the request names — through the Notion
connector for `destination: notion`, the Google Workspace connector for
`destination: drive` — in the shape `references/conventions.md` gives.
A request that names an existing page or file updates that one. A request
that names none looks in the container for a page carrying this document's
title, adopts a match, and creates one only when nothing matches. The
created id is then written twice, in this order: into the request file, then
into that document's `notion=` or `drive=` entry in `research.conf.py`, as
`page=` for Notion and `file=` for Drive. Run `sd-research-kit delivered`
only after both writes succeed; it removes the request only while the file
is still that generation, so a render that queued newer content while the
drain ran keeps its request. A request naming `item=` needs `--url`, and a
non-zero exit leaves the request: report its reason. Never delete the request by hand. If the second write fails, report it and leave the request
in place carrying the id; the queue still says work is owed, and the next
drain updates that page instead of creating one. A `notion=True` designation
is amended into `notion=dict(page="<id>")`; a `None` or `False` one enqueues
nothing, so no drain reaches it. The contract's drain steps say which
interruptions are covered and which one is not — read them before draining
by hand. Then record the page or file in the repo's README table. A request
whose handling restrictions forbid an external mirror is reported and left
in place, never drained.

A `notion-row` request, `sd-item-<n>.notion-row.json`, is an sd item's row
in the team experiments databases, not a document. Drain it only by the
publication contract's `notion-row` block: `sd-research-kit project` first,
then `project --plan` for each request, `project --writing` just before
a create call, writing exactly what the plan prints; never by the
document steps above.
