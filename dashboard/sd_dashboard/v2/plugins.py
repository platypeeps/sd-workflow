"""Plugin pages (sd:12087): each registered plugin's `dashboard.pages` folder, loaded once when the server starts.

`sd plugin list --json` names each plugin's folder. The folder's modules define `PAGE`, as the core pages in `pages/`
do, and are imported by `pages.collect` under a package of their own, `sd_plugin_pages_<prefix>`; a page's HTML sits in
the folder and its `static/` files serve at `/ui/<prefix>/<name>`. Plugin code is the operator's own, registered by an
explicit `sd plugin add`, and runs in this process as a core page does.

A plugin whose pages cannot serve is skipped whole, and Health names why (`SKIPPED`): its manifest does not read or
carries an error, a module raises on import, a route or API path sits outside `/<prefix>` and `/api/<prefix>`, a
route, section or static name collides with a core one, its HTML is not a file inside the folder, a file does not
read, or what `PAGE` declares beyond its routes does not check (`_undeclarable`, sd:13737): a journal command or an
upload outside `/api/<prefix>/`, an upload at another POST's address, a setting row another page, the core or a
manifest's `config` holds, a Run action not named `<prefix>.<name>` or named twice, or a raw route outside `/<prefix>/`
or at a page's address (sd:14967). Core pages and the other plugins keep serving. A plugin's HTML and static bytes are read
here, with its routes, so all three change together, on the next start (lane review of sd:12211). `LOADED` names each
plugin read and the commit its checkout was at, for Health's row beside the served commit: a lifecycle verb needs a
restart, and a stale load shows there.

`read` is `sd plugin api PATH` (sd:14782): one plugin page's GET, run in the caller's process on its own read-only
connection as the server's `_api` runs it, with no browser session and no fleet, jobs or services backend.
"""

from __future__ import annotations

import functools
import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

__all__ = ["LOADED", "SKIPPED", "install", "load", "read"]

#: `sd plugin list --json`'s ceiling: it reads every manifest and each checkout's head.
LIST_SECONDS = 30.0

#: Each plugin read at the start: `{prefix, root, head, name, area_key, repos_key, routes}`; `area_key` says that its
#: manifest declares the `area` key (sd:16137, `places.setting_areas`), `repos_key` the `repos` key (`places.plugin_repos`).
LOADED: list[dict] = []
#: Each plugin whose pages were skipped: `{prefix, root, head, why}`.
SKIPPED: list[dict] = []

#: The start check a replacement must pass, as for a changed build: it answers why the new start fails, "" when it
#: starts. `main` sets it for the LaunchAgent's `--config` start only. The Settings restart (sd:15418) refuses without
#: it, as nothing would bring the dashboard back, and on its reason, as launchd would loop a start that fails.
PROBE: Callable[[], str] | None = None
#: When the Settings restart stops the server (`time.monotonic()`), or None. The server's tick reads it and exits as
#: for a changed build; the delay lets the restart's own answer reach the page first.
RESTART_AFTER: float | None = None
RESTART_SECONDS = 1.0


def restart_due() -> bool:
    """Whether the Settings restart's deadline has come: the server's tick then exits for launchd to start it again."""
    return RESTART_AFTER is not None and time.monotonic() >= RESTART_AFTER


def listed() -> list[dict]:
    """The registered plugins, as this checkout's `bin/sd plugin list --json` prints them; `ValueError` when not read."""
    from .. import pack_library

    sd = pack_library().parent / "bin" / "sd"
    try:
        done = subprocess.run([sys.executable, str(sd), "plugin", "list", "--json"], capture_output=True, text=True,
                              timeout=LIST_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"sd plugin list did not answer: {error}") from None
    if done.returncode:
        raise ValueError(f"sd plugin list exited {done.returncode}: {(done.stderr.strip().splitlines() or [''])[0]}")
    try:
        entries = json.loads(done.stdout)
    except ValueError:
        entries = None
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise ValueError("sd plugin list --json printed no list of plugins")
    return entries


