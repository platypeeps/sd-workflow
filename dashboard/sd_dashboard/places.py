"""Places: the HOA, Home and realm place pages' Tasks, Briefs and Reports views, and the area rule Tasks' Realm
filter uses for HOA and Home.

Each view reads its own document: `/api/<area>/tasks`, `/api/<area>/briefs` and `/api/<area>/reports`, built here
from readers that already exist, with no store of its own. The HOA and Home pages are the hoa and home plugins'
(sd:11260); each declares these views with `place_views`. HOA's Tasks is the plugin's own read of the same
`tasks_screen._rows` (sd:5671).

**Which rows are an area's.**

- An item is HOA when its repo is the hoa checkout (`checkout`), and Home when it has no repo: the
  operator files personal and home items without one. An item's own area, `fields.area` (`sd task edit N --area
  home|hoa|personal|<realm>`, pack sd:8010, sd:8062), wins: it puts the item in that area or realm alone. A report is in neither: its family's Reports view holds it.
  `area_of` is that rule, and Tasks' rows carry its answer as `area`, so Tasks' HOA and Home realms hold the place
  pages' Tasks rows.
- A brief is the area's when its repo is the area's checkout, or its series, lower-cased with spaces as hyphens, is a
  job of the area's report family (`series_job`): briefs always name a registered repo, so Home has only the second.
- A report is the area's when its job is in the area's report family. The family is the `dashboard.report_families` line
  whose key is the area's (`reports_screen.families`).

**A realm's place page (sd:5663).** A realm whose id is also a `dashboard.report_families` key is a place, at
`/places?realm=<id>`, its views at `/api/place/<id>/<view>`, which a plugin's area page draws; the core's own page links the core pages in their place (sd:15783). Its Tasks are the open items `realm_of` puts in it, as
Tasks' realm tab; its Briefs are those whose repo is in it or whose series is a job of its family; its Reports are its
family's. `realm_places` says which realms are places, for the rail: a realm or family line that did not read makes none.

**Which realm a row is in (sd:5064).** Tasks' realm tabs, Personal, Work and the others: the `dashboard.realms` setting row
(sd:5109; Settings edits it) names each realm and the checkout path globs that are its (`realms`); `realm_of` gives a row the first realm whose glob matches its repo path. The
hoa checkout's rows are HOA's before any glob (pack sd:7687). A row with no repo, or a repo no line claims, is Personal; a report's realm is
`report_realm`'s: its pull repo's for pr-attention, else its family's key when that is a realm (pack sd:7774). Without a readable row a repo row's
realm is unknown (None), so Personal holds only the rows with no repo and the page says why.

**HOA's Votes (pack sd:8050).** `/api/hoa/votes` is the hoa checkout's rows of the store's `vote` table
(`sd_db.votes.rows`): open first, then newest first. Only HOA has the view. Add and Edit post `/api/hoa/vote`
(`write_vote`, pack sd:8058), `sd votes add` and `sd votes edit --if-revision`'s writes: a stale revision is a 409.

**What is not read.** A missing hoa checkout, family or list makes the view `unknown` with the reason and the line to
add, never an empty list; a family list that did not read makes it `error`. Only `write_vote` writes.
"""

from __future__ import annotations

import fnmatch
import importlib
import json
import os
import re
import sqlite3
from pathlib import Path

from sd_db import reads, repos, workflow

from .documents import pipe_lines

__all__ = ["placer", "AREAS", "PLUGIN_KINDS", "area_of", "area_types", "briefs", "checkout", "own_area", "owner_areas", "parse_realms", "placed_repo", "pull_url", "read_area_types", "realm_issues", "realm_of", "realm_places", "realms", "report_area", "report_realm",
           "reports", "series_job", "setting_areas", "task_rows", "tasks", "votes", "write_vote"]

#: The places, by family key, and their labels.
AREAS = {"hoa": "HOA", "home": "Home"}

#: The ids a realm line may not take: Personal is every row no line claims, and the others are Tasks' other Realm choices.
RESERVED = ("personal", "hoa", "home", "all")
REALM_ID = re.compile(r"[a-z0-9][a-z0-9-]*")


#: The realms' setting row (sd:5109).
REALMS_KEY = "dashboard.realms"


#: How long `plugin_repos` keeps its reading, in seconds: `sd config` reads every plugin's manifest for it.
REPOS_SECONDS = 10
_REPOS: dict = {"at": float("-inf"), "found": {}}


