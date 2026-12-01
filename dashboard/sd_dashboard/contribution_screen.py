"""Contribution views consume the shared ordering and attention decisions."""

import json
import re
import shlex
import sqlite3
from urllib.parse import urlsplit

from sd_db import contributions

from .controls import form
from .listing import Column, Listing
from .markup import join, tag
from .pages import shell_page

# One label per lane in `contributions.LANES`; the screen's test holds the two sets equal.
LABELS = {"newly_unblocked": "Newly unblocked", "awaiting_you": "Awaiting you",
          "awaiting_them": "Awaiting them", "merged": "Merged", "closed": "Closed"}


def _text(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True) if isinstance(value, (dict, list)) else str(value or "Not recorded")


def _link(url, label):
    address = urlsplit(str(url or ""))
    if address.scheme == "https" and address.hostname == "github.com" and not address.username and not address.password:
        return tag("a", label, href=url, rel="noopener noreferrer")
    return tag("span", label)


def _filed(url):
    """The word for what `url` is: a pull request, or a filed issue.

    A row's `url` is whichever of `pull_url`, `issue_url` or the observed
    key's URL the projection found, and the library's `ISSUE` pattern is
    what admits an issue URL into any of those, so it is what tells the two
    apart here. Every filed row was called "Pull request" before this (PR
    #308 review), which made a watched issue read as a pull.
    """
    return "Issue" if contributions.ISSUE.fullmatch(str(url)) else "Pull request"


def _filing(row):
    """What the row is filed as, or which kind of unfiled work it is.

    An issue draft has `draft_path` and no URL; it read as unfiled branch
    work before (sd:1205). `draft_verified` says whether its body still
    matches the recorded digest.
    """
    if row.get("url"):
        return _link(row["url"], _filed(row["url"]))
    if row.get("draft_path"):
        return "Unfiled issue draft" if row.get("draft_verified") else "Unfiled issue draft; body unverified"
    return "Unfiled local work"


def _evidence(row):
    checks = row.get("evidence") or []
    return tag("section", tag("h4", "Local test evidence"),
        tag("p", "Evidence identity verified." if row.get("evidence_verified") else "Evidence identity is unverified.", class_="hint"),
        join(tag("div", tag("p", "Exit code: ", tag("code", check.get("exit_code")),
            " · Commit: ", tag("code", check.get("commit", "Not recorded"))),
            tag("pre", tag("code", shlex.join(check.get("argv") or []))),
            tag("p", "Directory: ", tag("code", check.get("cwd", "Not recorded"))),
            tag("p", "Artifact: ", tag("code", check.get("artifact", "Not recorded"))),
            tag("p", "SHA-256: ", tag("code", check.get("sha256", "Not recorded"))),
            class_="contribution-evidence") for check in checks)
        if checks else tag("p", "No test evidence recorded.", class_="hint"))


def _acknowledgments(row):
    sources = row.get("attention_sources") or []
    return join(form("/api/contributions/acknowledge",
        tag("input", type="hidden", name="key", value=source["key"]),
        join(tag("input", type="hidden", name="event_ids", value=event) for event in source["event_ids"]),
        tag("p", "Acknowledge: ", "; ".join(source["reasons"])),
        label="Acknowledge these events", command=shlex.join(["sd", "task", "contribution", "ack", source["key"],
            *[part for event in source["event_ids"] for part in ("--event", event)],
            "--if-revision", source["revision"]]), revision=source["revision"], compact=True)
        for source in sources if source["event_ids"])


def _dependencies(row):
    entries = []
    for dependency in row.get("depends_on") or []:
        kind = dependency["kind"]
        if kind == "item":
            detail = tag("a", f"Complete local item #{dependency['item']}", href=f"/item/{dependency['item']}")
        elif kind == "merge":
            detail = join(("Merge ", _link(dependency["url"], dependency["url"])))
        elif kind == "issue":
            detail = join(("Resolve issue ", _link(dependency["url"], dependency["url"])))
        else:
            package = dependency.get("package")
            detail = join(("Publish ", dependency["repo"], " release ", tag("code", dependency.get("tag") or "Tag not selected"),
                " containing ", _link(dependency["contains_pull"], dependency["contains_pull"]),
                f"; package {package['name']} {package.get('version') or 'Version not selected'}" if package else ""))
        entries.append(tag("li", detail))
    return tag("section", tag("h4", "Dependencies"), tag("ul", join(entries)) if entries else tag("p", "No dependencies recorded."))