def menu() -> list[dict]:
    """Each registered plugin as Settings lists it, `{id, label}` (sd:15772): its manifest's `name`, else its area page's name, else
    its only page's, else its prefix. A skipped one is listed too: its settings page says why."""
    from . import CORE, registry

    found: list[dict] = []
    for entry in (*LOADED, *SKIPPED):
        prefix = entry.get("prefix")
        if not prefix or any(row["id"] == prefix for row in found):
            continue
        own = [page for page in registry.PAGES[len(CORE):] if _under(page.routes[0], prefix)]
        named = [page for page in own if page.area] or own
        name = entry.get("name")  # the manifest's own, before a page's
        found.append({"id": prefix, "label": name if isinstance(name, str) and name else named[0].section if len(named) == 1 else prefix})
    return sorted(found, key=lambda row: row["label"].lower())


def _package(prefix: str, folder: Path) -> str:
    """A package named for the plugin whose search path is its folder, so `pages.collect` imports its modules."""
    name = f"sd_plugin_pages_{prefix}"
    for loaded in [m for m in sys.modules if m == name or m.startswith(name + ".")]:
        del sys.modules[loaded]
    spec = importlib.machinery.ModuleSpec(name, None, is_package=True)
    spec.submodule_search_locations = [str(folder)]
    sys.modules[name] = importlib.util.module_from_spec(spec)
    return name


def _under(value: str, prefix: str) -> bool:
    return value == f"/{prefix}" or value.startswith(f"/{prefix}/")


#: The engine's own parser (sd:15897): a count of parentheses took one in a comment or a class for a group's.
_PARSER = importlib.import_module("re._parser")


@functools.lru_cache(maxsize=512)
def _starts(pattern: str) -> list[tuple[str, bool]]:
    """What each address `pattern` matches starts with, one entry for each choice the pattern names, and whether that is
    the whole address: `/api/(items|notes)/[0-9]+` starts `/api/items/` and `/api/notes/`, with more after each."""
    tree = _PARSER.parse(pattern)
    return [("", False)] if tree.state.flags & re.IGNORECASE else _walk(tree)


def _walk(tree) -> list[tuple[str, bool]]:
    """`_starts` of one parsed sequence. A part that is not plain text, a choice of it or a group of it ends the start
    there; so does the part that would make more than 256 of them."""
    starts = [("", True)]
    for kind, value in tree:
        if kind is _PARSER.LITERAL:
            step = [(chr(value), True)]
        elif kind is _PARSER.IN and all(one is _PARSER.LITERAL for one, _ in value):
            step = [(chr(code), True) for _, code in value]
        elif kind is _PARSER.BRANCH:
            step = [start for branch in value[1] for start in _walk(branch)]
        elif kind is _PARSER.SUBPATTERN and not (value[1] or value[2]):  # with no flags of its own
            step = _walk(value[3])
        elif kind in (_PARSER.MAX_REPEAT, _PARSER.MIN_REPEAT) and value[0]:  # at least once
            step = [(text, False) for text, _ in _walk(value[2])]
        else:
            step = [("", False)]
        if len(starts) * len(step) > 256:
            step = [("", False)]
        starts = [(text + more, ends) for text, whole in starts for more, ends in (step if whole else [("", False)])]
    return starts


def _overlap(pattern: str, other: str) -> bool:
    """Whether some address could match both patterns (sd:15862). Decided where either names a whole address. Two real
    patterns are compared by their starts, the plain text each match begins with: with starts that differ they share no
    address, and with starts that agree they are taken to share one, as nothing here decides more of a pattern. A
    route tried at the other's example alone let `/api/items/.*` pass with an example the core does not answer."""
    return any(re.fullmatch(other, mine) if mine_whole else re.fullmatch(pattern, theirs) if theirs_whole
               else mine.startswith(theirs) or theirs.startswith(mine)
               for mine, mine_whole in _starts(pattern) for theirs, theirs_whole in _starts(other))


def _within(pattern: str, under: str) -> bool:
    """Whether every address `pattern` matches starts with `under`: each branch of a `|` is held to
    it. Read off the pattern's text, `/ex/ok|/zz/page` passed for `ex` and answered another plugin's address
    (outside review, sd:15862), and so does `/zz/?other`, which matches `/zzother` (closing review, sd:15862)."""
    return all(start.startswith(under) for start, _ in _starts(pattern))


def _core_request(method: str, api) -> bool:
    """Whether a route of `routes.py`'s table answers where `api` would (sd:15785): the server asks a plugin page first,
    so such a route took the core's request. By the two routes' patterns (`_overlap`), not by one example of each."""
    from ..routes import ROUTES

    return any(route.method == method and _overlap(api.pattern or api.path, route.pattern)
               for routes in ROUTES.values() for route in routes)