def plugin_repos() -> dict[str, list[str]]:
    """Each plugin area's own repo globs, by area id (operator 2026-12-24, sd:15772): the plugin's `repos` config key,
    comma-separated, which `sd config set <prefix>.repos` and the plugin's Settings view write. A glob's `~` is the home
    folder. An area whose plugin names none is absent, and so is one whose keys did not read."""
    import time

    from . import pack_call
    from .v2 import CORE
    from .v2 import pages as registry

    if time.monotonic() - _REPOS["at"] < REPOS_SECONDS:
        return _REPOS["found"]
    found: dict[str, list[str]] = {}
    for entry in registry.PAGES[len(CORE):]:
        if not (entry.area and entry.area.realm):
            continue
        try:
            value = pack_call("sd_main_config", "config_values", entry.routes[0].split("/")[1]).get("repos", {}).get("value")
        except Exception:  # noqa: BLE001, S112 - a plugin with no config, or one whose keys did not read, names no repos
            continue
        globs = [os.path.expanduser(part.strip()) for part in str(value or "").split(",") if part.strip()]
        if globs:
            found[entry.area.realm] = globs
    _REPOS.update(at=time.monotonic(), found=found)
    return found


def realms(connection) -> dict:
    """The areas' repo rules. A plugin area carries its own list (`plugin_repos`), which replaces the row's globs for its
    id; an area whose plugin names none keeps the `dashboard.realms` row's lines (`_row_realms`), until its list is moved."""
    held, own = _row_realms(connection), plugin_repos()
    if not own or held["state"] == "error":
        return held
    labels = plugin_areas()
    listed = [{**realm, "globs": own.get(realm["id"], realm["globs"])} for realm in held["list"]]
    listed += [{"id": key, "label": labels.get(key, key), "globs": globs} for key, globs in own.items()
               if all(realm["id"] != key for realm in held["list"])]
    return {**held, "state": "read" if held["state"] == "missing" else held["state"], "list": listed}


def _row_realms(connection) -> dict:
    """The `dashboard.realms` row's `realm|<id>|<label>|<glob>` lines, in order; lines with one id add globs to it.

    `state` is read, partial (a line was skipped; `problems` names it), missing or error (the row was not read, so the
    realms are unknown). A glob's `~` is the home folder.
    """
    from . import setting_rows

    text, source, problem = setting_rows.text(connection, REALMS_KEY)
    if problem:
        return {"state": "error", "source": source, "problems": [problem], "list": []}
    if text is None:
        return {"state": "missing", "source": source, "problems": [], "list": []}
    found, problems = parse_realms(text)
    return {"state": "partial" if problems else "read", "source": source, "problems": problems, "list": found}


def realm_places(connection) -> list[dict]:
    """The realms (`realms`), each with `place`: the icon of the report family whose key is its id, which makes it a
    place page (sd:5663), else None. A family list that did not read gives no realm a place."""
    from .reports_screen import families

    icons = {family["key"]: family["icon"] for family in families(connection)["list"]}
    return [{**realm, "place": icons.get(realm["id"])} for realm in realms(connection)["list"]]


def parse_realms(text: str) -> tuple[list[dict], list[str]]:
    """The realms in line order, and one problem per line that was not read."""
    found: dict[str, dict] = {}
    problems = []
    for number, line, fields in pipe_lines(text):
        if len(fields) != 4 or fields[0] != "realm" or not all(fields[1:]):
            problems.append(f"line {number}: not realm|<id>|<label>|<glob>: {line}")
        elif not REALM_ID.fullmatch(fields[1]) or fields[1] in RESERVED:
            problems.append(f"line {number}: {fields[1]!r} is not a realm id (lower case and hyphens; not {', '.join(RESERVED)})")
        else:
            realm = found.setdefault(fields[1], {"id": fields[1], "label": fields[2], "globs": []})
            realm["globs"].append(os.path.expanduser(fields[3]))
    return list(found.values()), problems


def realm_of(repo: str | None, kind: str, rules: list | None, hoa: str | None = None) -> str | None:
    """The realm of an item: `hoa` for the hoa checkout's (`hoa`, as `area_of`), else the first `rules` realm a glob of
    which matches its repo path, else `personal`.

    No repo is Personal. A report's realm is `report_realm`'s, here None. pack sd:7687: the hoa checkout is
    HOA before any glob and without a realm list, so its rows leave Personal for the HOA tab. `rules` None (a realm
    list that did not read) leaves any other repo row's realm unknown, None.
    """
    if kind == "report":
        return None
    if not repo:
        return "personal"
    path = os.path.expanduser(repo)  # the database keeps ~/repos/...; the globs are expanded too
    if hoa is not None and path == os.path.expanduser(hoa):
        return "hoa"
    if rules is None:
        return None
    return next((r["id"] for r in rules if any(fnmatch.fnmatchcase(path, glob) for glob in r["globs"])), "personal")