def _notifications(row):
    entries = [tag("li", notice["event"]["reason"], ": ", notice["status"].replace("_", " "),
        " · Acknowledged " + notice["acknowledged_at"] if notice.get("acknowledged_at") else "")
        for source in (row.get("notification_state") or {}).values() for notice in source.values()]
    return tag("section", tag("h4", "Notification delivery"),
        tag("ul", join(entries)) if entries else tag("p", "No notifications recorded."))


def card(row, *, details=True):
    identity = tag("a", f"Local item #{row['item_id']}", href=f"/item/{row['item_id']}") if row.get("item_id") else "No local item"
    return tag("article", tag("h3", row["title"]),
        tag("p", row.get("repo") or "Local contribution", " · ", identity, " · ",
            _filing(row), class_="hint"),
        tag("p", "External: ", _text(row.get("external_state")), " · Local: ", _text(row.get("local_status"))),
        tag("ul", join(tag("li", reason) for reason in row["reasons"])) if row["reasons"] else "",
        tag("p", "Blocked on: ", row["blocked_on"]) if row.get("blocked_on") else "",
        tag("details", tag("summary", "Branch, dependencies and evidence"),
            tag("dl", join(tag("div", tag("dt", label), tag("dd", tag("code", _text(row.get(key)))))
                for key, label in (("local_clone", "Local clone"), ("local_branch", "Branch"),
                                   ("tested_commit", "Tested commit")))),
            _dependencies(row), _notifications(row),
            _evidence(row), tag("p", "Recorded commands are evidence. This page does not run them.", class_="hint")) if details else "",
        _acknowledgments(row) if details else "",
        data_contribution_key=row["key"], data_lane=row["lane"], class_="contribution-card")


def render(connection, *, parameters):
    rows = contributions.projection(connection)
    query, number, selected = Listing.read_query(parameters)
    listing = Listing("contributions", [
        Column("lane", "Waiting on", lambda row: LABELS.get(row["lane"], row["lane"])),
        Column("title", "Contribution", card, text=lambda row: " ".join(_text(row.get(key))
            for key in ("title", "repo", "local_status", "external_state", "reasons", "blocked_on", "local_branch", "depends_on"))),
        Column("observed_at", "Last observation", lambda row: tag("div",
            tag("p", _text(row.get("observed_at"))),
            tag("p", row["freshness"]["status"], ": ", row["freshness"].get("reason") or "Complete observation", class_="hint"))),
    ], rows, path="/classic/contributions", query=query, page_number=number, selected=selected,
        empty="No contributions recorded. Register local work or collect authored pull requests.")
    return shell_page("Contributions", "Contributions",
        tag("p", "Unknown or stale observations remain visible. Acknowledging events does not complete tasks or send notifications.", class_="hint"),
        # A repository view, so its picker offers the Operations commands (sd:4002).
        listing.render(), cli_equivalents=False, screen="operations",
        subtitle="Newly unblocked work comes first, followed by work awaiting you, awaiting others, and merged "
                 "contributions.",
        note="Contributions (classic) lists every contribution with its local clone and what blocks it, which the "
             "Contributions page leaves out; acknowledging an event is its one write.")


# ---------- The default UI's Contributions page (sd:2113) ----------
# `v2/contributions.html` holds no rows. It reads one JSON document, `/api/contributions/page`, built here by `document`
# from the same `contributions.projection` the screen above renders; nothing here reads GitHub or writes.

