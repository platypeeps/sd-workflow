"""The dashboard's default UI: the design source's shell, and the pages built on it so far (sd:2163).

The design source is ui-design `products/system/` (`design.md`, `designs/pages/`
and `foundation/`); `static/` holds its shell, tokens and fonts as the files the
dashboard policy allows (`default-src 'self'`: no inline style or script, no
font from another origin). `static/shell.js` marks each change from the
reference with `build:`.

A page is one HTML file beside this module, registered by its own module in
`pages/` (sd:2418): `PAGES`, `SECTIONS` and its API routes (`api`, `action`)
are built from that enumeration, so a port edits no line here. `dashboard.sh pages`
prints the map. The assets are what `static/` holds, enumerated from the
directory when the module loads: a file added there is served, and nothing
outside it can be.

Each asset is linked as `/ui/<name>?v=<digest>`, from `VERSIONS`, the map of
digests computed when this module loads (sd:2141): `page` adds the query to the
page's links, and `asset` adds it to a stylesheet's `url(...)` references, so a
font change changes the stylesheet's digest too. `sd_dashboard.caching` says
when the server may cache an answer for good. `/ui/sections.js` is the one
exception: the server writes it on each request (`sections`), unversioned and
`no-store`, because it carries every page's rail badge (sd:3446, `Badges`).

Since sd:2163 the pages are served at the root (`/today`) and the assets under
`/ui/`, a prefix no v1 route uses; v1 keeps `/static/`. A `/v2/` address is a
404 (sd:11307).
"""

from __future__ import annotations

import itertools
import json
import os
import re
import sys
import threading
from dataclasses import asdict, replace
from pathlib import Path

from .. import caching
from . import pages as registry

__all__ = ["ASSETS", "Badges", "PAGES", "SECTIONS", "VERSIONS", "action", "api", "asset", "digests", "extend", "listing",
           "page", "raw", "raw_answer", "run_action", "run_actions", "sections", "settings", "upload"]

HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"

#: Route path -> page file, from every registered page's routes. Today's include `/`: the new design is the default.
PAGES = {route: entry.html for entry in registry.PAGES for route in entry.routes}

#: The shell's map: a registered section opens its page's first route. The shell reads it as /ui/sections.js.
SECTIONS = {entry.section: entry.routes[0] for entry in registry.PAGES}

TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".woff2": "font/woff2",
    ".txt": "text/plain; charset=utf-8",
    ".svg": "image/svg+xml; charset=utf-8",
    # A plugin's static page, an Archify diagram, answers under the documents policy (sd:14980).
    ".html": "text/html; charset=utf-8",
}


def _enumerate() -> dict[str, str]:
    found = {}
    for directory, _, files in os.walk(STATIC):
        for name in files:
            path = Path(directory) / name
            kind = TYPES.get(path.suffix)
            if kind:
                found[path.relative_to(STATIC).as_posix()] = kind
    return found


#: Published name (relative to /ui/) -> content type, for the files in `static/`; `sections.js` is the server's.
ASSETS = _enumerate()


def part(section: str) -> bool:
    """Whether a plugin's part that has no page serves (`registry.PARTS`): Sessions, Jira (sd:16365), Publishing or Experiments."""
    return any(entry.section == section for entry in registry.PARTS)


def sessions() -> bool:
    """Whether the Sessions plugin serves (sd:16358). Off, nothing here starts a Claude session or asks herdr for one."""
    return part("Sessions")


def herdr() -> str | None:
    """Why Fix, Grill and the other herdr commands cannot start a session here, or "" (sd:11306): `SHELL_HERDR`. None while
    the Sessions plugin is off: no page draws them then."""
    if not sessions():
        return None
    from ..fix_session import HERDR

    return "" if os.access(HERDR, os.X_OK) and HERDR.is_file() else "herdr not installed: local-herdr/herdr.sh is missing"


def parse_rail_order(text: str) -> tuple[dict[str, list[str]], list[str]]:
    """The `dashboard.rail_order` row's `order|<group>|<entry>, <entry>` lines as `{group: [entry, ...]}`, and one problem
    per line that was not read (sd:15772)."""
    from ..documents import pipe_lines

    found: dict[str, list[str]] = {}
    problems = []
    for number, line, fields in pipe_lines(text):
        if len(fields) != 3 or fields[0] != "order" or not fields[1] or not fields[2]:
            problems.append(f"line {number}: not order|<group>|<entry>, <entry>: {line}")
        else:
            found[fields[1]] = [name.strip() for name in fields[2].split(",") if name.strip()]
    return found, problems


