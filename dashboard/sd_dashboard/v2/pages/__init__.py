"""The v2 pages, one module each (sd:2418).

Each module beside this one defines `PAGE`, a `Page`: the rail section it
fills, its routes and HTML file, and its API routes. The modules are enumerated when this package
loads, as `v2` enumerates `static/`, so a port adds a module here and edits no
shared line: `v2.PAGES`, `v2.SECTIONS`, `/ui/sections.js`, the server's API
dispatch are all built from `PAGES`.

A module imports its screen on first use, inside the function that reads it,
as `server.py` did: enumerating the pages runs no collector. What `PAGE` itself names (a `Command`, an upload's bounds)
is imported at the top.
"""

from __future__ import annotations

import importlib
import pkgutil
import re
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from ... import pack_module

__all__ = ["Action", "Api", "Area", "OFF", "PAGES", "PARTS", "Page", "Read", "Setting", "Upload", "attention", "collect", "place_views"]


@dataclass(frozen=True)
class Read:
    """What one request hands a page's read or write."""

    connection: Any = None
    now: str = ""
    path: str = ""
    parameters: dict = field(default_factory=dict)
    fleet: Any = None
    jobs: Any = None
    services: Any = None
    ports: Any = None
    #: The server's kept Metrics parts (sd:4955), `metrics_screen.SLOW` name -> document; None reads them now.
    metrics: Any = None
    #: The checkout commit the server started on (sd:3528), for Health's dashboard row.
    served_commit: Any = None
    #: Closes `connection` and gives the request's read slot back, once (sd:7898): a read that then waits on no store,
    #: such as Health's walkers, calls it first. None for a read the server did not open.
    release: Any = None
    #: The database's path, for a read that opens a connection of its own, as a page's `events` read does (sd:16126).
    database: Any = None
    #: `sample.MACHINE` on a sample (sd:15849): what a read shows in place of this machine. None reads the machine.
    machine: Any = None


@dataclass(frozen=True)
class Api:
    """One API route. `read(read)` answers a GET with a document (a 200) or `(status, document)`.

    `write(payload, principal)` is a POST, with `action_route`'s contract: it returns a callable that takes a write
    connection, or raises `ValueError`. Only a write the page alone posts registers here; one v1 also posts stays in
    `action_route`. `pattern` is a full-match regex for a path with an id, and `example` a path it matches, which the
    registry test requests. A route refuses a query string unless `query` is true. `limit` is the most bytes a POST's
    body may hold, as `routes.Route.limit`; 0 is the server's own bound (`server.MAX_BODY`). `session` false is for a raw
    read (`Page.raw`) alone (sd:16320): it answers with no session and gets no database connection, so its address must
    be one that only a read with a session hands out, as a design file's is. `post` true (sd:16358) hands `write` the whole
    `routes.Post`, the request's path and the server's backends with its principal, in place of the principal.
    """

    path: str = ""
    read: Callable | None = None
    write: Callable | None = None
    pattern: str = ""
    example: str = ""
    query: bool = False
    limit: int = 0
    session: bool = True
    post: bool = False

    def matches(self, path: str) -> bool:
        return path == self.path if self.path else re.fullmatch(self.pattern, path) is not None


@dataclass(frozen=True)
class Upload:
    """A raw upload route (sd:13737): the server stages a POST's bytes at `path` (`source_intake.stage`), under its hash,
    when the file's suffix is one of `suffixes` (lower case, with the dot) and it holds at most `limit` bytes."""

    path: str
    suffixes: tuple[str, ...]
    limit: int


@dataclass(frozen=True)
class Setting:
    """A setting row the page reads (sd:13737), which Settings' Dashboard section lists with `text` and saves.

    `lines` is a list, saved whole with its digest; any other row is one value. `pattern` is a value's full-match regex
    (a list of words gives a select) and `problems(text)` names what else is wrong with a text, none when it parses.
    """

    key: str
    text: str
    pattern: str = ""
    lines: bool = False
    problems: Callable[[str], list[str]] | None = None


@dataclass(frozen=True)
class Action:
    """A Run action of a page (sd:14967): `POST /api/actions/run` with `{"action": name, ...fields}` runs the
    `run_actions.Step` that `check(connection, values, jobs)` answers, as it runs a core action. `name` is
    `<prefix>.<verb>`, and the check refuses with a `ValueError` before anything ran."""

    name: str
    label: str
    check: Callable


@dataclass(frozen=True)
class Area:
    """Where a plugin page sits in the rail (sd:15772); its sub-menu is the page's `window.PAGE_VIEWS`.

    `icon` names a shell icon and `key` its `g` shortcut. The page is a dashboard of the rail's Areas group, by name, unless
    `group` names another group (Now, Work, Knowledge or Fleet): its entry then follows that group's own. `after` or `before` names the entry of that group the page follows or leads, and with no
    `group` the page joins that entry's group, as On-call follows Today; without either it sits by name. The operator's
    own order (Settings, Sidebar order) wins over both. `under` names a rail entry instead, and
    the page is that entry's sub-entry, as On-call is Today's; one that names a sub-entry (Reports, under Activity) sits
    beside it, under that entry's own entry, as the rail has two levels (sd:15862). `realm` is the `dashboard.realms` id the page stands for: the
    rail then lists the page and not the realm's built-in one, and each dashboard's Area pick names the area as the page.
    `type` says which kind of area `realm` is, `work` or `personal` (sd:16132, `places.area_types`); left out, personal."""

    icon: str
    key: str = ""
    realm: str = ""
    group: str = ""
    under: str = ""
    after: str = ""
    before: str = ""
    type: str = ""