def _html(page) -> list[str]:
    """The files a page serves; a part with no page serves none."""
    return [*([page.html] if page.routes else []), *(html for _, html in page.more)]


def _problem(page, prefix: str, folder: Path, core_routes: set, core_sections: set, core_more: list, taken: set) -> str:
    """Why one plugin page cannot serve, or "". `core_more` is the core pages' detail addresses, and `taken` the
    section names the plugin pages loaded so far hold."""
    from .pages import Area, Page

    # `routes[0]` names a page on the rail and in Health (lane review of sd:12211). A part with none holds its API (sd:16358, sd:16364), and what feeds Messages (sd:15850).
    if not page.routes and (not page.api or page != Page(
            page.section, (), "", page.item, api=page.api, name=page.name, commands=page.commands, preview=page.preview,
            settings=page.settings, messages=page.messages)):
        return "a page has no route, and a part without one declares API routes, their commands, settings and messages alone"
    if page.messages is not None and not (callable(page.messages) and any(
            api.write and api.path == f"/api/{prefix}/read" for api in page.api)):
        return f"a part that feeds Messages takes a function, and the write /api/{prefix}/read for Mark read"
    for route in page.routes:
        if not _under(route, prefix):
            return f"route {route} is outside /{prefix}"
        # A core detail address too (outside review, sd:15862): `v2.page` asks exact routes first, so `/items/7` took the item page.
        if route in core_routes or any(re.fullmatch(pattern, route) for pattern in core_more):
            return f"route {route} collides with a core page"
    if page.area is not None and not (
            isinstance(page.area, Area) and re.fullmatch(r"[a-z0-9-]+", page.area.icon)
            and re.fullmatch(r"[a-z]?", page.area.key) and re.fullmatch(r"(?:[a-z0-9][a-z0-9-]*)?", page.area.realm)):
        return "its area takes an icon name, a one-letter key and a realm id"
    if page.area is not None and page.area.type != "" and not (page.area.type in ("work", "personal") and page.area.realm):
        return "its area's type is work or personal, on a page that names a realm"
    # sd:15785: Personal is every row no area claims, and `all` is every area; a page that took one emptied Personal.
    if page.area is not None and page.area.realm in ("personal", "all"):
        return f"its area claims the realm {page.area.realm}, which is the core's"
    for pattern, _ in page.more:
        if not _within(pattern, f"/{prefix}/"):
            return f"address {pattern} is outside /{prefix}/"
        re.compile(pattern)  # `v2.page` matches it on each request; a bad one raises here, at load
    if page.section in core_sections:
        return f"section {page.section} collides with a core page"
    if page.section in taken:  # the rail and SHELL_PAGES go by name: a second one replaced the first's address (sd:15785)
        return f"section {page.section} is another plugin page's"
    for api in page.api:
        where = api.path or api.example
        # `/api/<prefix>` itself is the plugin's too (sd:16113), as its page `/<prefix>` is; never `/api/<prefix>x`.
        if api.path != f"/api/{prefix}" and not where.startswith(f"/api/{prefix}/") or (api.pattern and not (
                _within(api.pattern, f"/api/{prefix}/") and api.matches(api.example))):
            return f"API route {api.path or api.pattern} is outside /api/{prefix}"
        if (api.read and _core_request("GET", api)) or (api.write and _core_request("POST", api)):
            return f"API route {api.path or api.pattern} answers a request that is the core's"
    if page.count and page.count != f"/api/{prefix}" and not page.count.startswith(f"/api/{prefix}/"):
        return f"badge read {page.count} is outside /api/{prefix}"
    for entry in page.raw:
        where, under = entry.path or entry.pattern, f"/{prefix}/"
        if not _within(where, under) or not entry.matches(entry.path or entry.example):
            return f"raw route {where} is outside {under}"
        if entry.read is None or entry.write is not None:
            return f"raw route {where} takes a read and no write"
        # A core detail address too (sd:15785): the server asks a raw route before the page at `/items/<n>`.
        if any(entry.matches(route) for route in (*core_routes, *page.routes)) or any(
                _overlap(entry.pattern or entry.path, pattern) for pattern in core_more):
            return f"raw route {where} answers a page's address"
    for name in _html(page):
        html = (folder / name).resolve()
        if folder not in html.parents or not html.is_file():
            return f"{name} is not a file inside {folder}"
    return ""


