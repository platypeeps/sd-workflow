"""Your issues (sd:4628): each repo's Jira and GitHub issues assigned to, filed by or watched by the operator (sd:11381).

The rows are `sd_db.repos.mine_issues` (pack sd:4636): the open `shadow` issues whose tracker and repo match a repo's issue
sources (`jira=KEY`, `github=owner/name`, sd:3461) and whose `reason` is `assigned`, `filed` or `watched` (sd:11381: the
page types it watching; a watched row files no issue-attention alert). Rows synced before the reason was stored stay
synced and are not listed here. A read that fails is said, never an empty list:
a pack without `mine_issues`, and a database not yet migrated to the `reason` column, each name their remedy.

Issue intake (sd:4840) is Today's second list: each repo with `github_issues` on, its open issues someone else opened that
no sd item carries yet, from `sd_db.repos.intake_issues` (pack sd:4880); a repo whose `issues_scope` is mine lists
only those that reach the operator (pack sd:7672). Each row names the ref an item files it under,
`github:<owner>/<repo>#N`, which Today's File as item posts and `sd task add --ref` takes.

Details (sd:5877): each row of both lists also carries the `shadow` columns its Details show (`FACTS`, each None when
the sync did not store it) and the item filed under its ref, read from what `sd shadow sync` stored; no tracker is called.
A read of them that fails is the row's `unread`, so the page says the facts are unknown, never empty.

sd:5899: Your issues is one Jira and GitHub list. `with_github` adds the GitHub issues the Pull requests view used to
list: each issue `today_github.document` holds open, or closed in its window, that is the operator's (`mine`) and no
issue source already lists. A closed row carries its `state`; the page shows it under its closed filter only.

sd:6175: Hide is the workflow database's `view` state, the store Contributions' and Designs' Hide write, keyed
`issue:<row key>` (`view_key`); `with_views` marks each row of both lists `hidden`, and a store that does not read hides
nothing and says why. Sync from GitHub starts the first installed of `SYNC_JOBS` through the route Run now posts;
`sync_job` is its launchd state.

pack sd:7708: local categories for Jira issues, kept in the same view store and written to no tracker. The operator's
category names, in order, are the `tags` of one view row, `CATEGORIES_KEY`; a Jira row's category is the first of its own
view row's tags that names a listed category. `with_views` gives each Jira row of Your issues its `category` (None when it
has none) and the document its `categories`. `view` sets or clears a row's category; `categories` saves the list against
the one the page read, and renames a category with every issue under it in one transaction. Removing a name leaves its
issues' tags as they were, so they read as uncategorized, and Undo, which lists the name again, puts them back. Undo is
the next list write (its `before` is the list Remove wrote), so any other list write drops tags the list it read did not
hold (pack sd:7735): a name listed again later, by Settings or a rename, starts empty.

sd:11204: Settings edits the list as lines (`CATEGORIES_SETTING`, `save_lines`), in the same view row; a line removed
there acts as Remove. Rename stays here: it moves the issues with the name, which a renamed line would orphan.
"""

from __future__ import annotations

import json
import sqlite3

from sd_db import progress, repos, writes
from sd_db.errors import SdDbError

TRACKER = {"github": "GitHub", "jira": "Jira"}
#: Each Details fact (sd:5877) to the `shadow` column that holds it. The sync stores no labels, priority or description.
FACTS = {"slug": "repo", "state": "state", "status": "status", "assignee": "assignee", "reporter": "author",
         "created_at": "created_at", "updated_at": "updated_at"}
