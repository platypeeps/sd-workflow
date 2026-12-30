"""Slack (sd:15850): the part that feeds Messages the Slack watchers' groups, the names that mention the operator and the
newest daily digest. It has no page: Messages draws what its `messages` read answers and posts Mark read here, the view
store's `messages:<watcher>` row. `sd reports messages add` files a run in the core's `sd_db.messages`, while this part is on.

A plugin registers its own message tracking with its `watchers` config key (`sd_db.messages.owners`)."""

from __future__ import annotations

from sd_dashboard.v2.pages import Api, Page, Setting

#: The routine brief Messages links at its top (sd:13441): system's slack-daily-digest job files it daily.
DIGEST = "Slack Daily Digest"


def _messages(read):
    from sd_db import messages, routine_briefs

    newest = routine_briefs.rows(read.connection, series=DIGEST, limit=1)
    digest = ({"item": newest[0]["id"], "date": newest[0]["brief"].get("day"), "new": newest[0]["new"]}
              if newest else None)
    return {**messages.read(read.connection), "digest": digest}


def _mark(payload, principal):
    from sd_db import messages

    if not isinstance(payload, dict) or set(payload) != {"watcher", "to"}:
        raise ValueError("Expected {watcher, to}")

    def write(connection):
        try:
            return messages.mark_read(connection, payload["watcher"], payload["to"])
        except messages.MessageRefused as error:
            raise ValueError(str(error)) from None

    return write


def _watchers(text):
    from sd_db import messages

    return messages.parse_watchers(text)[1]


def _mentions(text):
    from sd_db import messages

    return messages.parse_mentions(text)[1]


PAGE = Page(
    section="Slack",
    routes=(),
    html="",
    item="sd:15850",
    messages=_messages,
    api=(Api("/api/slack/read", write=_mark),),
    # Their keys are the core rows' of before sd:16113, so a satellite on an older pack reads the same rows.
    settings=(
        # sd:11382: sd_db.messages reads the row; a plugin's own list is its watchers key (sd:15772).
        Setting("dashboard.message_watchers",
                "The framework's own watchers, whose messages Messages shows under Personal: "
                "one watcher name per line, lower case and hyphens, # comments. A plugin lists "
                "its own in its watchers key. sd reports messages add files only a listed watcher.",
                lines=True, problems=_watchers),
        # sd:11997: the page's read matches its names.
        Setting("dashboard.operator_mentions",
                "The names Messages' Mentions me filter matches: your Slack handle, "
                "user id or display name, one per line, # comments, any case, whole words.",
                lines=True, problems=_mentions),
    ),
)