def rail_order(connection) -> dict[str, list[str]]:
    """The operator's own order of the rail's dashboards, by group; none when the row is unset or did not read."""
    from .. import setting_rows

    try:
        text, _, problem = setting_rows.text(connection, "dashboard.rail_order")
    except Exception:  # noqa: BLE001 - the rail then keeps its default order
        return {}
    return {} if problem or not text else parse_rail_order(text)[0]


def first_run(connection) -> bool:
    """Whether this is a machine before its first repository (sd:15772): Today then leads with Get started."""
    from sd_db import repos

    try:
        return not repos.registered(connection)
    except Exception:  # noqa: BLE001 - a store that did not read is no first run
        return False


def page_root(label: str) -> str:
    """The checkout the code of the page `label` comes from: its plugin's root (empty when the plugin names none), else
    the core's. The Feedback button's issue link and the item it files both go there (sd:15969)."""
    from . import plugins

    for entry in registry.PAGES[len(CORE):]:
        if entry.section == label:
            prefix = entry.routes[0].split("/")[1]
            return next((row["root"] for row in plugins.LOADED if row["prefix"] == prefix and row.get("root")), "")
    return str(Path(__file__).resolve().parents[3])


def sections(badges: dict | None = None, realms: list | None = None, pins: list | None = None, order: dict | None = None,
             first: bool = False, feedback: bool = True, preview: dict | None = None, sample: bool = False, placed: dict | None = None) -> bytes:
    """`/ui/sections.js`: the rail's section map, as `SHELL_COUNTS` each page's kept badge from `Badges.read`, and as
    `SHELL_REALMS` the realms the dashboard.realms row names (sd:5064), each `{id, label, place}`, which Tasks and Writing
    draw as views; `place` is the icon of a realm with a report family of its id, which the rail lists as a place (sd:5663).
    `SHELL_PARTS` names each plugin part with no page (sd:16364): a page draws no control of a built-in one it leaves out.
    `SHELL_PLUGINS` names each plugin page, `{label, route, views}`, which the rail and the palette list under Plugins (sd:12383),
    or where the page's `pages.Area` says (sd:15772), or for a page that declares none, under the area `placed` gives its
    plugin (`places.setting_areas`, sd:16137): the operator's own setting, which the server passes only with a session.
    One that placed nothing is the entry's `unplaced`, the reason the page then shows. `SHELL_INSTALLED` names each registered plugin, `{id, label}`,
    each a view of Settings.
    `SHELL_VIEWS` is each page's views, `{section: [{id, label}]}` (`plugins.page_views`): the rail lists an entry's own
    views on the pages under it, where the entry's scripts do not run (sd:15969). Today's are its pins too.
    `SHELL_ORDER` is the operator's own order of the rail's dashboards, by group (`rail_order`).
    `TODAY_PINS` is each `documents.conf` pin that is served now, `{id, label, href}`, which Today draws as a view (sd:14637),
    but one of a document root named as a plugin page's route, which that page reads here and shows (sd:15772, sd:16092);
    the pins name the operator's own documents, so the server passes them only to a request with a session.
    `SHELL_PREVIEW` is what a preview server shows, `{items, data}` (`preview.mode`, sd:15925), which the shell's strip says;
    null on any other.
    `SHELL_FEEDBACK` names the repository of the core's code and of each plugin page's, so it is empty without
    `feedback`, which the server sets only for a request with a session (sd:15865). `SHELL_SAMPLE` says that every row is
    sample data (`dashboard.sh serve --sample`, sd:15849), which the shell says on every page."""
    lines = ["// The rail's section map, written by sd_dashboard/v2/__init__.py from the page registry in sd_dashboard/v2/pages/ (sd:2418),",
             "// and each page's rail badge, written on this request (sd:3446)."]
    from .. import forge, places
    from . import plugins

    #: A realm an area page stands for goes by the page's name, on every page that lists realms (sd:15772).
    named, types = places.plugin_areas(), places.area_types()
    added = registry.PAGES[len(CORE):]

    def place(entry) -> dict:
        if entry.area:
            return {"area": asdict(entry.area)}
        area, why = (placed or {}).get(entry.routes[0].split("/")[1], ("", ""))
        if area:
            return {"area": asdict(registry.Area("package", under=named.get(area, "Personal")))}
        return {"unplaced": why} if why else {}

    pins = pins or []
    mine = [pin for pin in pins if not any(pin["href"].startswith(f"/documents{entry.routes[0]}/") for entry in added)]
    views = {entry.section: plugins.page_views(HERE / entry.html) for entry in registry.PAGES}
    if mine:
        views["Today"] = [*views["Today"], *({"id": pin["id"], "label": pin["label"]} for pin in mine)]
    for key, value in (("SHELL_PAGES", SECTIONS),
                       ("SHELL_COUNTS", {"pages": badges or {}}),
                       ("SHELL_REALMS", [{"id": r["id"], "label": named.get(r["id"], r["label"]), "place": r.get("place")} for r in realms or []]),
                       ("SHELL_HERDR", herdr()),
                       ("SHELL_PARTS", [entry.section for entry in registry.PARTS]),
                       ("SHELL_PLUGINS", [{"label": entry.section, "route": entry.routes[0], "views": [view["label"] for view in views[entry.section]],
                                           **place(entry)}
                                          for entry in added]),
                       ("SHELL_VIEWS", {section: found for section, found in views.items() if found}),
                       ("SHELL_INSTALLED", plugins.menu()),
                       ("SHELL_AREAS", [{"id": "personal", "label": "Personal", "type": "personal"}, *(
                           {"id": key, "label": label, "type": types.get(key, "personal")} for key, label in sorted(
                           named.items(), key=lambda pair: pair[1].lower()))]),
                       ("SHELL_ORDER", order or {}),
                       ("SHELL_FIRST_RUN", bool(first)),
                       ("SHELL_PREVIEW", preview),
                       ("SHELL_SAMPLE", sample),
                       # The feedback link (operator 2026-12-24): the core's repository, and each plugin page's own.
                       ("SHELL_FEEDBACK", {"core": forge.feedback_url(page_root("")), "pages": {
                           entry.section: url for entry in added
                           for url in [forge.feedback_url(page_root(entry.section))] if url}} if feedback else {}),
                       ("TODAY_PINS", pins)):
        lines.append(f"window.{key} = {json.dumps(value)};")
    return ("\n".join(lines) + "\n").encode("utf-8")