#: The source of an item filed under a tracker ref (`review.REF_SOURCE`).
REF_SOURCE = "task-ref"
#: The key prefix of an issue row's view state (sd:6175). A Contributions key starts `contribution:`, a Designs key
#: `designs/` and a Documents key is `<root key>/<file>`, so none meets `issue:`.
VIEW_ROOT = "issue"
#: The job Sync from GitHub starts (sd:6175): the nightly `sd shadow sync`, through `/api/jobs/<name>/retry`.
SYNC_JOB = "shadow-sync-nightly"
#: The jobs that run `sd shadow sync`, by exact name, in the order Sync from GitHub takes the first installed one:
#: a machine may run it hourly instead of nightly (sd:13814).
SYNC_JOBS = ("shadow-sync-hourly", SYNC_JOB)
#: The view row whose `tags` are the issue categories (pack sd:7708). A row key starts with its tracker and a colon, so no
#: issue's key (`view_key`) is this one.
CATEGORIES_KEY = f"{VIEW_ROOT}:categories"
#: The group of Jira rows with no listed category; a category may not take its name.
UNCATEGORIZED = "Uncategorized"
#: Settings' lines row of the categories (sd:11204), one name a line, saved by `save_lines` into `CATEGORIES_KEY`.
CATEGORIES_SETTING = "issues.categories"
#: The fields of `operations.job_state` a page's job row carries: Sync from GitHub's here, and a plugin page's own refresh jobs'.
JOB_KEYS = ("name", "service", "state", "last_exit", "revision", "capabilities", "last_request")


def fallback(entry: dict, row: dict) -> str:
    """A row's key when no ref is known: its tracker, repository path and reference, never the stored address."""
    return f"{row['tracker']}:{entry['repo_path']}{entry['ref']}"


def _ref(row: dict) -> str:
    """A stored row's reference as the lists show it: `#<number>`, or the last part of its address (a Jira key)."""
    return f"#{row['number']}" if row["number"] is not None else (row["url"] or "").rstrip("/").rsplit("/", 1)[-1]


def _ref_key(row: dict, ref: str, slug) -> str | None:
    """A Your issues row's key from its stored row: `jira:<ref>`, or `github:<owner>/<repo>#<number>` when `slug` names
    the repository; None when it can say neither, and the row takes `fallback`."""
    return (f"jira:{ref}" if row["tracker"] == "jira" else
            f"github:{slug}#{row['number']}" if slug and row["number"] is not None else None)


def _stored_listed(connection: sqlite3.Connection, key: str) -> bool:
    """Whether Your issues or Intake lists `key`, from the stored lists' own reads (pack sd:7843): `repos.mine_issues`
    and `repos.intake_issues`, without the details, the GitHub document or the views each page read joins in.

    A Hide read every list in full first, about a second a write, and a bulk Hide sends one write per row. True only for a key these rows give as `document` and `intake` do; False is not stale, since a row
    GitHub's search adds, or one whose key fell back, is in neither: `view` then reads the lists in full. So is a stored
    read that fails: the full lists read with their own handling, as the page does."""
    wanted = key.lower()
    mine, found = getattr(repos, "mine_issues", None), getattr(repos, "intake_issues", None)
    try:
        for rows in (mine(connection) if mine else {}).values():
            if any((_ref_key(row, _ref(row), row.get("repo")) or "").lower() == wanted for row in rows):
                return True
        return any(f"github:{row['repo']}#{row['number']}".lower() == wanted
                   for rows in (found(connection) if found else {}).values() for row in rows)
    except (SdDbError, sqlite3.Error):
        return False


def _details(connection: sqlite3.Connection, pairs: list[tuple[dict, dict]]) -> None:
    """Add to each listed entry its stored facts and the item filed under its ref, read by its pack row's tracker and
    url through `progress.tracker_items`, as both lists hold open rows only; a read that fails leaves every fact None
    and `unread` naming why."""
    try:
        stored_rows = {(tracker, found["url"]): found for tracker in {row["tracker"] for _, row in pairs}
                       for found in progress.tracker_items(connection, tracker=tracker)}
        for entry, row in pairs:
            stored = stored_rows.get((row["tracker"], row["url"]), {})
            entry.update({name: stored.get(column) for name, column in FACTS.items()}, unread="")
            ref = _ref_key(row, entry["ref"], entry["slug"] or row.get("repo"))
            held = None
            for key in dict.fromkeys((ref, ref.lower())) if ref else ():
                held = held or writes.item_by_external(connection, REF_SOURCE, key)
            entry["item"] = held["id"] if held is not None else None
            entry.setdefault("key", ref or fallback(entry, row))
    except (SdDbError, sqlite3.Error) as failure:
        for entry, row in pairs:
            entry.update({name: None for name in FACTS}, item=None, unread=str(failure) or "the stored issue was not read")
            entry.setdefault("key", fallback(entry, row))


