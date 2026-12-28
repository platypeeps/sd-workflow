"""A preview server (sd:15925): this checkout's dashboard, started with `SD_PREVIEW` naming the items whose unfinished
pages it shows (`Page.preview`).

It serves a copy of the database, or the live one, and tells which from its own `--database`. On the live data it refuses
every POST. On a copy it answers only the POSTs in `ROWS`, whose handlers write rows of the database they are handed and
nothing else: any other may start a process, call out, write a file or open the live database by its default path. So a
new route is refused until someone has read its handler and listed it; `test_preview_mode` enumerates them all.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from . import pack_module

__all__ = ["ROWS", "live", "mode", "refusal"]

#: Left out on purpose: `/stage`, `/park` and `/revive` queue Drive copies, `/experiment` goes to Notion, Settings
#: and the repository settings write through `sd`'s own connection, and Notes writes the vault.
ROWS = (
    r"/api/items(/[1-9][0-9]*(/status|/notes|/cancel|/cancel-task)?)?",
    r"/api/notes/[1-9][0-9]*/(resolve|answer)",
    r"/api/reports/[1-9][0-9]*/(acknowledge|reopen)",
    r"/api/decisions/(answer|reverse)",
    r"/api/review/(rule|withdraw)",
    r"/api/contributions/(acknowledge|dismiss|task|view)",
    r"/api/github/issues/(categories|view)",
    r"/api/(designs|documents)/view",
    r"/api/(briefs|messages)/read",
    r"/api/(snooze|triage/decline)",
)


def live(database) -> bool:
    """Whether `database` is the live one: none named, or any path or link to the file `sd` opens by default."""
    from sd_db import database as store

    if database is None:
        return True
    named, default = Path(database).expanduser(), store.local_path()
    try:
        return os.path.samefile(named, default)
    except OSError:  # a satellite holds no file there, and `connect` still sends that path to the hub
        return os.path.realpath(named) == os.path.realpath(default)


def mode(database, environ=None) -> dict | None:
    """`{items, data}` for a server `SD_PREVIEW` makes a preview, `data` `copy` or `live`; None for any other. A variable
    that is no id list raises `ValueError`, so the server does not start as something it cannot name."""
    lib = pack_module("sd_lib")
    try:
        items = lib.preview_items(environ)
    except lib.ConfigError as problem:
        raise ValueError(str(problem)) from None
    return {"items": [int(item) for item in items], "data": "live" if live(database) else "copy"} if items else None


def refusal(shown: dict | None, path: str, payload: dict | None = None) -> str:
    """Why a server in the mode `shown` refuses a POST at `path`, or "". A capture that carries `fix` or `build` wakes the
    live build dispatcher, so it is refused once its payload is read."""
    if shown is None:
        return ""
    if shown["data"] == "live":
        return "This preview shows the live data and saves nothing."
    if any(re.fullmatch(pattern, path) for pattern in ROWS) and not (
            path == "/api/items" and payload and {"fix", "build"} & set(payload)):
        return ""
    return "This preview runs nothing outside its copy of the data. Press it on the live dashboard."