#: Lanes that list rows on the page, in the order the page shows them; merged and closed rows are counted, never listed.
OPEN_LANES = ("newly_unblocked", "awaiting_you", "awaiting_them")
#: Open rows the document carries at most; `open_total` still counts every one, and `truncated` says rows were left out.
OPEN_LIMIT = 500
#: Repositories with settled rows the document names at most; the rest fold into `settled_other`, per scope.
SETTLED_REPOS = 100
#: What the page may show of a row: the projection's fields it reads, nothing more (no local paths or free-form notes
#: such as `blocked_on`).
#: `repo` is rewritten by `_shown` and `draft_path` becomes `has_draft`: the page only asks whether a draft exists.
#: Evidence, dependencies and notification delivery (sd:3394) are shaped by `_row_evidence`, `_row_dependencies` and
#: `_row_delivery`.
#: `merged_at` and `closed_at` are when GitHub settled the row, as the shadow collector last read it (sd:5301); `hidden` is
#: added beside these, from the view store (sd:5486).
ROW_FIELDS = ("key", "revision", "event_ids", "reasons", "lane", "title", "url", "external_state", "local_status",
              "item_id", "local_branch", "tested_commit", "observed_at", "merged_at", "closed_at")
#: The fields each dependency kind may carry, as the library's `_dependency` admits them.
DEPENDENCY_FIELDS = {"item": ("kind", "item"), "merge": ("kind", "url"), "issue": ("kind", "url"),
                     "release": ("kind", "repo", "tag", "contains_pull", "package")}
#: Days of settle dates the document carries: the page's 28 local days, plus one for any zone's offset from UTC.
SETTLED_DAYS = 29
#: A local path inside a recorded command word: at its start or after `=`, never inside a URL or a relative path.
LOCAL_PATH = re.compile(r"(?<![\w:/.~-])~?/[^\s=]*")
#: The key prefix of a contribution's view state (sd:5486): Hide is the workflow database's `view` store, the one Designs'
#: and Documents' Hide write; a Designs key starts `designs/` and a Documents key is `<root key>/<file>`.
VIEW_ROOT = "contribution"


def view_key(key):
    return f"{VIEW_ROOT}:{key}"


def _registered(connection):
    """The sd repo table as two lookups: remote identity -> managed, and stored path -> managed."""
    from sd_db import repos

    remotes, places = {}, {}
    for row in repos.registered(connection):
        identity = repos.remote_identity(row["remote"])
        if identity:
            remotes[identity] = remotes.get(identity, False) or bool(row["managed"])
        places[row["path"]] = places.get(row["path"], False) or bool(row["managed"])
    return remotes, places


def _scope(repo, remotes, places):
    """`managed` or `registered` when sd's repo table holds the row's repository, else None (external)."""
    from sd_db import paths

    text = str(repo or "")
    if contributions.REPO.fullmatch(text):
        found = remotes.get(f"github.com/{text.lower()}")
    else:
        found = next((places[key] for key in paths.keys(text) if key in places), None) if text else None
    return None if found is None else "managed" if found else "registered"


def _place(path):
    """A local path as the page shows it: `local: <last part>`, never the path itself."""
    return "local: " + (str(path).rstrip("/").rpartition("/")[2] or "checkout")


def _shown(repo):
    """The repository as the page shows it: `owner/name`, or `local: <folder>` for a checkout path, never the path itself."""
    text = str(repo or "")
    if not text or contributions.REPO.fullmatch(text):
        return text or None
    return _place(text)


def _unknown(reason):
    return {"state": "unknown", "reason": reason}


def _row_evidence(row):
    """The recorded checks, each path cut to its last part; a shape the library would refuse is unknown, never empty."""
    checks = row.get("evidence")
    if checks is None:
        checks = []
    if not isinstance(checks, list):
        return _unknown("the recorded evidence is not a list")
    if not all(isinstance(check, dict) for check in checks):
        return _unknown("a recorded check is not a record")
    def hide(word):
        return LOCAL_PATH.sub(lambda found: "…/" + found[0].rstrip("/").rpartition("/")[2], str(word))
    return {"state": "read", "verified": bool(row.get("evidence_verified")), "checks": [{
        "command": " ".join(hide(word) for word in check["argv"]) or None if isinstance(check.get("argv"), list) else None,
        "directory": _place(check["cwd"]) if check.get("cwd") else None,
        "exit_code": check.get("exit_code"), "commit": check.get("commit"),
        "artifact": _place(check["artifact"]) if check.get("artifact") else None,
        "sha256": check.get("sha256")} for check in checks]}