def _undeclarable(page, prefix: str, held: set[str], posts: list, configured: set[str], actions: set[str]) -> str:
    """Why the core cannot take the page's commands, uploads, settings (sd:13737) and actions (sd:14967), or "".

    What another owner holds is refused: `held` is the setting keys taken so far, `configured` the keys a manifest's
    `config` declares, `posts` the routes that answer a POST, and `actions` the Run actions' names. The page's own keys,
    uploads and actions join them."""
    from ..command_journal import SETTLE, Command, Settle
    from .pages import Action, Api, Setting, Upload

    under = f"/api/{prefix}/"
    for entry in page.commands:
        if not isinstance(entry, Command):
            return f"a command is a {type(entry).__name__}, not a Command"
        if not _within(entry.pattern, under):
            return f"command {entry.pattern} is outside {under}"
        if not any(api.write and re.fullmatch(entry.pattern, api.path or api.example) for api in page.api):
            return f"command {entry.pattern} matches no POST route of its page"
        if not (callable(entry.what) and callable(entry.runs) and isinstance(entry.label, str)):
            return f"command {entry.pattern} takes a label, and functions for what and runs"
        if entry.run is not None and not isinstance(entry.run, Settle) and entry.run not in SETTLE:
            return f"command {entry.pattern} names the run reader {entry.run!r}, which the core does not have"
    for entry in page.uploads:
        if not isinstance(entry, Upload):
            return f"an upload is a {type(entry).__name__}, not an Upload"
        if not entry.path.startswith(under):
            return f"upload {entry.path} is outside {under}"
        # A bare string would match its suffixes by substring.
        if not isinstance(entry.suffixes, tuple) or not entry.suffixes or not all(
                isinstance(suffix, str) and re.fullmatch(r"\.[a-z0-9]+", suffix) for suffix in entry.suffixes):
            return f"upload {entry.path} takes a tuple of lower-case suffixes, each with its dot"
        if type(entry.limit) is not int or entry.limit <= 0:
            return f"upload {entry.path} takes a limit in bytes"
        if any(api.matches(entry.path) for api in posts):
            return f"upload {entry.path} is another POST's address"
        if _core_request("POST", Api(entry.path)):  # the server asks an upload before every other POST (sd:15862)
            return f"upload {entry.path} answers a request that is the core's"
        posts.append(Api(entry.path))
    for entry in page.settings:
        if not isinstance(entry, Setting):
            return f"a setting is a {type(entry).__name__}, not a Setting"
        if not re.fullmatch(rf"(?:{prefix}|dashboard)\.[a-z][a-z0-9_]{{0,99}}", entry.key):
            return f"setting {entry.key} is not a {prefix}.<name> or dashboard.<name> key"
        if entry.key in held:
            return f"setting {entry.key} is another page's"
        if entry.key in configured:
            return f"setting {entry.key} is a key of the manifest's config: Settings lists it under Plugins"
        if not isinstance(entry.text, str) or type(entry.lines) is not bool or not (
                entry.problems is None or callable(entry.problems)):
            return f"setting {entry.key} takes a text, lines true or false, and a function for problems"
        re.compile(entry.pattern)
        held.add(entry.key)
    for entry in page.actions:
        if not isinstance(entry, Action):
            return f"an action is a {type(entry).__name__}, not an Action"
        if not re.fullmatch(rf"{prefix}\.[a-z][a-z0-9_.-]{{0,99}}", entry.name):
            return f"action {entry.name} is not a {prefix}.<name>"
        if entry.name in actions:
            return f"action {entry.name} is another action's name"
        if not isinstance(entry.label, str) or not callable(entry.check):
            return f"action {entry.name} takes a label and a check"
        actions.add(entry.name)
    return ""


#: A script's literal `window.PAGE_VIEWS = [{...}, ...]`, the list a page's scripts share (`(window.PAGE_VIEWS || []).concat([{...}])`)
#: too, up to the end of its statement; a comment that shows the form is not one.
_VIEWS = re.compile(r"^(?!\s*//)[^\n]*?window\.PAGE_VIEWS\s*=[^{;\n]*\[\s*(\{.*?)\]\)?(?:;|[ \t]*$(?!\s*\}))", re.S | re.M)