#: A GitHub pull's address in a pr-attention report's basis, `<state> <url>` (`sd_db.pr_attention.alert`).
PULL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/[1-9][0-9]*")


def pull_url(job: str | None, basis: str | None) -> str | None:
    """The GitHub pull a pr-attention report is about, from its attention basis; None for any other report or basis
    (pack sd:7774, sd:7776). Tasks reads its repo's realm from it, and Today's Needs you links it."""
    from sd_db.pr_attention import JOB

    found = PULL.search(basis) if job == JOB and isinstance(basis, str) else None
    return found[0] if found else None


def report_realm(job: str | None, basis: str | None, rules: list | None, hoa: str | None, *, checkouts: dict,
                 families: list | None) -> str | None:
    """A report's realm (pack sd:7774): a pr-attention report's is its pull repo's registered checkout's (`checkouts`,
    lower-case `owner/name` to path, `sd_db.today.repo_keys`), by `realm_of`: the hoa checkout is HOA without a realm
    list, and a pull in no checkout has no repo, so it is Personal (pack sd:7792). Any other's is its family's key when
    that key is a realm id (`families`, `reports_screen.families`' list); no match is Personal. Without a realm list,
    or with `families` None (the family list did not read), it is unknown, None, as a repo row's."""
    found = PULL.fullmatch(pull_url(job, basis) or "")
    if found:
        return realm_of(checkouts.get(f"{found[1]}/{found[2]}".lower()), "task", rules, hoa)
    if rules is None or families is None:
        return None
    ids = {realm["id"] for realm in rules}
    return next((family["key"] for family in families if family["key"] in ids and job in family["jobs"]), "personal")


def area_of(repo: str | None, kind: str, hoa: str | None, own: str | None = None) -> str | None:
    """The area an item belongs to: its own area `own` (`own_area`, pack sd:8010) when it has one, else `hoa` for the
    hoa checkout's, else None: its repo's realm places it, and one with no repo is Personal's (operator 2026-12-25;
    it was Home's and Personal's at once).

    A report is in no area's Tasks: the area's Reports view lists it by its job. Both paths have `~` expanded, as
    `realm_of` expands it, so a row stored as `~/...` against an absolute registered path is still HOA's (sd:7707).
    """
    if kind == "report":
        return None
    if own:
        return own
    return "hoa" if repo and hoa is not None and os.path.expanduser(repo) == os.path.expanduser(hoa) else None


def own_area(repo: str | None, item) -> str | None:
    """An item row's own area: `fields.area` (`workflow.item_area`), else `home` for a house chore (operator
    2026-12-25): a row with no repo that links a home asset (`fields.asset`), or whose `fields.kind` the plugin that
    stands for Home declares (`KIND_PLUGINS`, `owner_areas`). Any other row has none: its repo places it, and with
    no repo it is Personal's. Every page asks this one rule, through `placer`'s `item=` or a place's `owns`."""
    own = workflow.item_area(item)
    if own or repo:
        return own
    try:
        fields = json.loads(item["fields"] or "{}")
    except (TypeError, ValueError, RecursionError, KeyError, IndexError):
        return None
    if not isinstance(fields, dict):
        return None
    kind = fields.get("kind")
    declared = isinstance(kind, str) and owner_areas().get(KIND_PLUGINS.get(kind, "")) == "home"
    return "home" if declared or fields.get("asset") is not None else None


#: Each kind a registered plugin declares, to its plugin's checkout: `v2.plugins.install` fills it at the
#: dashboard's start from `sd plugin list --json` (sd:13827).
PLUGIN_KINDS: dict[str, str] = {}


def placed_repo(repo: str | None, item) -> str | None:
    """The repo that places a row: its own, else, for a row with no repo and no own area (`workflow.item_area`)
    whose `fields.kind` a registered plugin declares (`PLUGIN_KINDS`), that plugin's checkout (sd:13827).

    A vault idea's `area:` often holds a topic, such as Observability, which is no area id; without this it sat in
    Home. Its plugin's checkout puts it in that checkout's realm instead (`realm_of`).
    """
    if repo or workflow.item_area(item):
        return repo
    try:
        fields = json.loads(item["fields"] or "{}")
    except (TypeError, ValueError, RecursionError, KeyError, IndexError):
        return repo
    kind = fields.get("kind") if isinstance(fields, dict) else None
    return PLUGIN_KINDS.get(kind, repo) if isinstance(kind, str) else repo


