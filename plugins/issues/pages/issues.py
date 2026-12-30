"""Tickets (pack sd:7682), at /issues: Your tickets (sd:4628) and Ticket Intake (sd:4840), GitHub's views until then.
`/api/issues` (`sd_dashboard.issues`) is both lists in one read; File as item posts `/api/items` with the ref. Hide
(sd:6175) and a row's category post `/api/issues/view`, and the category list `/api/issues/categories` (pack sd:7708).

A built-in plugin since sd:16363. `sd_dashboard.issues` stays in the core, as Settings and the area pages read it, and so do
the routes the GitHub plugin's page draws (`github_routes.APIS`)."""

from __future__ import annotations

from sd_dashboard.v2.github_routes import areas, sync_state
from sd_dashboard.v2.pages import Api, Page


def _contributed(read, held: set) -> list[dict]:
    """The rows plugin pages add to Your issues (`Page.issues`, sd:15772), in the list's row shape, each with its plugin's
    area and name. A row whose key the list already holds is left out; a plugin whose read fails adds one row that says so."""
    from sd_dashboard.places import owner_areas
    from sd_dashboard.v2 import CORE
    from sd_dashboard.v2 import pages as registry

    found, areas = [], owner_areas()
    for entry in registry.PAGES[len(CORE):]:
        if entry.issues is None:
            continue
        try:
            rows = entry.issues(read) or []
        except Exception as error:  # noqa: BLE001 - one plugin's failure is its own row, not the page's
            rows = [{"key": f"plugin:{entry.section}", "title": f"{entry.section}'s issues were not read: {type(error).__name__}: {error}", "reason": "not read"}]
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("key"), str) or not isinstance(row.get("title"), str) or row["key"] in held:
                continue
            held.add(row["key"])
            url = row.get("url")
            found.append({"repo": entry.section, "repo_path": None, "tracker": str(row.get("tracker") or entry.section),
                          "ref": str(row.get("ref") or ""), "title": row["title"], "reason": str(row.get("reason") or "filed"),
                          "url": url if isinstance(url, str) and url.startswith("https://") else None, "slug": "",
                          "state": str(row.get("state") or "open"), "status": row.get("status"), "assignee": "", "reporter": "",
                          "created_at": row.get("created_at"), "updated_at": row.get("updated_at"), "last_seen": None, "unread": "",
                          "item": None, "key": row["key"], "filed": False, "assigned": False, "pulls": [], "hidden": False, "category": None,
                          "area": areas.get(entry.routes[0].split("/")[1], "personal"), "plugin": entry.section})
    return found


def _issues(read):
    from sd_dashboard import issues, today_github

    github = today_github.document(read.connection, now=read.now)
    found = issues.with_filed(issues.with_github(issues.document(read.connection), github), read.connection, now=read.now)
    # sd:6175: each row's Hide state.
    # pack sd:7841: each row names the pull requests that close it, from the same GitHub read.
    listed = issues.with_pulls({**found, **issues.intake(read.connection)}, github)
    viewed = issues.with_views(listed, read.connection)
    areas(read, [*viewed.get("issues", []), *viewed.get("intake", [])])
    viewed["issues"] = [*viewed.get("issues", []), *_contributed(read, {row.get("key") for row in viewed.get("issues", [])})]
    return {**viewed, **sync_state(read)}


def _view(payload, principal):
    from sd_dashboard import issues

    return issues.view(payload)


def _categories(payload, principal):
    from sd_dashboard import issues

    return issues.categories(payload)


PAGE = Page(section="Tickets", routes=("/issues",), html="issues.html", item="sd:7682",
            api=(Api("/api/issues", _issues), Api("/api/issues/view", write=_view), Api("/api/issues/categories", write=_categories)))
