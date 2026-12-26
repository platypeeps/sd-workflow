"""GitHub (sd:5781, Today's GitHub and Issues views until then). Operator 2026-12-24 (sd:15772): the Contributions page
(sd:2113) is this page's Contributions and Settled views, so its routes and its rail badge are this page's.
Then: Pull requests (sd:5608) are the operator's pull requests
and issues: `/api/today/github` (`today_github`); a pull request's Copilot review (sd:5633) writes through
`/api/today/github/copilot-review`, and its Merge (sd:5668) previews with a GET and copies into the lane with a POST
(`pr_merge`); Close original (sd:5669) previews its comment with a GET and closes with a POST (`pr_close`). Your issues
(sd:4628) and Intake (sd:4840) are `/api/github/issues` (`issues`); File as item posts `/api/items` with the ref.
Their rows' Hide (sd:6175) is the view state that read carries; Sync from GitHub, on every view,
posts `/api/jobs/shadow-sync-nightly/retry` (pack sd:6702). Pack sd:7682 moved those two views to the Issues page
(`issues.py`); their routes stay here, since this page's Sync from GitHub reads the sync job from the same read.
Your issues holds the operator's GitHub issues `today_github` reads too (sd:5899), so the Pull requests view lists none.
Dependabot (pack sd:7515) is `/api/github/dependabot` (`health_screen.dependabot_document`): the alerts `sd shadow sync`
stored in `repo_protection`, grouped by repository; a group's Fix is Health's (`/api/items` with its `dependabot:` ref).
Tracked (pack sd:7525, Operations > Trackers until then) is `/api/github/tracked` (`trackers_screen.document`): every
open pull request and issue `sd shadow sync` keeps, of every tracker, watched and Jira rows too.
Protection (sd:11202, Health > GitHub until then) is `/api/github/protection` (`health_screen.part` of `GITHUB`): each
registered repo's branch protection and each public managed repo's secret scanning, as the nightly sync stored them;
its `attention` is the page's rail badge, and counts the open Dependabot alerts too (`health_screen.github_part`)."""

from __future__ import annotations

from .pages import Api


def _areas(read, rows, repo="repo_path", slug="slug"):
    """Each row's area, for the rail's Area pick (sd:15772): its checkout's, else that of its GitHub repo's checkout."""
    from ..places import placer

    area = placer(read.connection)
    for row in rows:
        row["area"] = area(repo=row.get(repo), slug=row.get(slug))


def _contributed(read, held: set) -> list[dict]:
    """The rows plugin pages add to Your issues (`Page.issues`, sd:15772), in the list's row shape, each with its plugin's
    area and name. A row whose key the list already holds is left out; a plugin whose read fails adds one row that says so."""
    from ..places import owner_areas
    from . import CORE
    from . import pages as registry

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


def _github(read):
    from .. import today_github

    doc = today_github.document(read.connection, now=read.now)
    _areas(read, [*doc.get("pulls", []), *doc.get("issues", []), *doc.get("settled", [])], "checkout", "repo")
    return doc


def _issues(read):
    from sd_db import operations

    from .. import issues, today_github

    github = today_github.document(read.connection, now=read.now)
    found = issues.with_filed(issues.with_github(issues.document(read.connection), github), read.connection, now=read.now)
    # sd:6175: each row's Hide state, and Sync from GitHub's job, as HOA's Refresh now reads its own; `synced` is
    # when GitHub was last read, shown beside it (pack sd:6702).
    # pack sd:7841: each row names the pull requests that close it, from the same GitHub read.
    listed = issues.with_pulls({**found, **issues.intake(read.connection)}, github)
    viewed = issues.with_views(listed, read.connection)
    _areas(read, [*viewed.get("issues", []), *viewed.get("intake", [])])
    viewed["issues"] = [*viewed.get("issues", []), *_contributed(read, {row.get("key") for row in viewed.get("issues", [])})]
    return {**viewed,
            "sync": issues.sync_job(read.connection, read.jobs or operations.LaunchdBackend()),
            "synced": github["collector"]}


def _dependabot(read):
    from sd_db import protection

    from .. import health_screen

    doc = health_screen.dependabot_document(protection.rows(read.connection))
    _areas(read, doc.get("groups", []))
    return doc


def _protection(read):
    from .. import health_screen

    return health_screen.github_part(read.connection, now=read.now, release=read.release)


def _tracked(read):
    from .. import trackers_screen

    doc = trackers_screen.document(read.connection, now=read.now)
    _areas(read, doc.get("rows", []), "checkout", "repo")
    return doc


def _view(payload, principal):
    from .. import issues

    return issues.view(payload)