def _stamp(path: Path) -> tuple[str, int, int]:
    """A file as `page_views` keeps it: its path, its modification time and its size. `OSError` for one that is not there."""
    found = path.stat()
    return str(path), found.st_mtime_ns, found.st_size


@functools.lru_cache(maxsize=512)
def _document_views(path: str, changed: int, size: int) -> tuple[tuple, tuple, frozenset]:
    """A page document's part of `page_views`, read once per change of the file (`_stamp`): the (id, label) of its
    `data-place-view` blocks, the scripts it loads from /ui/ as (whether it is a plugin's, file name), and the ids of
    its view panels."""
    text = Path(path).read_text(encoding="utf-8")
    return (tuple(re.findall(r'data-place-view="([^"]*)"[^>]*?data-label="([^"]*)"', text)),
            tuple((bool(prefix), name) for prefix, name in re.findall(r'src="/ui/([^"/]+/)?([^"/?]+\.js)', text)),
            frozenset(re.findall(r'\bid="view-([a-z0-9-]+)"', text)))


@functools.lru_cache(maxsize=512)
def _script_views(path: str, changed: int, size: int) -> tuple[tuple[str, str], ...]:
    """A script's part of `page_views`, read once per change of the file: the (id, label) of its literal `window.PAGE_VIEWS`."""
    script = Path(path).read_text(encoding="utf-8")
    fields = [[re.search(rf"""\b{key}:\s*(['"])(.*?)\1""", entry) for key in ("id", "label")]
              for block in _VIEWS.findall(script) for entry in re.findall(r"\{[^{}]*\}", block)]
    return tuple((id_.group(2), label.group(2)) for id_, label in fields if id_ and label)


def page_views(html: str | Path) -> list[dict]:
    """The views a page declares, `{id, label}` as the rail lists them, Overview first (sd:16076), then by name: the `data-place-view` blocks of its document,
    then the `window.PAGE_VIEWS` of the scripts it loads, the core's or its own. A core script serves more than one page, so
    its view counts where the document holds the view's panel. An area page's Briefs and Jobs' Cadence show the Briefs
    plugin's rows, so neither is a view while that is off (sd:16354).
    `/ui/sections.js` asks on every page load, so each file is read once per change (sd:15862): what it declared is kept
    under its modification time and size, in this process, and an edit is seen at the next ask.
    shortcut: reads a literal `window.PAGE_VIEWS = [...]` only, declare views on the Page once a computed list needs an order."""
    from . import SECTIONS

    page = Path(html)
    try:
        #: An area page declares its views as blocks of its document.
        blocks, scripts, panels = _document_views(*_stamp(page))
    except OSError:
        return []
    on = "Briefs" in SECTIONS
    found = [view for view in blocks if on or view[0] != "briefs"]
    for own, name in scripts:
        try:
            declared = _script_views(*_stamp((page.parent if own else Path(__file__).parent) / "static" / name))
        except OSError:
            continue
        found += [view for view in declared if (own or view[0] in panels) and (on or (name, view[0]) != ("cadence.js", "cadence"))]
    return [{"id": id_, "label": label} for id_, label in sorted(found, key=lambda view: (view[1] != "Overview", view[1].casefold()))]


def views(html: str) -> list[str]:
    """The labels of `page_views`, which Settings' Sidebar view lists to order."""
    return [view["label"] for view in page_views(html)]


def _static(prefix: str, folder: Path, types: dict, core: dict) -> tuple[dict[str, Path], str]:
    """The folder's `static/` files by published name, `<prefix>/<name>`, or a problem."""
    found: dict[str, Path] = {}
    root = folder / "static"
    if not root.is_dir():
        return found, ""
    for directory, _, files in os.walk(root):
        for file in files:
            path = Path(directory) / file
            if path.suffix not in types:
                continue
            resolved = path.resolve()
            # Held to the plugin's own folder, not `static/`'s target: a linked `static/` served a shared folder's
            # private files (lane review of sd:12211).
            if folder.resolve() not in resolved.parents:
                return {}, f"static file {path} resolves outside {folder}"
            # A dangling link or an alias to a type it does not serve raised at install (lane review of sd:12211).
            if not resolved.is_file() or resolved.suffix not in types:
                return {}, f"static file {path} is not a file it serves"
            name = f"{prefix}/{path.relative_to(root).as_posix()}"
            if name in core:
                return {}, f"static file {name} collides with a core asset"
            found[name] = path.resolve()
    return found, ""


