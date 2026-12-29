"""Sessions: Fix (sd:3456, sd:5652), which starts claude in herdr on an item or on a Today row. The part has no page: Tasks,
Reports, Today and Jobs draw its control, and none does while it is off (`SHELL_HERDR` is null, `v2.herdr`).

A built-in plugin since sd:16358. `sd_dashboard.fix_session` and `active_sessions` stay in the core, as Today, Studio and other
plugins read them, and so do the Run actions that start a session, which go with this part (`run_actions._all`)."""

from __future__ import annotations

import re

from sd_dashboard.command_journal import Command, key
from sd_dashboard.v2.pages import Api, Page

FIX = r"/api/sessions/items/([1-9][0-9]{0,18})/fix"


def _fix(payload, post):
    from sd_dashboard import fix_session
    from sd_dashboard.routes import NotFound

    values, match = dict(payload), re.fullmatch(FIX, post.path)
    if match is None or int(match[1]) > 9223372036854775807:
        raise NotFound(post.path)
    revision = values.pop("revision", None)
    if not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{64}", revision):
        raise ValueError("The current item revision is required. Reload the item.")
    return fix_session.request(int(match[1]), values, revision)


def _fix_row(payload, post):
    from sd_dashboard import fix_session

    # sd:5652: Fix on a Today Now row no other command addresses, read again through the server's fleet seam.
    return fix_session.row_request(dict(payload), fleet=post.fleet_backend, jobs=post.operations_backend)


PAGE = Page(
    section="Sessions", routes=(), html="", item="sd:16358",
    commands=(
        Command(FIX, "Fix session", lambda match, payload: f"sd:{match[1]}"),
        Command(r"/api/sessions/rows/fix", "Fix session", key("row")),
    ),
    api=(
        Api(pattern=FIX, example="/api/sessions/items/1/fix", write=_fix, post=True),
        Api("/api/sessions/rows/fix", write=_fix_row, post=True),
    ),
)
