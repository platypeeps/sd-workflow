"""Jira: a repository's Jira project, the key File Jira issue files in (sd:5103). The part has no page: Management draws the
field, and Tasks draws File Jira issue.

A built-in plugin since sd:16365. The tracker's rows stay in the workflow database, and `sd_db.trackers` leaves Jira out while
it is off, so the sync, Tickets, Tracked and Today do too. The filing itself is this plugin's `lib/sd_jira_filing.py`."""

from __future__ import annotations

from sd_dashboard.v2.pages import Api, Page


def _project(payload, principal):
    from sd_dashboard.management_screen import set_repo

    # `off` clears the key; `repos.set_jira_project` refuses a bad one by its rule. `before` is what the page showed.
    if (set(payload) != {"path", "value", "before"} or not all(isinstance(value, str) and value for value in payload.values())
            or payload["value"] == payload["before"]):
        raise ValueError("Provide the repository path, the new Jira project key or off, and the value the page showed.")
    return lambda connection: set_repo(connection, "jira-project", payload["path"], payload["value"], payload["before"])


PAGE = Page(section="Jira", routes=(), html="", item="sd:16365", commands=(), api=(Api("/api/jira/project", write=_project),))