def document(connection: sqlite3.Connection) -> dict:
    """`issues`, one object per listed issue, and `issues_error`, the reason none could be read or ""."""
    from .tasks_screen import repo_labels

    read = getattr(repos, "mine_issues", None)
    if read is None:
        return {"issues": [], "issues_error": "this sd_db has no repos.mine_issues; update the command pack"}
    try:
        found = read(connection)
    except sqlite3.OperationalError as failure:
        reason = str(failure) or "the issues could not be read"
        if "no such column: reason" in reason:
            reason += "; run sd db migrate"
        return {"issues": [], "issues_error": reason}
    except (SdDbError, sqlite3.Error) as failure:
        return {"issues": [], "issues_error": str(failure) or "the issues could not be read"}
    label = repo_labels(found)
    issues, pairs = [], []
    for path, rows in found.items():
        for row in rows:
            url = row["url"] or ""
            issues.append({
                "repo": label(path), "repo_path": path, "tracker": TRACKER.get(row["tracker"], row["tracker"]),
                "ref": _ref(row),
                "title": row["title"] or "", "reason": row["reason"], "last_seen": row["last_seen"],
                # pack sd:7930: the page marks the rows assigned to the operator apart from those only filed.
                "assigned": row["reason"] == "assigned",
                # Only a web address is a link; the page draws any other as text.
                "url": url if url.startswith("https://") else None,
            })
            pairs.append((issues[-1], row))
    _details(connection, pairs)
    return {"issues": issues, "issues_error": ""}


def with_github(document: dict, github: dict) -> dict:
    """`document` with the operator's GitHub issues from `github` (`today_github.document`) that it does not list, by
    ref; `github_error` names a GitHub read that failed, so the list never looks complete when it is not."""
    if github.get("error"):
        return {**document, "github_error": github["error"]}
    listed = {str(row.get("key", "")).lower() for row in document["issues"]}
    extra = []
    for entry in (*github["issues"], *(row for row in github["settled"] if row["kind"] == "issue")):
        key = f"github:{entry['ref']}"
        if not entry.get("mine") or key.lower() in listed:
            continue
        listed.add(key.lower())
        extra.append({"repo": entry["repo"], "repo_path": None, "tracker": "GitHub", "ref": f"#{entry['number']}", "key": key,
                      "title": entry["title"], "reason": entry["why"], "assigned": bool(entry.get("assigned")),
                      "last_seen": None, "url": entry["url"],
                      "slug": entry["repo"], "state": entry["state"], "status": None, "assignee": entry.get("assignee"),
                      "reporter": entry.get("author"), "created_at": entry.get("created_at"),
                      "updated_at": entry.get("updated_at"), "item": entry["item"], "unread": ""})
    return {**document, "issues": [*document["issues"], *extra], "github_error": ""}