STATES = ("ok", "caution", "warning", "unknown")


def _attention(document) -> dict | None:
    """A read document's `attention`, `{state, n, what}`, or None when it carries none of that shape."""
    found = document.get("attention") if isinstance(document, dict) else None
    if (not isinstance(found, dict) or set(found) != {"state", "n", "what"} or found["state"] not in STATES
            or type(found["n"]) is not int or found["n"] < 0 or not isinstance(found["what"], str)):
        return None
    return found


class Badges:
    """Each page's rail badge (sd:3446), one per server.

    A page names the read whose document carries its `attention` (`Page.count`). Every page shows what its last read
    carried, kept here with that read's time, so the rail never waits on the network, launchd, a slow file walk or a
    live read (sd:9310): a `live` page's read runs again after each `/ui/sections.js` request, on a thread of its own
    (`refresh_later`), and the next request shows it; every other page's read is the page's own. A failed or shapeless read leaves
    `unknown`, never the value before it, and a read that started earlier never replaces one that started later: each
    read takes a ticket as it starts, since two reads can start in one second. The values live in memory: a restarted
    server shows no such badge until the page is read again.
    """

    def __init__(self):
        self._last: dict[str, tuple[int, dict]] = {}
        self._lock = threading.Lock()
        self._tickets = itertools.count(1)
        self._worker: threading.Thread | None = None

    def ticket(self) -> int:
        """The order of a read that starts now."""
        with self._lock:
            return next(self._tickets)

    def remember(self, path: str, document, now: str, ticket: int | None = None) -> None:
        """Keep the badge in `document`, read at `now` from `path`, for the page that names `path` as its count.
        `ticket` is the read's, taken as it started; none means a read that starts and ends now."""
        page = next((entry for entry in registry.PAGES if entry.count == path and not entry.live), None)
        if page is None:
            return
        found = _attention(document) or {"state": "unknown", "n": 0, "what": f"{page.section} read failed"}
        with self._lock:
            ticket = next(self._tickets) if ticket is None else ticket
            if self._last.get(page.section, (0, None))[0] < ticket:
                self._last[page.section] = (ticket, {**found, "at": now})

    def read(self) -> dict:
        """Section -> badge: each page's last one, the live pages' from the last `refresh`. Runs no read."""
        with self._lock:
            return {section: dict(value) for section, (_, value) in self._last.items()}

    def refresh(self, read, connected: bool = True) -> None:
        """Run each live page's read now and keep its badge with `read.now`. With no database (`connected` false) a
        live page is unknown and its read does not run."""
        ticket = self.ticket()
        for entry in registry.PAGES:
            if not (entry.count and entry.live):
                continue
            badge = None
            if connected:
                try:
                    route = api(entry.count)[1]
                    answer = route.read(replace(read, path=entry.count))
                    status, document = answer if isinstance(answer, tuple) else (200, answer)
                    badge = _attention(document) if status == 200 else None
                except Exception as problem:  # noqa: BLE001 - one page's failed count must not take the others with it
                    print(f"rail badge for {entry.section} failed: {problem!r}", file=sys.stderr)
            found = badge or {"state": "unknown", "n": 0, "what": f"{entry.section} not read"}
            with self._lock:
                if self._last.get(entry.section, (0, None))[0] < ticket:
                    self._last[entry.section] = (ticket, {**found, "at": read.now})

    def refresh_later(self, run) -> None:
        """Start `run`, which calls `refresh`, on a thread, unless the one started before is still running."""
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return
            self._worker = threading.Thread(target=run, name="rail-badges", daemon=True)
            self._worker.start()

    def settle(self, timeout: float = 30.0) -> None:
        """Wait for the running refresh, if any (tests)."""
        worker = self._worker
        if worker is not None:
            worker.join(timeout)