@dataclass(frozen=True)
class Page:
    """One v2 page. `routes[0]` is the address the rail opens. A plugin's part with no page of its own (sd:16358) names no
    route and no `html`, and holds API routes, their `commands`, settings and `messages` alone: it is in `PARTS`, never in `PAGES`."""

    section: str
    routes: tuple[str, ...]
    html: str
    item: str
    api: tuple[Api, ...] = ()
    #: The rail badge (sd:3446): the path of the read whose document carries the page's `attention`, `{state, n, what}`,
    #: the one place its rule lives. `live` runs that read after each `/ui/sections.js` request, off the request (sd:9310),
    #: for a page that reads the database alone; any other page shows what its own last read carried (`v2.Badges`). Empty: the page has no badge.
    count: str = ""
    live: bool = False
    name: str = ""
    #: Further addresses the page serves with another file, each `(full-match regex, html)`: a row's own page (sd:11214).
    more: tuple[tuple[str, str], ...] = ()
    #: What the core does for the page beyond its routes (sd:13737): the POSTs the execution journal records
    #: (`command_journal.Command`), its raw upload routes, and the setting rows Settings edits for it.
    commands: tuple[Any, ...] = ()
    uploads: tuple[Upload, ...] = ()
    settings: tuple[Setting, ...] = ()
    #: Its Run actions, and its GETs outside `/api/` (sd:14967), under `/<prefix>/`, for a page's session alone
    #: unless `Api.session` is false. A raw read answers `(status, bytes, type, headers)`, such as a redirect or a
    #: download, or `(status, text)` for the error page.
    actions: tuple[Action, ...] = ()
    raw: tuple[Api, ...] = ()
    #: Where the page sits in the rail (sd:15772); None lists it under the area its plugin's `area` key
    #: names (sd:16137, `places.setting_areas`), else under Plugins.
    area: Area | None = None
    #: The rows the plugin adds to Issues' Your issues (sd:15772): `issues(read)` returns `{key, title}` rows, each with
    #: `tracker`, `ref`, `url`, `state`, `reason` and `updated_at` where it has them. Each row is the plugin's area's.
    issues: Callable | None = None
    #: The preview item the page belongs to (sd:15925): it registers, when the server starts, only where the switch
    #: names that item (`sd_lib.preview_on`). A switch that does not read raises: unknown, never off. 0 is always there.
    preview: int = 0
    #: The page's kind on Activity and Today's Timeline (sd:16126): `events(read)` returns `{key, time, title, state}` rows,
    #: `state` ok, caution or warning, each with `detail` and `url` where it has them (`activity_screen.contributed`).
    events: Callable | None = None
    #: What the plugin feeds Messages (sd:15850): `messages(read)` returns `watchers`, groups as `sd_db.messages.read` answers
    #: them, and where it has them `problems`, `list`, `mentions` and `digest`. Mark read posts `{watcher, to}` to its
    #: write at `/api/<prefix>/read`.
    messages: Callable | None = None

    @property
    def prefix(self) -> str:
        """A plugin page's or part's prefix, from an address the loader holds under it."""
        where = self.routes[0] if self.routes else (self.api[0].path or self.api[0].example).removeprefix("/api")
        return where.split("/")[1]


def attention(states, what: dict[str, str]) -> dict:
    """A page's rail badge from its rows' states (sd:3446): the louder of warning and caution, and how many rows carry it.

    `what` names the count for `warning` and `caution`; an `ok` badge counts nothing and says what was looked for.
    """
    states = list(states)
    warning, caution = states.count("warning"), states.count("caution")
    state = "warning" if warning else "caution" if caution else "ok"
    return {"state": state, "n": warning or caution, "what": what.get(state, what["caution"])}


def place_views(area: str, kinds=("tasks", "briefs", "reports")) -> tuple[Api, ...]:
    """A place page's Tasks, Briefs and Reports reads (`places`), at `/api/<area>/<view>`: each view its own document."""

    def view(kind: str) -> Api:
        def read(read: Read):
            from ... import places

            # A Reports row's Details read the jobs as the Reports page does (sd:5636).
            return getattr(places, kind)(read.connection, area, now=read.now, **({"jobs": read.jobs} if kind == "reports" else {}))

        return Api(f"/api/{area}/{kind}", read)

    return tuple(view(kind) for kind in kinds)


#: Each page left out because its `preview` item is not on (sd:16352), by module path: what turning the item on adds.
OFF: dict[str, Page] = {}


def collect(paths, package: str) -> tuple[Page, ...]:
    """Every module's `PAGE` under `paths`, in module-name order, less one whose `preview` item is not on; a module
    without one fails the import."""
    found = []
    for module in sorted(name for _, name, _ in pkgutil.iter_modules(paths)):
        page = getattr(importlib.import_module(f"{package}.{module}"), "PAGE", None)
        if not isinstance(page, Page):
            raise ImportError(f"{package}.{module} defines no PAGE: every module in the page registry is one page")
        if page.preview and not pack_module("sd_lib").preview_on(page.preview):
            OFF[f"{package}.{module}"] = page
            continue
        OFF.pop(f"{package}.{module}", None)
        found.append(replace(page, name=module))
    return tuple(found)


#: Every registered page.
PAGES = collect(__path__, __name__)

#: The plugins' parts with no page of their own (`v2.extend`).
PARTS: tuple[Page, ...] = ()