def _row_dependencies(row):
    """Each dependency with the fields its kind records; one sd does not record reads as unknown with its kind."""
    found = row.get("depends_on")
    if found is None:
        found = []
    if not isinstance(found, list):
        return _unknown("the recorded dependencies are not a list")
    entries = []
    for dependency in found:
        kind = dependency.get("kind") if isinstance(dependency, dict) else None
        if kind in DEPENDENCY_FIELDS:
            entries.append({key: dependency.get(key) for key in DEPENDENCY_FIELDS[kind]})
        else:
            entries.append({"kind": "unknown", "reason": f"dependency kind {kind or 'missing'} is not one sd records"
                            if isinstance(dependency, dict) else "a dependency is not a record"})
    return {"state": "read", "entries": entries}


def _row_delivery(row):
    """Every notification per source, with its delivery status; a status not recorded is unknown."""
    found = row.get("notification_state")
    if found is None:
        found = {}
    if not isinstance(found, dict):
        return _unknown("the notification state is not a record")
    entries = []
    for source, notices in found.items():
        if not isinstance(notices, dict) or not all(isinstance(notice, dict) for notice in notices.values()):
            return _unknown(f"the notifications for {source} are not a record")
        for notice in notices.values():
            event = notice.get("event") if isinstance(notice.get("event"), dict) else {}
            entries.append({"source": source, "reason": str(event.get("reason") or "No reason recorded"),
                            "status": notice.get("status") or "unknown", "acknowledged_at": notice.get("acknowledged_at")})
    return {"state": "read", "entries": entries}


def _row_links(row):
    """The issues the row links (sd:5308): a GitHub issue it closes, or a Jira key its title or branch names, each an https
    link with no credentials. A pack before sd:5315 sends none, and a link that does not read is left out: neither fails."""
    found = row.get("linked")
    links = []
    for link in found if isinstance(found, list) else []:
        if not isinstance(link, dict) or link.get("kind") not in ("github", "jira"):
            continue
        url, key = link.get("url"), link.get("key")
        address = urlsplit(url if isinstance(url, str) else "")
        if (address.scheme != "https" or not address.hostname or address.username or address.password
                or not isinstance(key, str) or not key.strip() or len(key) > 200):
            continue
        if link["kind"] == "github" and not contributions.ISSUE.fullmatch(url):
            continue
        links.append({"url": url, "kind": link["kind"], "key": key})
    return links


def _freshness(connection, now):
    from datetime import datetime

    from sd_db import progress

    try:
        found = progress.tracker_freshness(connection, tracker="github", now=datetime.fromisoformat(now.replace("Z", "+00:00")))
    except (ValueError, sqlite3.Error) as error:
        return {"state": "unknown", "last_success_at": None, "reason": f"not read: {error}"}
    return {"state": found["state"], "last_success_at": found["last_success_at"], "reason": found["reason"]}


def _moment(value):
    """An ISO time with a zone, or None: a date that does not parse is unknown, never a settle."""
    from datetime import datetime

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo is not None else None


def _settle(row):
    """`(how, at)` for when GitHub merged or closed the row, or None when no date reads (sd:5301)."""
    for how, key in (("merged", "merged_at"), ("closed", "closed_at")):
        if _moment(row.get(key)) is not None:
            return how, row[key]
    return None