def with_filed(document: dict, connection: sqlite3.Connection, *, now: str) -> dict:
    """`document` with the open Jira tickets and GitHub issues the operator filed this year (sd:11305, Contributions'
    Filed until then, `contribution_screen.filed_view`) that it does not list, by key; `filed_error` names a tracker
    that did not read, so the list never looks complete when it is not."""
    from .contribution_screen import filed_view

    filed = filed_view(connection, now=now)
    listed = {str(row.get("key", "")).lower(): row for row in document["issues"]}
    extra = []
    for row in filed["rows"]:
        github = row["tracker"] == "github"
        key = f"{row['tracker']}:{row['ref']}"
        if key.lower() in listed:  # filed and also assigned or watched: Filed keeps it too (lead round 5)
            listed[key.lower()]["filed"] = True
            continue
        if row["state"].lower() != "open" or (github and "#" not in row["ref"]):
            continue
        url = row["url"] or ""
        try:
            held = writes.item_by_external(connection, REF_SOURCE, key)
        except (SdDbError, sqlite3.Error):
            held = None
        extra.append({"repo": row["project"], "repo_path": None, "tracker": TRACKER[row["tracker"]],
                      "ref": "#" + row["ref"].rpartition("#")[2] if github else row["ref"], "key": key,
                      "title": row["title"], "reason": "filed", "filed": True, "assigned": bool(row.get("assigned")), "last_seen": row["seen"],
                      "url": url if url.startswith("https://") else None, "slug": row["project"] if github else None,
                      "state": "open", "status": row["status"], "assignee": row["assignee"], "reporter": row["author"],
                      "created_at": row["created_at"], "updated_at": row["updated_at"],
                      "item": held["id"] if held is not None else None, "unread": ""})
        listed[key.lower()] = extra[-1]  # once each
    # A degraded sync leaves the cache short too, as Contributions' Filed said (lead round 4); a tracker never
    # synced is one the operator does not use, so it says nothing.
    bad = "; ".join(f"{TRACKER[name]}: {value['reason']}" for name, value in filed["trackers"].items()
                    if value["state"] in ("unread", "unrecorded", "degraded"))
    return {**document, "issues": [*document["issues"], *extra], "filed_error": bad}


def with_pulls(document: dict, github: dict) -> dict:
    """`document` with each Your issues and Intake row's `pulls` (pack sd:7841): the pull requests `github`
    (`today_github.document`) lists that close it, as GitHub's search named them, each `{url, ref, number, state,
    title}`. Open ones come first, then the settled, each newest first, as `github` orders them; a pull request with no
    web address is left out, since there is nothing to open. A failed GitHub read names none: `github_error` says why."""
    found: dict[str, list[dict]] = {}
    for pull in (*github.get("pulls", ()), *(row for row in github.get("settled", ()) if row["kind"] == "pull")):
        for url in dict.fromkeys(_address(url) for url in pull.get("closes") or ()):
            if pull.get("url"):
                found.setdefault(url, []).append({name: pull.get(name) for name in ("url", "ref", "number", "state", "title")})
    for row in (*document.get("issues", ()), *document.get("intake", ())):
        row["pulls"] = found.get(_address(row["url"]), []) if row.get("url") else []
    return document


def _address(url: str) -> str:
    """An issue address as GitHub's two reads may spell it: case ignored, no trailing slash."""
    return url.lower().rstrip("/")


def intake(connection: sqlite3.Connection) -> dict:
    """`intake`, one object per open third-party issue no item carries, and `intake_error`, why none could be read or ""."""
    from .tasks_screen import repo_labels

    read = getattr(repos, "intake_issues", None)
    if read is None:
        return {"intake": [], "intake_error": "this sd_db has no repos.intake_issues; update the command pack"}
    try:
        found = read(connection)
    except sqlite3.OperationalError as failure:
        reason = str(failure) or "the issue intake could not be read"
        return {"intake": [], "intake_error": reason}
    except (SdDbError, sqlite3.Error) as failure:
        return {"intake": [], "intake_error": str(failure) or "the issue intake could not be read"}
    label = repo_labels(found)
    rows, pairs = [], []
    for path, found_rows in found.items():
        for row in found_rows:
            url = row["url"] or ""
            rows.append({
                "repo": label(path), "repo_path": path, "ref": f"#{row['number']}",
                "key": f"github:{row['repo']}#{row['number']}", "title": row["title"] or "",
                "author": row["author"] or "", "last_seen": row["last_seen"],
                "url": url if url.startswith("https://") else None,
            })
            pairs.append((rows[-1], row))
    _details(connection, pairs)
    return {"intake": rows, "intake_error": ""}


def view_key(key: str) -> str:
    """A row's view-state key; lower case, as `_details` matches a ref, so a slug GitHub spells another way keeps it."""
    return f"{VIEW_ROOT}:{key.lower()}"