#: Each kind a registered plugin declares, to that plugin's prefix; `v2.plugins.install` fills it with `PLUGIN_KINDS`.
#: A repository's plugins share one checkout, so the checkout does not say which of them declares a kind.
KIND_PLUGINS: dict[str, str] = {}


#: Each plugin's `area` key as last read, prefix -> `(value, why it did not read)`, kept `REPOS_SECONDS`.
_AREA_KEYS: dict = {"at": float("-inf"), "found": {}}


def setting_areas() -> dict[str, tuple[str, str]]:
    """Where the plugins' own `area` keys put their pages that declare no `Area` (sd:16137), prefix -> `(area id, "")`, or
    `("", why)` for a key that names no area here or did not read; an unset key is absent. A public plugin names a
    private area so, not in its code. Read for a plugin whose manifest declared the key at the start."""
    import time

    from . import pack_call
    from .v2 import CORE, plugins
    from .v2 import pages as registry

    if time.monotonic() - _AREA_KEYS["at"] >= REPOS_SECONDS:
        bare = {entry.routes[0].split("/")[1] for entry in registry.PAGES[len(CORE):] if not entry.area}
        read: dict[str, tuple[str, str]] = {}
        for prefix in sorted(bare & {entry["prefix"] for entry in plugins.LOADED if entry.get("area_key")}):
            try:
                value = pack_call("sd_main_config", "config_values", prefix).get("area", {}).get("value")
                read[prefix] = (str(value or "").strip(), "")
            except Exception as error:  # noqa: BLE001 - the page says why; the others keep their places
                read[prefix] = ("", f"{prefix}.area did not read: {error}")
        _AREA_KEYS.update(at=time.monotonic(), found=read)
    known = {"personal", *plugin_areas()}
    return {prefix: (value, "") if value in known else (
                "", why or f"{prefix}.area names {value[:60]}, which is no area here. The areas are: {', '.join(sorted(known))}.")
            for prefix, (value, why) in _AREA_KEYS["found"].items() if value or why}


def owner_areas() -> dict[str, str]:
    """A plugin's prefix -> its area: the one its page stands for, else that of the rail entry the page sits under, else
    the one its `area` key names (`setting_areas`).
    The one answer to which area a plugin's rows are in: Messages' watchers, Tickets' rows and an item's kind read it."""
    from .v2 import CORE
    from .v2 import pages as registry

    pages = [(entry, entry.area) for entry in registry.PAGES[len(CORE):] if entry.area]
    realm = {entry.section: area.realm for entry, area in pages if area.realm}
    found = ((entry.routes[0].split("/")[1], area.realm or realm.get(area.under)) for entry, area in pages)
    # A page that names no area is dropped before the plugin's pages are folded: it erased the area a first page found.
    named = {prefix: area for prefix, (area, _) in setting_areas().items() if area}
    return {**named, **{prefix: area for prefix, area in found if area}}


def plugin_areas() -> dict[str, str]:
    """Each area a registered plugin page stands for, id to label (operator 2026-12-24, sd:15772): an area is its plugin's.
    Without the plugin there is no such area, and its rows are Personal's, which is always there."""
    from .v2 import CORE
    from .v2 import pages as registry

    return {entry.area.realm: entry.section for entry in registry.PAGES[len(CORE):] if entry.area and entry.area.realm}


def area_types() -> dict[str, str]:
    """Each plugin area's type, id to `work` or `personal`, as its page's `Area(type=)` declares it (sd:16132): Metrics'
    split and Tasks' Run sweep read it, never the id. An area whose pages declare none is personal."""
    from .v2 import CORE
    from .v2 import pages as registry

    areas = [entry.area for entry in registry.PAGES[len(CORE):] if entry.area and entry.area.realm]
    declared = {area.realm: area.type for area in areas if area.type}
    return {area.realm: declared.get(area.realm, "personal") for area in areas}