def _stylesheet(name: str, body: bytes, versions: dict[str, str]) -> bytes:
    """A stylesheet's relative `url(...)` references, each with `?v=` when `versions` names its file."""
    folder = Path(name).parent

    def versioned(match: re.Match) -> str:
        target = (folder / match.group(2)).as_posix()
        version = versions.get(target)
        return match.group(0) if version is None else f"url({match.group(1)}{match.group(2)}?v={version}{match.group(1)})"

    text = body.decode("utf-8")
    return re.sub(r"url\((['\"]?)([A-Za-z0-9_][A-Za-z0-9_./-]*)\1\)", versioned, text).encode("utf-8")


def _served(name: str, root: Path, versions: dict[str, str]) -> bytes:
    """The bytes `/ui/<name>` answers with: the file, or a stylesheet with its references versioned."""
    body = (root / name).read_bytes()
    return _stylesheet(name, body, versions) if name.endswith(".css") else body


def digests(root: Path = STATIC) -> dict[str, str]:
    """Published name -> the digest of the bytes it is served as, for the assets under `root`.

    Stylesheets last: their bytes carry the digests of the files they name.
    """
    names = {name for name in ASSETS if (root / name).is_file()}
    versions = {name: caching.digest(_served(name, root, {})) for name in sorted(names) if not name.endswith(".css")}
    for name in sorted(names):
        if name.endswith(".css"):
            versions[name] = caching.digest(_served(name, root, versions))
    return versions


#: Every asset's digest when the server started; the pages link these (sd:2141).
VERSIONS = digests()


#: The core pages, as `pages/` enumerates them; `extend` adds plugin pages after them (sd:12087).
CORE = registry.PAGES
#: A plugin's static files by published name, `<prefix>/<name>`, each its bytes and type as read at load (sd:12087).
PLUGIN_ASSETS: dict[str, tuple[bytes, str]] = {}
#: A plugin page's HTML by its absolute path, as read at load with its routes (lane review of sd:12211).
PLUGIN_HTML: dict[str, str] = {}