def _categories(payload, principal):
    from .. import issues

    return issues.categories(payload)


def _copilot(payload, principal):
    from .. import today_github

    return today_github.copilot_request(payload)


def _merge_preview(read):
    from .. import pr_merge

    return pr_merge.preview(read.connection, read.parameters)


def _merge(payload, principal):
    from .. import pr_merge

    return pr_merge.request(payload, principal)


def _close_preview(read):
    from .. import pr_close

    return pr_close.preview(read.connection, read.parameters)


def _close(payload, principal):
    from .. import pr_close

    return pr_close.request(payload, principal)


# -- the Contributions and Settled views (sd:2113), this page's since sd:15772 --


def read_contributions(read):
    from .. import contribution_screen

    return contribution_screen.document(read.connection, now=read.now)


def _contribution_task(payload, principal):
    from sd_db import contributions

    # Make task: the task carries the row's URL as its contribution identity, as `sd task contribution add` writes it,
    # so the projection links the two after a reread and a second filing for the same URL is refused.
    values = dict(payload)
    if (set(values) != {"key", "title"} or not isinstance(values["key"], str) or not isinstance(values["title"], str)
            or not values["title"].strip()):
        raise ValueError("Provide the contribution key and a title.")
    field = next((name for prefix, name in contributions.OBSERVED.items() if values["key"].startswith(prefix)), None)
    if field is None:
        raise ValueError("Only a contribution filed on GitHub takes a task; local work already has one.")
    changes = {field: values["key"].split(":", 1)[1]}
    return lambda connection: contributions.capture(connection, title=values["title"].strip(), changes=changes, who="dashboard")


def _contribution_dismiss(payload, principal):
    from sd_db import contributions

    # Dismiss (sd:3432): the operator closes a row with no item that will never settle, such as a pull request that 404s.
    # The library refuses a row with an item and a stale revision; nothing calls this but the operator's click.
    values = dict(payload)
    if set(values) != {"key", "revision"} or not isinstance(values["key"], str) or not isinstance(values["revision"], str):
        raise ValueError("Provide the contribution key and current revision.")
    return lambda connection: contributions.dismiss(connection, values["key"], expected_revision=values["revision"], who="dashboard")


def _contribution_view(payload, principal):
    from .. import contribution_screen

    # Hide and Unhide (sd:5486): the view state Designs' Hide writes, keyed contribution:<key>; Undo posts the other value.
    return contribution_screen.view(dict(payload))


def _sync_status(read):
    from ..shadow_run import RUN

    return RUN.status()


def _sync(payload, principal):
    from ..shadow_run import RUN

    # Sync from GitHub (sd:2207): the run is the server's, in a thread; the POST answers 202 at once, or 409 while one is live.
    if payload:
        raise ValueError("Start the sync without arguments.")
    return RUN.start


#: The GitHub reads and writes, which Tickets hosts (pages/issues.py): the github plugin's page shows them and holds
#: none yet; they move to it with the forge work (operator 2026-12-24).
APIS = (Api("/api/today/github", _github), Api("/api/github/issues", _issues),
         Api("/api/github/dependabot", _dependabot), Api("/api/github/tracked", _tracked),
         Api("/api/github/protection", _protection),
         # Hide (sd:6175): the per-page view route Designs, Documents and Contributions have, on the same view store.
         Api("/api/github/issues/view", write=_view),
         # Local Jira categories (pack sd:7708): the category names, in the same view store; a row's category goes to /view.
         Api("/api/github/issues/categories", write=_categories),
         Api("/api/today/github/copilot-review", write=_copilot),
         # Merge (sd:5668): the GET previews, the POST copies; `pr_merge` checks the preview's revision before anything moves.
         Api("/api/today/github/merge/preview", read=_merge_preview, query=True),
         Api("/api/today/github/merge", write=_merge),
         # Close original (sd:5669): the GET shows the comment, the POST posts it once and closes the pull request.
         Api("/api/today/github/close/preview", read=_close_preview, query=True),
         Api("/api/today/github/close", write=_close),
         # The Contributions and Settled views (sd:2113): the projection, Make task, Dismiss, Hide, and the sync run.
         Api("/api/contributions/page", read_contributions), Api("/api/contributions/task", write=_contribution_task),
         Api("/api/contributions/dismiss", write=_contribution_dismiss), Api("/api/contributions/view", write=_contribution_view),
         Api("/api/shadow/sync", write=_sync), Api("/api/shadow/state", _sync_status))


#: The names plugins imported before each had a public one (sd:15864): an installed plugin still imports them.
_contributions = read_contributions