def document(connection, *, now):
    """The Contributions page's document: open rows by lane, settled rows counted per repository, collector freshness."""
    from datetime import timedelta

    from .documents_screen import views

    rows = contributions.projection(connection)
    remotes, places = _registered(connection)
    # Hide (sd:5486): an open row the operator hid stays in `rows` with `hidden`, for Show hidden on Open, and leaves every count.
    # A store that does not read hides nothing, and `store.reason` says why Hide is off.
    kept, unread = views(connection)
    lanes = dict.fromkeys(contributions.LANES, 0)
    fresh = {"current": 0, "unknown": 0}
    opened, settled = [], {}
    # Per scope, over every open row, so a cut list still counts in full: lanes, unknown freshness, linked, unfiled, and
    # rows GitHub already merged or closed.
    counts = {side: dict.fromkeys((*OPEN_LANES, "unknown", "linked", "unfiled", "github", "hidden"), 0)
              for side in ("internal", "external")}
    # Settle dates (sd:5301): every dated row in the window, any lane; the settled rows before it or with no date, per scope.
    since = _moment(now) - timedelta(days=SETTLED_DAYS)
    recent, older, undated = [], {"internal": 0, "external": 0}, {"internal": 0, "external": 0}
    for row in rows:
        lanes[row["lane"]] = lanes.get(row["lane"], 0) + 1
        status = (row.get("freshness") or {}).get("status")
        fresh["current" if status == "current" else "unknown"] += 1
        why = _scope(row.get("repo"), remotes, places)
        scope = "internal" if why is not None else "external"
        settle = _settle(row)
        if settle and _moment(settle[1]) >= since:
            recent.append({"at": settle[1], "how": settle[0], "internal": why is not None})
        elif settle:
            older[scope] += 1
        elif row["lane"] not in OPEN_LANES:
            undated[scope] += 1
        if row["lane"] in OPEN_LANES:
            side = counts[scope]
            hidden = bool(kept.get(view_key(row["key"]), {}).get("hidden"))
            if hidden:
                side["hidden"] += 1
            else:
                side[row["lane"]] += 1
                side["unknown"] += status != "current"
                side["linked"] += bool(row.get("item_id"))
                side["unfiled"] += not row.get("url")
                side["github"] += settle is not None
            opened.append({key: row.get(key) for key in ROW_FIELDS} | {"hidden": hidden,
                "repo": _shown(row.get("repo")), "has_draft": bool(row.get("draft_path")),
                "freshness": {"status": status or "unknown", "reason": (row.get("freshness") or {}).get("reason") or ""},
                "internal": why is not None, "why_internal": why,
                "evidence": _row_evidence(row), "dependencies": _row_dependencies(row), "delivery": _row_delivery(row),
                "linked": _row_links(row)})
        else:
            # Keyed on the repository as stored, shown by its label: two checkouts named alike stay two entries.
            entry = settled.setdefault(str(row.get("repo") or ""), {
                "repo": _shown(row.get("repo")) or "local", "internal": why is not None, "merged": 0, "closed": 0})
            entry["merged" if row["lane"] == "merged" else "closed"] += 1
    # Newest observation first within a lane, never-observed rows last: two stable sorts.
    opened.sort(key=lambda row: str(row["observed_at"] or ""), reverse=True)
    opened.sort(key=lambda row: OPEN_LANES.index(row["lane"]))
    # Hidden rows after every shown one, so the limit cuts them first.
    opened.sort(key=lambda row: row["hidden"])
    recent.sort(key=lambda entry: _moment(entry["at"]), reverse=True)
    ranked = sorted(settled.values(), key=lambda entry: (-(entry["merged"] + entry["closed"]), entry["repo"]))
    other = {"internal": {"merged": 0, "closed": 0}, "external": {"merged": 0, "closed": 0}}
    for entry in ranked[SETTLED_REPOS:]:
        side = other["internal" if entry["internal"] else "external"]
        side["merged"] += entry["merged"]
        side["closed"] += entry["closed"]
    return {
        "read": now,
        "total": len(rows),
        "lanes": lanes,
        "fresh": fresh,
        "open_total": len(opened),
        "truncated": len(opened) > OPEN_LIMIT,
        "counts": counts,
        "rows": opened[:OPEN_LIMIT],
        "settled": ranked[:SETTLED_REPOS],
        "settled_other": other,
        "collector": _freshness(connection, now),
        "store": {"available": not unread, "reason": unread},
        # A pack before sd:5303 gives rows no settle dates at all: the page reads that as not recorded, never as none.
        "github_dates": all("merged_at" in row and "closed_at" in row for row in rows),
        "settled_recent": recent,
        "settled_older": older,
        "settled_undated": undated,
        # The rail badge (sd:3446): the open rows that want the operator, in every scope.
        "attention": _attention(counts),
    }