def with_views(document: dict, connection) -> dict:
    """`document` with each Your issues and Intake row's `hidden`, and `store` saying whether the view state was read.

    A read that fails hides nothing: every row shows, and `store.reason` says why Hide is off. Each Jira row of Your
    issues also carries its `category` and the document the `categories` (pack sd:7708); a failed read lists none. While
    Jira is off the document has no `categories` at all (sd:16365), and the page draws nothing about them.
    """
    from . import v2
    from .documents_screen import views

    kept, unread = views(connection)
    names = listed(kept)
    for row in (*document.get("issues", ()), *document.get("intake", ())):
        state = kept.get(view_key(row["key"]), {})
        row["hidden"] = bool(state.get("hidden"))
        if row.get("tracker") == "Jira":
            row["category"] = next((tag for tag in state.get("tags", ()) if tag in names), None)
    return {**document, **({"categories": names} if v2.part("Jira") else {}), "store": {"available": not unread, "reason": unread}}


def listed(kept: dict) -> list[str]:
    """The issue categories in the operator's order (pack sd:7708), from the view rows `writes.views` read."""
    return list(kept.get(CATEGORIES_KEY, {}).get("tags", ()))


def sync_job(connection: sqlite3.Connection, backend) -> dict:
    """Sync from GitHub's job, the first of `SYNC_JOBS` installed, as the jobs inventory reads it (`JOB_KEYS`): the
    revision the retry route checks and the retry capability. A job that is not installed says the line that installs
    it; a read that fails says so, never off."""
    from sd_db import operations, workflow

    missing: Exception | None = None
    for name in SYNC_JOBS:
        try:
            job = operations.job_state(connection, name, backend=backend)
        except workflow.WorkflowError as error:
            missing = error  # not installed: the next name; the last one's reason is said
            continue
        except (OSError, SdDbError, sqlite3.Error) as failure:
            return {"name": name, "error": f"{name} was not read: {failure}"}
        return {key: job.get(key) for key in JOB_KEYS}
    return {"name": SYNC_JOB, "error": f"{SYNC_JOB} is not an installed job ({missing}); "
                                       f"local-cron-jobs/cron-jobs.sh install {SYNC_JOB} installs it"}


def view(payload: dict):
    """`POST /api/issues/view` (sd:6175): `{"key", "hidden"}`, as `designs.request` and
    `contribution_screen.view` take, or `{"key", "category"}` (pack sd:7708), a listed category's name or None to clear
    it; the write as `action_route` returns one. The write reads the lists again, so a key they no longer list is
    refused as stale and nothing is written; so is a category the list no longer holds. A Hide or Unhide reads the
    stored lists first and the full ones only for a key those do not hold (`_stored_listed`, pack sd:7843)."""
    from datetime import datetime, timezone

    from sd_db import workflow
    from sd_db.database import transaction

    from . import today_github

    key, hidden, category = payload.get("key"), payload.get("hidden"), payload.get("category", "")
    if set(payload) == {"key", "category"}:
        if not isinstance(key, str) or not (category is None or isinstance(category, str) and category):
            raise ValueError("Send the issue's key and a category's name, or null to clear it.")
    elif set(payload) != {"key", "hidden"} or not isinstance(key, str) or not isinstance(hidden, bool):
        raise ValueError("Send the issue's key and hidden, true or false.")
    if not hasattr(writes, "set_view"):
        raise ValueError("The command pack has no view store yet (sd:3430): pull it and restart the dashboard.")

    def listed_rows(connection):
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        found = with_github(document(connection), today_github.document(connection, now=now))
        return with_filed(found, connection, now=now)["issues"]

    def write(connection):
        if "hidden" in payload:
            if not _stored_listed(connection, key) and key.lower() not in {
                    str(row["key"]).lower() for row in (*listed_rows(connection), *intake(connection)["intake"])}:
                raise workflow.StaleItem(f"No issue {key} is listed. Nothing was hidden or shown. Read GitHub again.")
            return {"key": key, **writes.set_view(connection, view_key(key), hidden=hidden)}
        row = next((row for row in listed_rows(connection) if str(row["key"]).lower() == key.lower()), None)
        if row is None:
            raise workflow.StaleItem(f"No issue {key} is listed. No category was set. Read GitHub again.")
        if row["tracker"] != "Jira":
            raise ValueError(f"{key} is a {row['tracker']} issue; only a Jira issue takes a category.")
        with transaction(connection):
            if category is not None and category not in listed(writes.views(connection)):
                raise workflow.StaleItem(f"No category {category} is listed. No category was set. Read GitHub again.")
            state = writes.set_view(connection, view_key(key), tags=[category] if category else [])
        return {"key": key, "category": category, **state}

    return write