def read_area_types() -> dict[str, str]:
    """`area_types`, for a reader that sums by type: `ValueError` while a plugin is skipped (sd:16132 review). Its area,
    type and repos are all unknown, so its rows would count as Personal."""
    from .v2 import plugins

    if plugins.SKIPPED:
        raise ValueError("a plugin did not load, so its area is unknown: "
                         + "; ".join(f"{entry['prefix'] or 'the plugin list'}: {entry['why']}" for entry in plugins.SKIPPED))
    return area_types()


def placer(connection):
    """`area(repo=, slug=, job=, own=, item=)`: the one area id a row belongs to, on every page (sd:15772, sd:15863).

    A row's own area wins; a job of a family that is an area is that area's; else the repo's (its path, or a GitHub `owner/name`) by `realm_of`;
    anything else is Personal, the framework's own, and so is a realm no registered plugin page stands for (`plugin_areas`).
    `item` is an item row: its own area is `own_area`'s and its repo `placed_repo`'s, as Tasks places it.
    None is unknown: the realm or family rows did not read."""
    from sd_db.today import repo_keys

    from .reports_screen import families

    found, family, hoa, checkouts = realms(connection), families(connection), checkout(connection)[0], repo_keys(connection)
    # sd:15785: a row never set names no realm, so every repo row is Personal's; only a row that did not read is unknown.
    rules = None if found["state"] == "error" else found["list"]
    ids = set(plugin_areas())  # an area is its plugin's, with or without a realm line, as the Area pick lists it
    jobs = {job: entry["key"] for entry in family["list"] if entry["key"] in ids for job in entry["jobs"]}

    def area(repo=None, slug=None, job=None, own=None, item=None):
        if item is not None:
            repo, own = placed_repo(item["repo"], item), own_area(item["repo"], item)
        own = own.strip().lower() if isinstance(own, str) else None  # the vault writes Personal
        if own in ids | {"personal"}:
            return own
        if job in jobs:
            return jobs[job]
        if job and not repo and not slug and family["state"] == "error":
            return None
        found = realm_of(repo or checkouts.get((slug or "").lower()), "task", rules, hoa)
        return found if found is None or found in ids else "personal"

    return area


def report_area(area, job: str | None, basis: str | None) -> str | None:
    """A report's area by `placer`'s `area`: its pull request's repo's for a pr-attention report, else its job's."""
    pull = PULL.fullmatch(pull_url(job, basis) or "")
    return area(slug=f"{pull[1]}/{pull[2]}") if pull else area(job=job)


def series_job(series: str) -> str:
    """The job name a brief series spells: lower case, runs of spaces as one hyphen."""
    return re.sub(r"\s+", "-", series.strip().lower())


#: The folder name that picks the hoa checkout out of the repo table.
FOLDER = "hoa"


def checkout(connection) -> tuple[str | None, Path | None, list[str]]:
    """The registered repo whose folder is named `hoa`: its recorded path, its place on disk, and what stops the read.

    The core's own lookup (sd:13737): Tasks, Queue, Metrics, Chat and the place views need it with no HOA page here."""
    found = [row["path"] for row in repos.registered(connection) if Path(row["path"]).name == FOLDER]
    if len(found) > 1:
        return None, None, [f"two repos are named {FOLDER}: {', '.join(found)}"]
    if not found:
        return None, None, []
    return found[0], Path(os.path.expanduser(found[0])), []


def _hoa(connection) -> tuple[str | None, str]:
    """The hoa checkout's recorded path, and why there is none."""
    recorded, _, problems = checkout(connection)
    if problems:
        return None, problems[0]
    return recorded, "" if recorded else "no repo named hoa is registered"


def _place(connection, area: str):
    """`owns(repo, kind, own=None)`, whether a row is the place's, or None; why it is None; and whether that is a read
    that failed. `own` is an item's own area (pack sd:8010): HOA and Home are `area_of`'s, so it puts the item there
    alone; any other area is a realm of `realms`, and owns a row whose own area is that realm, or, with none, what
    `realm_of` gives it (pack sd:8062). Home owns only a row whose own area is home (`own_area`: tagged, or a house
    chore): one with no repo and no such mark is Personal's alone (operator 2026-12-25)."""
    if area == "home":
        return lambda repo, kind, own=None: area_of(repo, kind, None, own) == "home", "", False
    if area == "hoa":
        hoa, why = _hoa(connection)
        return None if hoa is None else (lambda repo, kind, own=None: area_of(repo, kind, hoa, own) == "hoa"), why, False
    found = realms(connection)
    if found["state"] == "error":
        return None, f"realms {found['problems'][0]}", True
    if area == "personal":
        # sd:15772: Personal is what no plugin's area claims: by an item's own area, else by what `realm_of` gives it.
        # A report is in no area's Tasks, here too (sd:15785): `realm_of` gives it None, which no area claims.
        hoa, claimed = _hoa(connection)[0], set(plugin_areas())
        return lambda repo, kind, own=None: kind != "report" and (
            own or realm_of(repo, kind, found["list"], hoa)) not in claimed, "", False
    realm = next((r for r in found["list"] if r["id"] == area), None)
    if realm is None:
        line = f"add realm|{area}|<label>|<glob> to {REALMS_KEY} on Settings"
        named = "no realms are set" if found["state"] == "missing" else f"{found['source']} names no realm {area}"
        return None, f"not configured: {named}; {line}", False
    hoa = _hoa(connection)[0]
    # pack sd:8062: an item's own area may be a realm id; it wins over the repo rule here too.
    return lambda repo, kind, own=None: (own or realm_of(repo, kind, found["list"], hoa)) == area, "", False