#: The Filed view's trackers (sd:5488), in the order its source line names them.
FILED_TRACKERS = ("jira", "github")
UNRECORDED = "this sd stores no filed flag or created date; update the command pack and migrate (pack sd:5496)"


def filed_view(connection, *, now):
    """The filed rows Issues > Your issues folds in (sd:5488, sd:11305): the Jira tickets and GitHub issues the operator filed this local year, from `shadow`.

    Filed is the `filed` flag (pack sd:5496), or a `reason` of filed where the flag is not synced yet. A filed row with no
    `created_at` yet is listed with None, never dropped; one whose filer is not synced is counted per tracker. Each tracker
    carries its freshness; one that does not read is `unread`, and a pack with no filed flag `unrecorded`, with the reason.
    """
    from sd_db import progress

    from .trackers_screen import reference

    moment = _moment(now)
    year = moment.astimezone().year
    rows, trackers = [], {}
    for tracker in FILED_TRACKERS:
        try:
            items = progress.tracker_items(connection, tracker=tracker, state=None)
            fresh = progress.tracker_freshness(connection, tracker=tracker, now=moment)
        except (ValueError, sqlite3.Error) as error:
            trackers[tracker] = {"state": "unread", "reason": f"{type(error).__name__}: {error}", "last_success_at": None,
                                 "filer_unknown": 0}
            continue
        if any("filed" not in item or "created_at" not in item for item in items):
            trackers[tracker] = {"state": "unrecorded", "reason": UNRECORDED, "last_success_at": None, "filer_unknown": 0}
            continue
        unknown = 0
        for item in items:
            if tracker == "github" and item["kind"] != "issue":
                continue
            if not (item["filed"] == 1 if item["filed"] is not None else item["reason"] == "filed"):
                unknown += item["filed"] is None
                continue
            created = _moment(item["created_at"])
            if created is not None and created.astimezone().year != year:
                continue
            rows.append({"key": f"filed:{tracker}:{item['url']}", "tracker": tracker, "url": item["url"], "ref": reference(item),
                         "title": item["title"] or "", "project": item["repo"] or "", "state": item["state"] or "",
                         "status": item["status"] or item["state"] or "",
                         "created_at": item["created_at"] if created is not None else None, "updated_at": item["updated_at"],
                         "assignee": item["assignee"], "author": item["author"] or "", "seen": item["last_seen"]})
        trackers[tracker] = {"state": fresh["state"], "reason": fresh["reason"] or "", "last_success_at": fresh["last_success_at"],
                             "filer_unknown": unknown}
    # Newest created first; a row with no created date yet sorts last.
    rows.sort(key=lambda row: row["created_at"] or "", reverse=True)
    return {"year": year, "rows": rows, "trackers": trackers}


def _attention(counts) -> dict:
    from .v2.pages import attention

    mine = sum(side[lane] for side in counts.values() for lane in ("newly_unblocked", "awaiting_you"))
    return attention(["caution"] * mine, {"caution": "contributions want you"})


def view(payload):
    """`POST /api/contributions/view` (sd:5486): `{"key", "hidden"}`; the write as `action_route` returns one. The write reads
    the projection again, so a key it no longer lists is refused as stale and nothing is written. Unlike Dismiss, the state
    persists until Unhide: new activity on the row leaves it hidden."""
    from sd_db import workflow, writes

    key, hidden = payload.get("key"), payload.get("hidden")
    if set(payload) != {"key", "hidden"} or not isinstance(key, str) or not isinstance(hidden, bool):
        raise ValueError("Send the contribution's key and hidden, true or false.")
    if not hasattr(writes, "set_view"):
        raise ValueError("The command pack has no view store yet (sd:3430): pull it and restart the dashboard.")

    def write(connection):
        if key not in {row["key"] for row in contributions.projection(connection)}:
            raise workflow.StaleItem(f"No contribution {key} is listed. Nothing was hidden or shown. Read Contributions again.")
        return {"key": key, **writes.set_view(connection, view_key(key), hidden=hidden)}

    return write