def broken(name: str) -> bool:
    """Whether `name` holds a line break `str.splitlines` reads, so Settings' one-name-a-line box would split it."""
    return name.splitlines() != [name]


def category_names(names) -> list[str]:
    """`names` trimmed, as the view store keeps tags; raises `ValueError` naming the first rule one breaks.

    No rule here refuses a line break (review of build/sd-2461, round 2): Remove's Undo lists a removed name again and
    Rename's Undo names the old one, so a refusal here left the issues of a name stored with a break uncategorized.
    Settings' lines box guards itself instead (`settings_row`, `save_lines`)."""
    if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
        raise ValueError("Send the categories as a list of names.")
    kept = [name.strip() for name in names]
    folded = [name.casefold() for name in kept]
    if any(not name or len(name) > writes.VIEW_TAG_LENGTH for name in kept):
        raise ValueError(f"A category's name is 1 to {writes.VIEW_TAG_LENGTH} characters.")
    if len(kept) > writes.VIEW_TAGS:
        raise ValueError(f"At most {writes.VIEW_TAGS} categories: remove one first.")
    if len(set(folded)) != len(folded):
        raise ValueError("Each category's name is its own, in any case.")
    if UNCATEGORIZED.casefold() in folded:
        raise ValueError(f"{UNCATEGORIZED} is the group of issues with no category; name the category another way.")
    return kept


def categories(payload: dict):
    """`POST /api/issues/categories` (pack sd:7708): `{"categories", "before"}` saves the list, or
    `{"rename", "to", "before"}` renames one category and every issue under it, in one transaction. `before` is the list
    the page read; a list that changed since is refused as stale and nothing is written. Answers the list written."""
    from sd_db import workflow
    from sd_db.database import transaction

    before = payload.get("before")
    if not isinstance(before, list):
        raise ValueError("Send before, the categories the page read.")
    if set(payload) == {"categories", "before"}:
        names, rename = category_names(payload["categories"]), None
    elif set(payload) == {"rename", "to", "before"} and isinstance(payload["rename"], str):
        names, rename = None, (payload["rename"], category_names([payload["to"]])[0])
    else:
        raise ValueError("Send categories and before, or rename, to and before.")
    if not hasattr(writes, "set_view"):
        raise ValueError("The command pack has no view store yet (sd:3430): pull it and restart the dashboard.")

    def write(connection):
        with transaction(connection):
            kept = writes.views(connection)
            held = listed(kept)
            if held != before:
                raise workflow.StaleItem("The categories changed since the page read them. Nothing was saved. Read GitHub again.")
            old, to = rename if rename is not None else (None, None)
            new = names
            if rename is not None:
                if old not in held:
                    raise workflow.StaleItem(f"No category {old} is listed. Nothing was renamed. Read GitHub again.")
                new = category_names([to if name == old else name for name in held])
            moved = _write_list(connection, kept, held, new, old, to)
        return {"categories": new, "moved": moved}

    return write