def load(entries: list[dict], core, types: dict, core_assets: dict):
    """Pages, static files, HTML, loaded rows and skipped rows from `sd plugin list --json`'s entries.

    Static files map a published name to its bytes and type, HTML an absolute path to its text. Nothing global moves.
    """
    from ..run_actions import ACTIONS
    from ..settings_screen import core_keys
    from .pages import Api, Page, collect

    core_routes = {route for page in core for route in page.routes}
    core_sections = {page.section for page in core}
    core_more = [pattern for page in core for pattern, _ in page.more]
    taken: set[str] = set()  # the section names the loaded plugin pages hold
    held = core_keys() | {entry.key for page in core for entry in page.settings}
    # `sd config set` holds these to the manifest's pattern, which a page's own row would pass by.
    configured = {f"{entry.get('prefix')}.{key}" for entry in entries for key in entry.get("config") or ()}
    core_posts = [api for page in core for api in page.api if api.write] + [Api(up.path) for page in core for up in page.uploads]
    pages: list[Page] = []
    assets: dict[str, tuple[bytes, str]] = {}
    html: dict[str, str] = {}
    loaded: list[dict] = []
    skipped: list[dict] = []
    for entry in entries:
        prefix, root = entry.get("prefix") or "", str(entry.get("root") or "")
        prefix = prefix if isinstance(prefix, str) else repr(prefix)
        # The interface first (sd:15848): a newer plugin's new key is a `manifestError` too, and "update the pack" is the answer.
        why = entry.get("why") if not entry.get("readable") else (
            entry.get("interfaceError") or entry.get("manifestError") or entry.get("dashboardError"))
        if why or not re.fullmatch(r"[a-z]{2,8}", prefix):
            skipped.append({"prefix": prefix, "root": root, "head": entry.get("head"),
                            "why": str(why or f"prefix {prefix!r} is not a plugin prefix")})
            continue
        folder = Path(str(entry["pages"])).resolve() if entry.get("pages") else None
        found: tuple[Page, ...] = ()
        files: dict[str, Path] = {}
        problem = ""
        keys, names = set(held), set(taken)
        if folder is not None:
            try:
                # No bytecode in the plugin's checkout: `sd plugin update` refuses untracked files there
                # (lead review of sd:12211).
                writes, sys.dont_write_bytecode = sys.dont_write_bytecode, True
                try:
                    found = collect([str(folder)], _package(prefix, folder))
                finally:
                    sys.dont_write_bytecode = writes
            except Exception as error:  # noqa: BLE001 - any import failure skips this plugin alone, named on Health
                problem = f"a page module did not import: {type(error).__name__}: {error}"
            # Review of sd:12087: a check that raises (a bad API regex, a page field of the wrong type) skips this
            # plugin alone, as an import failure does; it must not stop the dashboard's start.
            try:
                posts = core_posts + [api for page in found for api in page.api if api.write]
                actions = set(ACTIONS)  # another plugin's names start with its own prefix
                for page in found:
                    problem = (problem or _problem(page, prefix, folder, core_routes, core_sections, core_more, names)
                               or _undeclarable(page, prefix, keys, posts, configured, actions))
                    names.add(page.section)
                if not problem:
                    files, problem = _static(prefix, folder, types, core_assets)
            except Exception as error:  # noqa: BLE001 - named on Health with the plugin
                problem = f"a page did not check: {type(error).__name__}: {error}"
        data: dict[str, tuple[bytes, str]] = {}
        texts: dict[str, str] = {}
        if not problem and folder is not None:
            # Lane review of sd:12211: an unreadable file raised out of install, so the dashboard did not start.
            try:
                data = {name: (path.read_bytes(), types[path.suffix]) for name, path in files.items()}
                for page in found:
                    for name in _html(page):
                        path = (folder / name).resolve()
                        texts[str(path)] = path.read_text(encoding="utf-8")
            except Exception as error:  # noqa: BLE001 - named on Health with the plugin
                problem = f"a file did not read: {type(error).__name__}: {error}"
        if problem:
            skipped.append({"prefix": prefix, "root": root, "head": entry.get("head"), "why": problem})
            continue
        if folder is not None:
            # Absolute, so `v2.page` finds each page's HTML, its detail routes' too, in the text read above.
            pages.extend(replace(page, html=page.html and str((folder / page.html).resolve()),
                                 more=tuple((pattern, str((folder / html).resolve())) for pattern, html in page.more))
                         for page in found)
        held, taken = keys, names  # a skipped plugin's keys and section names stay free
        assets.update(data)
        html.update(texts)
        loaded.append({"prefix": prefix, "root": root, "head": entry.get("head"), "name": entry.get("name"),
                       "builtin": bool(entry.get("builtin")),
                       "area_key": "area" in (entry.get("config") or ()),
                       "repos_key": "repos" in (entry.get("config") or ()),
                       "routes": [page.routes[0] for page in found if page.routes]})
    return tuple(pages), assets, html, loaded, skipped


