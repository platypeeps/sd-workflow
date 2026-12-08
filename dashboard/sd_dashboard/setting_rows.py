"""Dashboard lists held as workflow database setting rows, each in the pipe grammar its reader parses.

`LISTS` names each list's row and what Settings says about it. The readers (`places.realms`, `reports_screen.families`,
`hoa_screen.thresholds`, `health_collectors.storage_list`) keep their own grammar and read their text through `text`:

- A row the database holds is the answer; a cleared or absent row is "not configured". The old
  `<config>/project-dashboard/` files are not read.
- A failed row read is unknown: `text` names it.

`digest` is what a Settings save's `before` must equal: the source and text the page showed, as Home's tiles do.
"""

from __future__ import annotations

import hashlib
import sqlite3

__all__ = ["LISTS", "current", "digest", "text"]

#: Each list's row and what Settings says it holds.
LISTS = {
    "dashboard.realms": ("A realm is one area of your work, such as a client or a group of projects. "
                         "Tasks and Writing show one view per realm. One realm|<id>|<label>|<glob> line each. A task "
                         "belongs to the first realm whose glob matches its repo path (* crosses folders, ~ is home); "
                         "a task no glob matches is in Personal, the built-in realm. Ids are lower case with hyphens, "
                         "not personal, hoa, home or all."),
    "dashboard.report_families": ("Groups jobs into families on Reports, in this "
                                  "order; a family with a realm's id gives that realm a page. One "
                                  "family|<key>|<label>|<icon>|<job>,<job>,... line each. Families hoa and home feed the "
                                  "HOA and Home pages."),
    "dashboard.hoa_thresholds": ("The problem lines on HOA's trend charts. One "
                                 "<series>|below|<number> or <series>|above|<number> line each; series is tank, runtime "
                                 "or aquifer."),
    "dashboard.home_map": ("The street address Home's Map centres on: one line. The county's address "
                           "locator places it; dashboard.home_map_extent sets the area around it."),
    "dashboard.koi_water": ("The Home Assistant scripts that change the koi pond's water: one "
                            "<entity_id>|<percent> line each, the percent of the pond one run replaces."),
    "dashboard.disk_storage": ("The storage folders the Disk area of Health > Machine sizes, "
                               "folder by folder: the place for large uncommitted data. One storage|<path> line each "
                               "(~ and $HOME expand)."),
    "dashboard.usage_providers": ("The providers the Usage dropdown shows: one name per line, "
                                  "# comments. claude reads each Claude account's usage and codex the Codex session "
                                  "logs; a name the dashboard cannot read shows unknown."),
    "dashboard.status_services": ("The services Health's Status view and the Usage flags watch: "
                                  "one <name> <kind> <url> [provider,provider] line each; kinds statuspage, slack, "
                                  "google-incidents, http. A statuspage line may add groups=<slug>[,<slug>], "
                                  "each a group or a single component by its lower-case hyphenated name, "
                                  "and stale=<days>."),
    "dashboard.message_watchers": ("The Slack watchers whose messages Messages shows: "
                                   "one watcher name per line, lower case and hyphens, # comments. "
                                   "sd reports messages add files only a watcher on this list."),
    "dashboard.operator_mentions": ("The names Messages' Mentions me filter matches: your Slack handle, "
                                    "user id or display name, one per line, # comments, any case, whole words."),
}


def source(key: str) -> str:
    """How a page names the row as a list's source."""
    return f"workflow database setting {key}"


def current(connection, key: str) -> tuple[str, str | None]:
    """`(origin, text)`: `database` (a cleared row holds None), else `missing`.

    Raises `LookupError` naming why the row was not read.
    """
    from sd_db import writes
    from sd_db.errors import SdDbError

    if connection is None:
        raise LookupError("no workflow database connection")
    try:
        held = writes.read_settings(connection, [key])
    except (SdDbError, sqlite3.Error) as error:
        raise LookupError(f"{error.__class__.__name__}: {error}") from None
    if key in held:
        return "database", held[key]
    return "missing", None


def text(connection, key: str) -> tuple[str | None, str, str]:
    """`(text, source, problem)`: the list's text or None when it holds none, the row it came from, and why it was not
    read ("" when it was). A problem means unknown: the caller says "not read", never "not configured"."""
    try:
        return current(connection, key)[1], source(key), ""
    except LookupError as unread:
        return None, source(key), f"not read: {unread}"


def digest(origin: str, found: str | None) -> str:
    """What a save's `before` must equal: the text the page showed, and where it came from."""
    return hashlib.sha256(f"{origin}\n{found or ''}".encode("utf-8")).hexdigest()