def _write_list(connection, kept: dict, held: list[str], new: list[str], old: str | None = None,
                to: str | None = None) -> int:
    """Write the list `new` over `held`, renaming `old` to `to` on its issues; the issues renamed."""
    # pack sd:7735: a tag the list did not hold is a name removed before; only the next list write, Remove's
    # Undo, may list it again with its issues, so any other write drops it and a later re-add starts empty.
    keep = set(held) | (set(new) if old is None else set())
    moved = 0
    for key, state in kept.items():
        if not key.startswith(f"{VIEW_ROOT}:") or key == CATEGORIES_KEY:
            continue
        tags = [to if tag == old else tag for tag in state["tags"] if tag in keep]
        if tags != state["tags"]:
            writes.set_view(connection, key, tags=tags)
            moved += old in state["tags"]
    writes.set_view(connection, CATEGORIES_KEY, tags=new)
    return moved


def lines_digest(names: list[str]) -> str:
    """What Settings' save of the list must send as `before`: the digest of the lines it showed."""
    from .setting_rows import digest

    # The names as a list, not as lines: one name holding a break is not two names (review of build/sd-2461).
    return digest("categories", json.dumps(names))


def settings_row(connection) -> dict:
    """Settings' lines row of the categories (sd:11204); an unread store shows why, and its digest matches no save."""
    from .documents_screen import views
    from .setting_rows import digest

    kept, unread = views(connection)
    names = [] if unread else listed(kept)
    # A name holding a line break would show as two lines and a save would split it: the box shows why and saves nothing.
    problem = unread or _split_problem(names)
    return {"key": CATEGORIES_SETTING, "value": None if unread else "\n".join(names) or None, "lines": True,
            "source": "database" if names else "unset", "problem": problem,
            "digest": digest("unreadable", problem) if problem else lines_digest(names),
            "description": "The groups of your Jira issues on Issues, one name a line, in the order they show. A removed "
                           "line leaves its issues uncategorized; rename a group on Issues, which moves its issues with it. "
                           "Nothing is written to Jira."}


def save_lines(payload: dict):
    """`POST /api/settings/list` for `CATEGORIES_SETTING` (sd:11204): `text` one name a line, `before` the digest of the
    lines shown. A blank or repeated line (case ignored) is refused with its number; a list changed since is a 409."""
    if not isinstance(payload.get("text"), str) or not isinstance(payload.get("before"), str):
        raise ValueError(f"Expected {{key, text, before}} for {CATEGORIES_SETTING}.")
    lines = [line.strip() for line in payload["text"].strip().splitlines()]
    problems, seen = [], {}
    for number, line in enumerate(lines, 1):
        if not line:
            problems.append(f"line {number} is blank")
        elif line.casefold() in seen:
            problems.append(f"line {number} repeats {seen[line.casefold()]}")
        else:
            seen[line.casefold()] = line
    try:
        names = category_names(lines) if not problems else []
    except ValueError as refused:
        problems.append(str(refused).rstrip("."))
    if problems:
        raise ValueError(f"{CATEGORIES_SETTING} was not saved: {'; '.join(problems)}.")
    if not hasattr(writes, "set_view"):
        raise ValueError("The command pack has no view store yet (sd:3430): pull it and restart the dashboard.")

    def write(connection):
        from sd_db.database import transaction

        with transaction(connection):
            kept = writes.views(connection)
            held = listed(kept)
            if _split_problem(held):
                return 409, {"error": f"{CATEGORIES_SETTING} was not saved: {_split_problem(held)}.", "reload": True}
            if lines_digest(held) != payload["before"]:
                return 409, {"error": f"{CATEGORIES_SETTING} changed since this page read it; nothing was saved. "
                                      "Read it again.", "reload": True}
            _write_list(connection, kept, held, names)
        return {"key": CATEGORIES_SETTING, "value": "\n".join(names) or None, "was": "\n".join(held) or None,
                "digest": lines_digest(names)}

    return write


def _split_problem(names: list[str]) -> str:
    """Why Settings' box cannot hold `names`, or "": a stored name holding a line break."""
    found = next((name for name in names if broken(name)), None)
    return "" if found is None else (f"category {found.splitlines()[0]!r}… holds a line break, so one name a line would "
                                     "split it; rename it on Issues first")