def _family(connection, area: str) -> tuple[list[str] | None, str, bool]:
    """The jobs of the area's report family, why there are none, and whether the family list did not read (unknown)."""
    from .reports_screen import FAMILIES_KEY, families

    found = families(connection)
    label = AREAS.get(area) or next((r["label"] for r in realms(connection)["list"] if r["id"] == area), "<label>")
    line = f"add family|{area}|{label}|<icon>|<job>,<job>,... to {FAMILIES_KEY} on Settings"
    if found["state"] == "missing":
        return None, f"not configured: no report families are set; {line}", False
    if found["state"] == "error":
        return None, f"report families {found['problems'][0]}", True
    family = next((f for f in found["list"] if f["key"] == area), None)
    if family is None and found["problems"] and area not in AREAS:
        return None, f"report families {found['problems'][0]}", True
    if family is None:
        # sd:16080: no scheduled job belongs to such an area (Stormward); the core expects a family of HOA and Home alone.
        return (None, f"not configured: {found['source']} names no family {area}; {line}", False) if area in AREAS else ([], "", False)
    return family["jobs"], "", False


def _unknown(now: str, area: str, reason: str, **more) -> dict:
    return {"read": now, "area": area, "state": "unknown", "reason": reason, "rows": [], **more}


def task_rows(connection, owns, *, now: str) -> tuple[list[dict], list[dict]]:
    """The open rows and the week's done rows `owns(repo, kind, own)` places, as the Tasks page's rows
    (`tasks_screen._rows`); `own` is the row's own area (`own_area`, pack sd:8010).

    Both are `reads.backlog_items`' unparked rows, every repo's, since an item's own area places it whatever its repo;
    so done is bounded as on Tasks: done within
    the week. A scheduled occurrence waits until it opens (sd:5670). The caller holds the snapshot. sd:5752: the done
    rows are a place's All view, and a row Done moved there stays a command object, so its Undo finds it.
    """
    from .tasks_screen import _rows, is_scheduled

    found = [row for row in reads.backlog_items(connection, now=now)
             if not is_scheduled(row) and owns(placed_repo(row["repo"], row), row["kind"], own_area(row["repo"], row))]
    rows = _rows(connection, found, realms(connection), now=now)
    return [row for row in rows if row["status"] != "done"], [row for row in rows if row["status"] == "done"]


def tasks(connection, area: str, *, now: str) -> dict:
    """The area's open items in `rows`, and the week's done ones in `done` (`task_rows`): `area_of` (or a realm's
    `realm_of`) places each in it.

    Each is the Tasks page's row (`tasks_screen._rows`), read in one snapshot as `/api/tasks` is: a row's Details on the
    place page are the Tasks page's own (sd:5635), with its revision, moves, edit capability and issue targets, and `lead`
    says whether the store takes a lead, as `/api/tasks` does.
    """
    owns, why, unread = _place(connection, area)
    if owns is None:
        return {**_unknown(now, area, why, done=[]), **({"state": "error"} if unread else {})}
    from . import v2
    from .operations_screen import one_snapshot
    from .tasks_screen import has_lead

    with one_snapshot(connection):
        rows, done = task_rows(connection, owns, now=now)
        lead = has_lead(connection)
        # sd:16363: the page draws a count that links to Tickets, so none while that built-in plugin is off.
        more = {} if area in AREAS or "Tickets" not in v2.SECTIONS else realm_issues(connection, owns, now=now)
    return {"read": now, "area": area, "state": "read", "reason": "", "rows": rows, "done": done, "lead": lead, **more}