def extend(pages, assets: dict[str, tuple[bytes, str]], html: dict[str, str]) -> None:
    """Serve the core pages and these plugin pages, files and HTML, in place of any added before (`plugins.install`).

    `PAGES`, `SECTIONS`, `ASSETS` and `VERSIONS` change in place, so a module that imported them sees the change.
    Nothing here reads a file: `plugins.load` read them, inside its per-plugin failure boundary.
    """
    registry.PAGES = CORE + tuple(entry for entry in pages if entry.routes)
    registry.PARTS = tuple(entry for entry in pages if not entry.routes)
    PAGES.clear()
    PAGES.update({route: entry.html for entry in registry.PAGES for route in entry.routes})
    SECTIONS.clear()
    SECTIONS.update({entry.section: entry.routes[0] for entry in registry.PAGES})
    for name in PLUGIN_ASSETS:
        ASSETS.pop(name, None)
        VERSIONS.pop(name, None)
    PLUGIN_ASSETS.clear()
    PLUGIN_ASSETS.update(assets)
    for name, (body, kind) in assets.items():
        ASSETS[name] = kind
        VERSIONS[name] = caching.digest(body)
    PLUGIN_HTML.clear()
    PLUGIN_HTML.update(html)


def page(path: str) -> str | None:
    """The page at a route, its asset links carrying `?v=`, or None when the path is not one."""
    name = PAGES.get(path) or next((html for entry in registry.PAGES for pattern, html in entry.more
                                    if re.fullmatch(pattern, path)), None)
    if name is None:
        return None
    text = PLUGIN_HTML[name] if name in PLUGIN_HTML else (HERE / name).read_text(encoding="utf-8")
    return caching.with_icons(caching.link(text, "/ui/", VERSIONS))


def api(path: str):
    """The registered page or part and API route that answer a GET at `path`, or None."""
    for entry in (*registry.PAGES, *registry.PARTS):
        for route in entry.api:
            if route.read and route.matches(path):
                return entry, route
    return None


def action(path: str):
    """The registered write that answers a POST at `path`, or None; a write v1 posts too stays in `action_route`."""
    for entry in (*registry.PAGES, *registry.PARTS):
        for route in entry.api:
            if route.write and route.matches(path):
                return route
    return None


def upload(path: str):
    """The raw upload route a page declares at `path` (sd:13737), or None."""
    return next((entry for page in registry.PAGES for entry in page.uploads if entry.path == path), None)


def raw(path: str):
    """The page and raw GET route that answer at `path` (sd:14967), or None."""
    return next(((page, entry) for page in registry.PAGES for entry in page.raw if entry.matches(path)), None)


def raw_answer(entry, read) -> tuple:
    """What a raw route answers, `(status, bytes, type, headers)` or `(status, text)`, checked before a byte leaves: a
    newline in a header would start another, and a non-ASCII one would end the answer half sent."""
    answer = entry.read(read)
    status, body, *sent = answer
    if sent:
        kind, headers = sent
        whole = isinstance(body, bytes) and all(isinstance(text, str) and text.isascii() and text.isprintable()
                                                for text in (kind, *headers, *headers.values()))
    else:
        whole = isinstance(body, str)
    if type(status) is not int or not whole:
        raise ValueError(f"{read.path} answers no (status, bytes, type, headers) or (status, text)")
    return answer


def run_actions() -> dict:
    """Each Run action a page declares, by name: its label and check, as `run_actions.ACTIONS` holds the core's (sd:14967)."""
    return {entry.name: (entry.label, entry.check) for page in registry.PAGES for entry in page.actions}


def run_action(ending: str) -> str:
    """The loaded plugin action named `<prefix>.<ending>`, or "" unless exactly one plugin declares it (sd:16366): a built-in
    page offers a writing plugin's action, as the core names no such plugin's prefix."""
    found = [name for name in run_actions() if name.partition(".")[2] == ending]
    return found[0] if len(found) == 1 else ""


def settings() -> dict:
    """Each setting row a page or part declares, `pages.Setting` by key, in page order (sd:13737)."""
    return {entry.key: entry for page in (*registry.PAGES, *registry.PARTS) for entry in page.settings}


def listing() -> list[str]:
    """The rail and palette map, one tab-separated line per target, as `dashboard.sh pages` prints it.

    A registered page is `section, address, new, item`.
    """
    return [f"{entry.section}\t{entry.routes[0]}\tnew\t{entry.item}" for entry in registry.PAGES]


def asset(name: str) -> tuple[bytes, str] | None:
    """One file from `static/`, by its exact published name, or None."""
    kind = ASSETS.get(name)
    if kind is None:
        return None
    if name in PLUGIN_ASSETS:
        return PLUGIN_ASSETS[name]
    return _served(name, STATIC, VERSIONS), kind