def plugin_kinds(entries: list[dict]) -> dict[str, str]:
    """Each kind a readable plugin declares, to its checkout (its root outside git): `places.placed_repo` reads it
    (sd:13827). A kind two plugins declare is the first's."""
    found: dict[str, str] = {}
    for entry in entries:
        kinds, where = entry.get("kinds"), entry.get("checkout") or entry.get("root")
        if isinstance(kinds, list) and isinstance(where, str) and where:
            for kind in kinds:
                if isinstance(kind, str):
                    found.setdefault(kind, where)
    return found


def install(entries: list[dict] | None = None) -> None:
    """Read the plugins and add their pages to the running registry; a list that was not read is one skipped row."""
    from .. import places, v2

    LOADED.clear()
    SKIPPED.clear()
    places.PLUGIN_KINDS.clear()
    places.KIND_PLUGINS.clear()
    places._AREA_KEYS["at"] = float("-inf")  # which plugins declare the key is read anew
    try:
        entries = listed() if entries is None else entries
    except ValueError as error:
        SKIPPED.append({"prefix": "", "root": "", "why": str(error)})
        v2.extend((), {}, {})
        return
    places.PLUGIN_KINDS.update(plugin_kinds(entries))
    # Which plugin declares each kind (sd:15863): `places.own_area` reads it; the first to declare one keeps it.
    for entry in reversed(entries):
        kinds = entry.get("kinds")
        if isinstance(entry.get("prefix"), str) and isinstance(kinds, list):
            places.KIND_PLUGINS.update({kind: entry["prefix"] for kind in kinds if isinstance(kind, str)})
    # Core alone: a second install must not find the plugins the first one added.
    core_assets = {name: kind for name, kind in v2.ASSETS.items() if name not in v2.PLUGIN_ASSETS}
    pages, assets, html, loaded, skipped = load(entries, v2.CORE, v2.TYPES, core_assets)
    v2.extend(pages, assets, html)
    LOADED.extend(loaded)
    SKIPPED.extend(skipped)


def read(connection, target: str, *, now: str) -> tuple[int, object]:
    """A loaded plugin page's GET at `target`, a path with any query, as `(status, document)`; `install` runs first.

    `ValueError` for a path no plugin page reads (a core page's included: its reads want the server's backends), a
    query the route does not take, or an answer that is a picture, not JSON.
    """
    from .. import v2

    split = urlsplit(target)
    if not split.path.startswith("/api/") or split.fragment or split.scheme or split.netloc:
        raise ValueError(f"{target!r} is not an /api/ path")
    found = v2.api(split.path)
    if found is None or found[0] in v2.CORE:
        prefix = split.path.split("/")[2]
        why = [entry["why"] for entry in SKIPPED if entry["prefix"] in ("", prefix)]
        raise ValueError(f"no plugin page reads {split.path}" + (f": {why[0]}" if why else ""))
    page, route = found
    if split.query and not route.query:
        raise ValueError(f"{page.section} does not accept query parameters")
    answer = route.read(v2.registry.Read(connection=connection, now=now, path=split.path,
                                         parameters=parse_qs(split.query, keep_blank_values=True)))
    if isinstance(answer, tuple) and len(answer) == 3:
        raise ValueError(f"{split.path} answers a picture ({answer[2]}), not JSON")
    return answer if isinstance(answer, tuple) else (200, answer)