def votes(connection, area: str, *, now: str) -> dict:
    """The hoa checkout's board votes (pack sd:8050), open first, then newest first; `unknown` with the reason when no
    hoa checkout is registered, and `error` when the store or the library has no vote table: never an empty list."""
    if area != "hoa":
        return _unknown(now, area, f"only HOA has votes, not {area}")
    hoa, why = _hoa(connection)
    if hoa is None:
        return _unknown(now, area, why)
    try:
        rows = importlib.import_module("sd_db.votes").rows(connection, repo=hoa)
    except ImportError:
        return {**_unknown(now, area, "this sd_db has no vote table: update the pack to migration 048"), "state": "error"}
    except sqlite3.Error as error:
        return {**_unknown(now, area, f"votes not read: {error}"), "state": "error"}
    return {"read": now, "area": area, "state": "read", "reason": "", "rows": rows, "repo": hoa}


def write_vote(payload: dict):
    """`POST /api/hoa/vote` (pack sd:8058): `{"key", "revision", "fields"}`, the write as `action_route` returns one.

    `revision` null adds the vote (`sd votes add`); a number edits it at that revision (`sd votes edit --if-revision`),
    and a vote at another one is refused as stale (409) with nothing written. `fields` are the text columns to set and an
    optional `state`; an empty state is none given, so the outcome sets it. `sd_db.votes` checks the columns.
    """
    key, revision, fields = payload.get("key"), payload.get("revision"), payload.get("fields")
    if set(payload) != {"key", "revision", "fields"} or not isinstance(key, str) or not isinstance(fields, dict) \
            or (revision is not None and (isinstance(revision, bool) or not isinstance(revision, int))) \
            or not all(isinstance(name, str) and isinstance(value, str) for name, value in fields.items()):
        raise ValueError("Send the vote's key, the revision read (null to add) and its fields as text.")

    def write(connection):
        try:
            votes = importlib.import_module("sd_db.votes")
        except ImportError:
            raise ValueError("this sd_db has no vote table: update the pack to migration 048") from None
        hoa, why = _hoa(connection)
        if hoa is None:
            raise ValueError(f"No vote written: {why}.")
        text = {name: value for name, value in fields.items() if name != "state"}
        state = fields.get("state") or None
        try:
            if revision is None:
                return {"vote": votes.add(connection, hoa, key, text, state=state)}
            return {"vote": votes.edit(connection, hoa, key, {**text, **({"state": state} if state else {})}, expected_revision=revision)}
        except votes.StaleVote as stale:
            raise workflow.StaleItem(str(stale)) from None

    return write


def realm_issues(connection, owns, *, now: str) -> dict:
    """sd:6164: a realm place's issues: the open Your issues rows `/api/issues` reads (`issues.with_github`), each
    with its `tracker`, whose repo the realm owns. A GitHub row outside the issue sources has no `repo_path`, so its
    registered checkout stands in; an upstream one has neither and stays off. `hidden` is issue Hide's (sd:6175);
    `issues_reason` names a source that did not read, and `issues_store` whether Hide's store did."""
    from . import issues, today_github
    from .documents_screen import views

    github = today_github.document(connection, now=now)
    found = issues.with_github(issues.document(connection), github)
    checkout = {f"github:{e['ref']}".lower(): e.get("checkout") for e in (*github["issues"], *github["settled"])}
    rows = [row for row in found["issues"] if str(row.get("state") or "open").lower() == "open"
            and owns(row["repo_path"] or checkout.get(str(row["key"]).lower()), "issue")]
    kept, store = views(connection)
    for row in rows:
        row["hidden"] = bool(kept.get(f"issue:{str(row['key']).lower()}", {}).get("hidden"))
    reason = "; ".join(why for why in (found["issues_error"], found.get("github_error", "")) if why)
    return {"issues": rows, "issues_reason": reason, "issues_store": {"available": not store, "reason": store}}


#: How many briefs are read before the area filter: every one the store holds, in practice; a page shows `ROWS`.
BRIEF_SCAN = 100_000


