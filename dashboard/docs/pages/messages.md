# Messages

Messages is at `/messages` (sd:11382): the original messages the Slack
watchers read, one group per watcher on the watch list. The list is the
setting row `dashboard.message_watchers`, one name per line, on the Slack
view of Settings.

It is a built-in plugin (sd:16113), in the pack's `plugins/messages/`. Turned
off in Settings, under Plugins, its page and its reads answer 404 after a
restart, and `sd reports messages` refuses; its rows and settings stay.

Slack, in `plugins/slack/`, is a built-in plugin of its own (sd:15850) with
no page: it feeds Messages. A plugin feeds it with `Page.messages`
(`docs/plugins.md`, Feed Messages), and `GET /api/messages` joins the
answers: `watchers` holds every group with its `source`, and `sources` each
plugin's `name`, `list`, `problems`, `mentions` and `digest`. With no source
on, the read's `state` is `unset`; a source that failed makes it `partial`,
or `down` when none answered, and `reason` names it. With Slack off,
`sd reports messages` refuses too.

A line under the heading links the newest Slack Daily Digest brief
(sd:13441), the routine brief `<YYYY-MM-DD> - Slack Daily Digest`, at
`/items/<id>`, marked new while unread. With none filed, no line shows.
Slack gives it as `digest`: `{item, date, new}`, or null.

Slack (`sd_db.messages.read`) gives each group its summary,
the one the watcher keeps, its read mark, how many messages are new, every
new message up to 300 (oldest filed first) and its newest 50 read ones.
New means filed after the read mark, whatever the sent time. A group
with new messages opens; its summary comes
first, then its threads, newest first, each reply under its first message.
The operator's own messages show as You.

Mark read posts `/api/slack/read` with the group's `mark`, the newest
new message the page shows, so it clears no message the page did not show.
The mark is a `view` row keyed `messages:<watcher>`, a message row id of
that watcher; an older mark moves nothing, and any other number is refused.

A watcher files a run with `sd reports messages add FILE`, a JSON object:
`watcher`, `summary` and `messages`, each with `id`, `text`, `at` (with a
zone) and optionally `thread`, `author`, `own` and an `https://` `url`.
One bad message refuses the run; a message filed before adds nothing.

Mentions me (sd:11997) shows only the messages whose text or author names
the operator: a name on the setting row `dashboard.operator_mentions`,
one Slack handle, user id or display name per line, matched as a whole
word in any case. The read lists each group's newest 300 such messages,
read or not, matched before the limit, so plain unread messages hide no
mention. The match reads a group's newest 10,000 messages by the time sent
(sd:15861), so an older mention is not listed: no
message is ever deleted, and a read of every one grew with the table. A
group with more says "in its newest 10000 messages" beside its count.
The view is read-only: Mark read shows with the filter off.
With no names listed, the page links to Settings instead of the chip.
Followups are not on this page, so the filter covers messages only.

## In Help (40)

- Messages, at `/messages`, built in, off on a new install, and turned on or off in Settings, under Plugins: the messages the watchers flagged, one group per watcher, to read and mark read; the built-in Slack plugin feeds it, and with Slack off the page says so; Needs me shows the new ones that name you or answer a thread you wrote in, with nothing from you since; Mentions me and Range (1 hour, 1 day, 7 days, by the time sent) narrow it too; a group shows 25 threads a page, and its Mark read marks every page; Expand all and Collapse all act on every group; the newest Slack digest links at its top. The Area pick shows one area's watchers: a plugin lists its own in its `watchers` key (`sd config set <prefix>.watchers a, b`), and the core list's are Personal.
