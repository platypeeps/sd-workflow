# Messages

Messages is at `/messages` (sd:11382): the original messages the Slack
watchers read, one group per watcher on the watch list. The list is the
setting row `dashboard.message_watchers`, one name per line, on Settings.

`GET /api/messages` (`sd_db.messages.read`) gives each group its summary,
the one the watcher keeps, its read mark, how many messages are new and its
newest 300 messages. A group with new messages opens; its summary comes
first, then its threads, newest first, each reply under its first message.
The operator's own messages show as You.

Mark read posts `/api/messages/read` with the group's newest time. The mark
is a `view` row keyed `messages:<watcher>`; an older mark moves nothing.

A watcher files a run with `sd reports messages add FILE`, a JSON object:
`watcher`, `summary` and `messages`, each with `id`, `text`, `at` (with a
zone) and optionally `thread`, `author`, `own` and an `https://` `url`.
One bad message refuses the run; a message filed before adds nothing.