def briefs(connection, area: str, *, now: str) -> dict:
    """The area's briefs, in the Briefs page's row shape (`briefs_screen.document`).

    Each row's `new` is its read state, the brief's own `fields.read` (sd:11229), the one mark every brief view reads.
    """
    from . import briefs_screen

    jobs, unconfigured, unread = _family(connection, area)
    if unread:
        # The checkout's briefs could still be listed, but which series are the area's is unknown, not "none".
        return {**_unknown(now, area, unconfigured), "state": "error"}
    owns, why, unread = _place(connection, area)
    if unread:
        # The series briefs could still be listed, but which repos are the realm's is unknown, not "none".
        return {**_unknown(now, area, why), "state": "error"}
    if area == "personal":
        # sd:15772: Personal's briefs are those `placer` puts in no area, by repo and by the job of their series. Below
        # the two reads above (outside review, sd:15862): with either unread `placer` knows no row's area.
        mine = placer(connection)

        def personal(conn):
            got = briefs_screen._library().rows(conn, limit=BRIEF_SCAN)
            return [raw for raw in got if mine(repo=raw.get("repo"), job=series_job(str((raw.get("brief") or {}).get("series") or "")))
                    == "personal"][:briefs_screen.ROWS + 1]

        doc = briefs_screen.document(connection, now=now, reader=personal)
        return {"read": now, "area": area, "state": "error" if doc["reader"]["state"] == "error" else "read",
                "reason": doc["reader"]["reason"] or "", "rows": doc["briefs"], "reader": doc["reader"]}
    if area == "home":
        owns = None  # a brief always names a repo, and Home's rows have none: Home holds only its series' briefs
    if not jobs and owns is None:
        return _unknown(now, area, "; ".join(reason for reason in (why, unconfigured) if reason))
    wanted = set(jobs or ())

    def reader(conn):
        got = briefs_screen._library().rows(conn, limit=BRIEF_SCAN)
        return [raw for raw in got if (owns is not None and raw.get("repo") and owns(raw["repo"], "brief"))
                or series_job(str((raw.get("brief") or {}).get("series") or "")) in wanted][:briefs_screen.ROWS + 1]

    doc = briefs_screen.document(connection, now=now, reader=reader)
    state = "error" if doc["reader"]["state"] == "error" else "read"
    # A family not configured still leaves the checkout's briefs; the reason says what else would be read.
    reason = doc["reader"]["reason"] or unconfigured or why
    return {"read": now, "area": area, "state": state, "reason": reason or "",
            "rows": doc["briefs"], "reader": doc["reader"]}


def reports(connection, area: str, *, now: str, jobs) -> dict:
    """The reports of the area's family jobs, from the newest `reporting.reports` the Reports page reads.

    `details` is the Reports page's document (`reports_screen.document`) for those jobs alone, read through `jobs`, the
    operations backend: a row's Details on the place page are the Reports page's own (sd:5636), with the diff, the job's
    cadence and its commands.
    """
    from . import reports_screen

    if area == "personal":
        # sd:15772: Personal's reports are those `placer` puts in no area: of a job no area's family holds, and of no
        # area's pull request. The Reports page's document, cut to them, is their Details.
        for _, why, unread in (_family(connection, area), _place(connection, area)):
            if unread:  # `placer` knows no row's area then, and an empty list would say there are no reports
                return {**_unknown(now, area, why, jobs=[]), "state": "error"}
        mine, names = placer(connection), []
        doc = reports_screen.document(connection, now=now, jobs=jobs)
        if doc["reports"] is not None:
            kept = [report for report in doc["reports"] if report_area(mine, report["job"], report["basis"]) == "personal"]
            names = sorted({report["job"] for report in kept})
            doc = {**doc, "reports": kept, "jobs": [job for job in doc.get("jobs") or [] if job.get("name") in names],
                   "cadence": {job: said for job, said in (doc.get("cadence") or {}).items() if job in names}}
    else:
        names, unconfigured, unread = _family(connection, area)
        if names is None:
            return {**_unknown(now, area, unconfigured, jobs=[]), **({"state": "error"} if unread else {})}
        doc = reports_screen.document(connection, now=now, jobs=jobs, only=frozenset(names))
    if doc["reports"] is None:
        return {**_unknown(now, area, f"reports not read: {doc['sources']['reports']}", jobs=names), "state": "error"}
    keep = ("id", "title", "status", "at", "job", "attention", "exit", "ended", "followups")
    rows = [{key: row[key] for key in keep} for row in doc["reports"]]
    # A jobs or cadence read that failed leaves the rows; the view names it, so Details without a job's bar is not "no job".
    failed = [f"{source} ({why})" for source, why in doc["sources"].items() if why]
    return {"read": now, "area": area, "state": "read", "reason": f"Not read: {', '.join(failed)}." if failed else "", "rows": rows,
            "jobs": names, "limit": 200, "details": doc}
