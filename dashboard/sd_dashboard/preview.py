"""A preview server (sd:15925): this checkout's dashboard, started with `SD_PREVIEW` naming the items whose unfinished
pages it shows (`Page.preview`).

It serves a copy of the database, or the live one, and tells which from its own `--database`. On the live data it refuses
every POST. On a copy it answers only the POSTs in `ROWS`, whose handlers write rows of the database they are handed and
nothing else: any other may start a process, call out, write a file or open the live database by its default path. So a
new route is refused until someone has read its handler and listed it; `test_preview_mode` enumerates them all.

`panel` is what a preview item's own page says of it, on any server (sd:16350): its switch, its addresses, its slices,
its size and its four controls (sd:16352), which `request` answers. The size (sd:16351) recommends and never blocks;
`size_rows` is Today's row for each item whose size is not fine.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sd_db import activity_reads, pr_attention, reads, repos, teammate
from sd_db import paths as keys
from sd_db.brief import checked_out_branch
from sd_db.database import transaction
from sd_db.errors import SdDbError
from sd_db.protection import github_slug
from sd_db.writes import SettingStale

from . import pack_module, runtime
from .lane_runs import _instant, _span
from .places import PULL

__all__ = ["ROWS", "live", "mode", "panel", "refusal", "request", "size_rows"]

#: The item whose switch shows preview mode's own unfinished parts, the panel first; its last slice removes this.
TRAIN = 15925
#: What an item turns on that is no page of its own (`Page.preview`): each `preview_on` that guards a part of a page.
PARTS = {TRAIN: ("the Preview panel on an item's page", "the route /api/tasks/preview", "Today's row for a preview item that is too big")}
#: The panel's controls: Start preview, Stop preview, Turn on for everyone and Turn off.
ACTIONS = ("start", "stop", "on", "off")
#: A slice's states, in the panel's order.
STATES = ("building", "lane", "waiting", "landed")
#: Why a slice waits when its run ended and the lane has no entry for it: the ones the size check counts.
UNQUEUED = "built, not in the lane"
#: The steps before the lane that a build enters only with a commit on its branch.
COMMITTED = ("reviewing", "fixing", "enqueuing")

#: Each figure's two seeds, where a preview item gets big and where it is too big: lines not on main, days of open work
#: with no landing, slices that wait for review, and pull requests that wait for a person in a team's repository.
LINES, DAYS, WAITING, PULLS = (2000, 8000), (1, 3), (3, 6), (2, 4)
ADVICE = {"big": "Land what is reviewed now. Split what is left by area into slices that land in order.",
          "too_big": "Pause new work on this item until no slice waits for review."}
#: How much of an ended run's added and removed lines main holds once it landed by hand. The first one had 428 of its 432 lines there.
CARRIED = 0.9
#: The policy modes of a repository whose main reaches others: a person reviews its pull requests.
TEAM = ("org", "external")

#: Left out on purpose: `/stage`, `/park` and `/revive` queue Drive copies, the Publishing and
#: Experiments parts' own go to Drive and Notion, Settings and the repository settings write
#: through `sd`'s own connection, Notes writes the vault, and the panel's controls (`request`)
#: write the live `sd.preview` row.
ROWS = (
    r"/api/items(/[1-9][0-9]*(/status|/notes|/cancel|/cancel-task)?)?",
    r"/api/notes/[1-9][0-9]*/(resolve|answer)",
    r"/api/reports/[1-9][0-9]*/(acknowledge|reopen)",
    r"/api/decisions/answer",
    r"/api/decide/(decisions/reverse|review/(rule|withdraw))",
    r"/api/contributions/(acknowledge|dismiss|task|view)",
    r"/api/issues/(categories|view)",
    r"/api/(designs|documents)/view",
    r"/api/((briefs|slack)/read|briefs/rule)",
    r"/api/(snooze|triage/decline)",
)


def live(database) -> bool:
    """Whether `database` is the live one: none named, or any path or link to the file `sd` opens by default."""
    from sd_db import database as store

    return database is None or store.is_live(database)


def mode(database, environ=None) -> dict | None:
    """`{items, data}` for a server `SD_PREVIEW` makes a preview, `data` `copy` or `live`; None for any other. A variable
    that is no id list raises `ValueError`, so the server does not start as something it cannot name."""
    lib = pack_module("sd_lib")
    try:
        items = lib.preview_items(environ)
    except lib.ConfigError as problem:
        raise ValueError(str(problem)) from None
    return {"items": [int(item) for item in items], "data": "live" if live(database) else "copy"} if items else None


def refusal(shown: dict | None, path: str, payload: dict | None = None) -> str:
    """Why a server in the mode `shown` refuses a POST at `path`, or "". A capture that carries `fix` or `build` wakes the
    live build dispatcher, so it is refused once its payload is read."""
    if shown is None:
        return ""
    if shown["data"] == "live":
        return "This preview shows the live data and saves nothing."
    if any(re.fullmatch(pattern, path) for pattern in ROWS) and not (
            path == "/api/items" and payload and {"fix", "build"} & set(payload)):
        return ""
    return "This preview runs nothing outside its copy of the data. Press it on the live dashboard."


def _places(connection, lib) -> dict[str, list[tuple]]:
    """By preview item id, each repository whose `preview` declaration names it: `(path, its item there or None, place)`."""
    found: dict[str, list[tuple]] = {}
    for row in repos.registered(connection):
        if '"preview"' not in (row["declarations"] or ""):
            continue
        value = (repos.declarations(connection, row["path"]) or {}).get("preview") or {}
        trains = value.get("trains") if isinstance(value, dict) else None
        if not isinstance(trains, dict):
            continue
        problems = lib.declaration_problems("preview", value)
        place = {"repo": repos.short(row["path"]), "address": None if problems else value.get("address"), "error": "; ".join(problems)}
        for item, member in trains.items():
            found.setdefault(item, []).append((row["path"], None if problems else member, place))
    return found


def panel(connection, item: int, now: str) -> dict | None:
    """The Preview panel of `item`'s page (sd:16350); None for an item no switch and no `preview` declaration names that
    Start preview cannot name either once no restart is pending, and for every item while `TRAIN` is off. A switch that does not read is `error`: unknown, never off.

    `state` is `item`'s own switch: `everyone` (the `sd.preview` row), `here` (this server's `SD_PREVIEW`), `off`,
    or `none` for an item that is no preview item yet, which has no places, slices or size.
    The row is the live store's, as the pages registry reads it, never `connection`'s: a copy's is up to a day old.
    `places` is each repository whose declaration names `item`, with its address, None where it runs no preview.
    `size` is `_size`'s. `controls` is each of `ACTIONS` with `why` it is off, "" when it is offered.
    `turns` names what the item turns on, and `restart` is the line that makes a changed row take effect, or "".
    """
    lib = pack_module("sd_lib")
    places = _places(connection, lib).get(str(item), [])
    try:
        held = lib.core_setting("preview")
        shown = lib.preview_items()
        if not lib.preview_on(TRAIN):
            return None
    except (lib.ConfigError, SdDbError) as problem:
        return {"error": str(problem)}
    everyone, here = str(item) in (held or "").split(","), str(item) in shown
    controls = {action: {"why": why} for action, (why, _) in _controls(connection, lib, item, places, held).items()}
    said, served, hidden = _turns(item)
    # A page registers when the server starts, so a row that moved since then is pending. A preview server follows its variable.
    pending = not shown and (hidden if everyone else served)
    document = {"error": "", "turns": said, "restart": f"launchctl kickstart -k gui/{os.getuid()}/{runtime.LABEL}" if pending else ""}
    if not (everyone or here or places):
        return None if controls["start"]["why"] and not pending else {**document, "state": "none", "controls": controls}
    slices, size = _measured(connection, lib, item, places, now)
    return {**document, "state": "everyone" if everyone else "here" if here else "off", "controls": controls,
            "places": [place for _, _, place in places], "slices": slices, "size": size}


def _turns(item: int) -> tuple[list[str], bool, bool]:
    """What `item` turns on for everyone, each part named, and whether this server serves some page of it and hides some."""
    from .v2 import pages

    served = [page for page in (*pages.PAGES, *pages.PARTS) if page.preview == item]
    hidden = [page for page in pages.OFF.values() if page.preview == item]
    said = list(PARTS.get(item, ()))
    for page in (*served, *hidden):
        if page.routes:  # a plugin's part (sd:16358) has none
            said.append(f"the page {page.section} at {', '.join([*page.routes, *(pattern for pattern, _ in page.more)])}")
        said += [f"the route {route.path or route.pattern}" for route in (*page.api, *page.raw)]
        said += [f"the route {upload.path}" for upload in page.uploads]
        said += [f"the job {action.label}" for action in page.actions]
    return said, bool(served), bool(hidden)


def _controls(connection, lib, item: int, places: list[tuple], held: str | None) -> dict[str, tuple[str, Any]]:
    """By action, `(why it is off or "", the value it writes)`; an action that is off has no value. None gives an `sd` line:
    `sd db repo declare` and `sd config set` replace the whole row, so a copied one would undo a change made since.

    Start preview and Stop preview write the `preview` declaration of `item`'s repository, whose service
    Health's Services starts and stops. The other two write the `sd.preview` row, `held` being what it holds.
    """
    row, name = reads.item_by_id(connection, item), str(item)
    own = repos.row_for(connection, row["repo"]) if row and row["repo"] else None
    off: dict[str, str] = {}
    value: Any = {}
    if own is None:
        off["start"] = off["stop"] = "the item has no registered repository"
    else:
        try:
            value = (repos.declarations(connection, own["path"]) or {}).get("preview")
            problems = "; ".join(lib.declaration_problems("preview", value)) if value is not None else (
                f"{repos.short(own['path'])} declares no preview: sd db repo declare sets one")
        except SdDbError as problem:
            problems = str(problem)
        if problems:
            off["start"] = off["stop"] = problems
            value = {}
    trains = value.get("trains") or {}
    if row and value:
        if name in trains:
            off["start"] = "its repository's preview names this item already"
        elif row["kind"] != "task" or row["status"] == "done":
            off["start"] = "only a task that is not closed starts a preview"
        if name not in trains:
            off["stop"] = "its repository's preview does not name this item"
    ids = held.split(",") if held else []
    if name in ids:
        off["on"] = "it is on for everyone already"
    else:
        off["off"] = "it is not on for everyone"
        off["on"] = "start its preview first" if not places else (
            next((place["error"] for _, _, place in places if place["error"]), "")
            or _unmanaged(connection, {path for path, _, _ in places} | ({own["path"]} if own else set())))
    values: dict[str, Any] = {
        "start": {**value, "trains": {**trains, name: item}},
        "stop": {**value, "trains": {key: member for key, member in trains.items() if key != name}},
        "on": ",".join([*ids, name]), "off": ",".join(one for one in ids if one != name) or None}
    found = {}
    for action in ACTIONS:
        why = off.get(action, "") or ("this server is a preview; press it on the live dashboard" if lib.preview_items() else "")
        found[action] = (why, None if why else values[action])
    return found


def _unmanaged(connection, paths: set[str]) -> str:
    """Why an item of the repositories `paths` cannot be on for everyone, or "": others use what a repository that is
    not managed serves, and its owners decide."""
    for path in sorted(paths):
        try:
            managed = repos.policy(connection, path).get("mode") == "managed"
        except SdDbError as problem:
            return str(problem)
        if not managed:
            return f"{repos.short(path)} is not managed"
    return ""


def request(payload):
    """One press of a control: `{"item": id, "action": one of ACTIONS}`. What it writes is worked out again from the
    rows as they are at the press: one that no longer applies writes nothing and answers 409 with the reason."""
    if not isinstance(payload, dict) or set(payload) != {"item", "action"}:
        raise ValueError("A preview control takes item and action.")
    item, action = payload["item"], payload["action"]
    if type(item) is not int or not 0 < item < 10**18:
        raise ValueError("item is an item id.")
    if action not in ACTIONS:
        raise ValueError(f"action is one of {', '.join(ACTIONS)}.")
    return lambda connection: _press(connection, item, action)


def _press(connection, item: int, action: str):
    lib = pack_module("sd_lib")
    try:
        if not lib.preview_on(TRAIN):
            return 404, {"error": "No such action."}
        row, held = reads.item_by_id(connection, item), lib.core_setting("preview")
        if row is None:
            return 404, {"error": "No such item."}

        def control():
            return _controls(connection, lib, item, _places(connection, lib).get(str(item), []), held)[action]

        if action in ("on", "off"):
            # The row is the live store's, written through `sd`'s own connection: no transaction is open on this one.
            why, value = control()
            if not why and not lib.set_fleet_setting("preview", value, before=held)[0]:
                raise ValueError("This machine has no workflow database, so nothing was written.")
        else:
            with transaction(connection):
                row = reads.item_by_id(connection, item)  # again: the item may have moved to another repository since
                why, value = control()
                if not why:
                    repos.set_declaration(connection, keys.expand(row["repo"]), "preview", value)
    except SettingStale:
        return 409, {"error": "sd.preview changed since it was read; nothing was written. Read it again.", "reload": True}
    except lib.ConfigError as problem:
        raise ValueError(str(problem)) from None
    return (409, {"error": f"Nothing written: {why}.", "reload": True}) if why else {"item": item, "action": action}


def size_rows(connection, now: str) -> list[dict]:
    """Today's row for each open preview item whose size is not fine (sd:16351); none while `TRAIN` is off, and then nothing
    is measured. A switch or a declaration that does not read raises. `problem` is the state, so a snooze ends when it changes."""
    lib = pack_module("sd_lib")
    if not lib.preview_on(TRAIN):
        return []
    places = _places(connection, lib)
    named = {*places, *lib.preview_items(), *(lib.core_setting("preview") or "").split(",")}
    out = []
    for item in sorted(int(name) for name in named if re.fullmatch(r"[1-9][0-9]{0,17}", name)):
        row = reads.item_by_id(connection, item)
        if row is None or row["status"] in ("done", "cancelled"):
            continue
        size = _measured(connection, lib, item, places.get(str(item), []), now)[1]
        if size["state"] == "fine":
            continue
        unknown = size["state"] == "unknown"
        said = {"big": "is getting big", "too_big": "is too big", "unknown": "size not read"}[size["state"]]
        out.append({"id": f"preview:{item}", "kind": "item", "item": item, "repo": repos.short(row["repo"]),
                    "state": said.removeprefix("is "), "what": f"Preview #{item} {said}: {row['title']}",
                    "detail": "; ".join(size["unread"] if unknown else size["why"]) + (f". {size['advice']}" if size["advice"] else ""),
                    "source": "tasks", "problem": [item, size["state"]]})
    return out


def _measured(connection, lib, item: int, places: list[tuple], now: str) -> tuple[list[dict], dict]:
    """The slices and the size of the preview item `item`, `places` being its own of `_places`."""
    items = {item, *(member for _, member, _ in places if member)}
    runs = activity_reads.item_runs(connection, items)
    slices, lanes = _slices(connection, items, runs)
    row = reads.item_by_id(connection, item)
    paths = {path for path, _, _ in places} | ({row["repo"]} if row and row["repo"] else set())
    return slices, _size(connection, lib, runs, lanes, slices, paths, now)


def _tree(connection, lib, run, bundles: set[tuple]) -> tuple[int, set[str], int]:
    """The lines, the paths and the commits a run's worktree has over its base, files git does not track yet included, as
    review counts them. A side branch's base is its bundle's branch while that counts too, so no line counts twice.
    An ended run's worktree, or a lane entry's, may be gone or hold another branch: its own branch is then read in its repository."""
    material, root, branch = pack_module("sd_review_material"), Path(run["work_path"]), ""
    if run["released_at"] is not None and not (run["work_path"] and checked_out_branch(root) == run["branch"]):
        if not run["repo"]:
            raise ValueError("its repository is not registered")
        root, branch = keys.expand(run["repo"]), f"refs/heads/{run['branch']}"
    if not root.is_dir():
        raise ValueError(f"its {'repository' if branch else 'worktree'} is not on this machine")
    into = teammate._into(connection, dict(run))
    base = f"refs/heads/{into}" if (run["repo"], into) in bundles else lib.branch_base(root)
    paths, lines = material.changed(root, ["--merge-base", base, *([branch] if branch else [])])
    new = [] if branch else material.untracked(root)
    commits = int(material.read_git_material(root, ["rev-list", "--count", f"{base}..{branch or 'HEAD'}"]))
    return lines + sum(material.count_lines(root / name) for name in new if not (root / name).is_symlink()), {*paths, *new}, commits


def _pulls(connection, paths: set[str]) -> list[str]:
    """The operator's pull requests that wait for a reviewer in each of `paths` that is a team's repository, as
    `owner/name#7`. A cut sync raises: it keeps the ones an earlier sync saw, reviewed since or not (sd:16439).

    From the states the last shadow sync read, which stay there when the operator acknowledges an alert. They name the
    repository and not the item, and a pull request waits only 24 hours after it opened (`pr_attention.REVIEW_WAIT`)."""
    team = set()
    for path in paths:
        if repos.policy(connection, path).get("mode") in TEAM and (row := repos.row_for(connection, path)):
            team.add("/".join(github_slug(row["remote"]) or ()).lower())
    if not team:
        return []
    read = pr_attention.last_read(connection)
    if read.get("complete") is not True or "waiting_on_reviewers" in read["unread"]:
        raise ValueError("the last GitHub sync did not read them all")
    found = set()
    for basis in read.get("seen") or ():
        state, _, url = str(basis).partition(" ")
        pull = PULL.fullmatch(url.lower())
        if state == "waiting_on_reviewers" and pull and f"{pull[1]}/{pull[2]}" in team:
            found.add((f"{pull[1]}/{pull[2]}", int(url.rpartition("/")[2])))
    return [f"{slug}#{number}" for slug, number in sorted(found)]


def _size(connection, lib, runs, lanes: list[dict], slices: list[dict], repositories: set[str], now: str) -> dict:
    """How much of a preview item is not on main (sd:16351): its figures, `state` (`fine`, `big`, `too_big` or `unknown`),
    `why`, one text per figure past a seed, and `advice`. It recommends and blocks nothing. `lanes` is `_slices`'s.

    `unread` names each figure that did not read: the rest can still say big, and never fine. The days count from the
    last landing, or from the start of the oldest open slice when that is later, so a quiet month is not a late landing.
    """
    unread: list[str] = []
    lines, commits, paths = 0, 0, set()
    # Ending a run lands nothing: its branch counts until its slice does.
    unlanded = {one["run"] for one in slices if one["state"] != "landed"}
    trees = {(run["repo"], run["branch"]): run for run in runs if run["released_at"] is None or run["id"] in unlanded}
    bundles = {*trees, *((lane["repo"], lane["branch"]) for lane in lanes)}
    for run in (*trees.values(), *lanes):
        try:
            more, names, ahead = _tree(connection, lib, run, bundles)
        except (OSError, ValueError, subprocess.SubprocessError, SdDbError, lib.ConfigError) as problem:
            unread.append(f"{run['branch']}: {problem}")
            continue
        lines, commits = lines + more, commits + ahead
        paths |= {(run["repo"], name) for name in names}
    try:
        pulls = _pulls(connection, repositories)
    except (SdDbError, ValueError, TypeError, AttributeError, KeyError) as problem:
        pulls = []
        unread.append(f"pull requests: {problem}")
    last = next((one for one in slices if one["state"] == "landed" and one["at"]), None)
    opened = [_instant(one["since"]) for one in slices if one["state"] != "landed"]
    starts = [at for at in opened if at]
    days = 0
    if len(starts) < len(opened):
        unread.append("an open slice does not say when it started")
    elif starts:
        ended = _instant(last["at"]) if last else None
        days = (datetime.fromisoformat(now) - max(min(starts), ended or min(starts))).days
    waiting = sum(one["why"] == UNQUEUED for one in slices)
    figures = ((lines, LINES, f"{lines:,} lines not on main"),
               (days, DAYS, f"no landing in {days} {'day' if days == 1 else 'days'} of open work"),
               (waiting, WAITING, f"{waiting} slices wait for review"),
               (len(pulls), PULLS, f"{len(pulls)} pull requests wait for a reviewer"))
    state = ("fine", "big", "too_big")[max(sum(figure >= seed for seed in seeds) for figure, seeds, _ in figures)]
    if state == "fine" and unread:
        state = "unknown"
    return {"state": state, "why": [text for figure, seeds, text in figures if figure >= seeds[0]], "advice": ADVICE.get(state, ""),
            "lines": lines, "paths": len(paths), "commits": commits, "landed_at": last and last["at"], "waiting": waiting,
            "gate_seconds": last and last["seconds"], "pulls": pulls, "unread": unread}


def _patch(root: Path, *args: str) -> tuple[Counter[tuple[str, str]], Counter[tuple[str, str]]]:
    """The patch `git *args` gives, each line with its file's header: the headers, modes and binary content, then the
    text lines it adds and removes. The lines that say where a hunk sits are in neither."""
    fixed: Counter[tuple[str, str]] = Counter()
    text: Counter[tuple[str, str]] = Counter()
    name, into = "", fixed
    for line in pack_module("sd_review_material").read_git_material(root, [
            *args, "--binary", "--full-index", "-U0", "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv", "--"]).split("\n"):
        if line.startswith("diff --git "):
            name, into = line, fixed
        elif line.startswith("@@ "):
            into = text
            continue
        if line and not line.startswith("index "):
            into[name, line] += 1
    return fixed, text


def _landed_by_hand(run, items: set[int]) -> bool:
    """Whether a run's branch with no lane entry is on main all the same (sd:16574): the branch, here and as last fetched,
    and the worktree are gone, and main holds the tip the run ended at, or its work: the commits since then that name one
    of `items` change every file the run changed, hold its modes and binary content, and hold `CARRIED` of the lines it
    added and removed (sd:16624), as a review may still edit some. With no tip on the run's row, or a repository that does not read, nothing proves it.
    shortcut: git may prune a squashed branch's tip weeks later, and the slice waits again; keep a ref if that happens.
    """
    lib, git = pack_module("sd_lib"), pack_module("sd_review_material").read_git_material
    ended, tip = _instant(run["released_at"]), run["authored_head"]
    if ended is None or not re.fullmatch(r"[0-9a-f]{40,64}", tip or "") or not run["repo"] or keys.disk(run["work_path"]).exists():
        return False
    try:
        root = keys.expand(run["repo"])
        if git(root, ["for-each-ref", *(f"{place}/{run['branch']}" for place in ("refs/heads", "refs/remotes/origin"))]):
            return False
        base = lib.branch_base(root)
        if not git(root, ["rev-list", "--max-count=1", tip, f"^{base}", "--"]):
            return True
        fixed, text = _patch(root, "diff", f"{base}...{tip}")
        named = f"(^|[^[:alnum:]_])sd:({'|'.join(map(str, sorted(items)))})([^0-9]|$)"
        on_main, lines = _patch(root, "log", "--first-parent", "--diff-merges=first-parent", "--format=",
                                f"--since={ended.isoformat()}", "-E", f"--grep={named}", base)
    except (OSError, ValueError, subprocess.SubprocessError, SdDbError, lib.ConfigError):
        return False
    return bool(fixed) and fixed <= on_main and (text & lines).total() >= CARRIED * text.total()


def _slices(connection, items: set[int], runs) -> tuple[list[dict], list[dict]]:
    """The slices of a preview item, `items` being it and its item in each further repository: `{state, title, why, repo, at}`.
    A landed one also has its lane run's `seconds`, and any other `since`, when its work started, and
    `run`, the id of its branch's newest run; each None when not read.

    A merged lane entry is one that landed. Any other slice is a branch, at its newest step: its lane entry, or a run
    that started after that entry. A run that ended with nothing to land is none, one that ended before its review
    included: the record does not say whether it left a commit. So is a cancelled entry.
    A side branch (`teammate.start`'s `into`) is part of the branch it merges into once an entry of the item has that
    one, queued or landed since the run ended (`teammate.unlanded`'s rule). A branch that landed by hand is none.

    With them, the lane entry of each open slice no run of the item built (sd:16438), in the shape `_tree` reads: an ended run's.
    """
    held = reads.lane_entries_by_item(connection)
    mine = {key for item in items for key, _, _ in held.get(item, ())}
    landed: list[dict] = []
    merged: dict[tuple[str, str], dict] = {}
    ahead: dict[tuple[str, str], dict] = {}
    queued: dict[tuple[str, str], datetime] = {}
    first: dict[tuple[str, str], datetime] = {}
    closed: dict[tuple[str, str], datetime] = {}
    newest: dict[tuple[str, str], str] = {}
    worktrees: dict[tuple[str, str], Any] = {}

    def slice_(state: str, title: str, repo: str | None, at, why: str = "") -> dict:
        return {"state": state, "title": title, "why": why, "repo": repo, "at": at if _instant(at) else None}

    # Every item's entries: a slice may land on a branch whose entry names another item.
    for key, _, entry in sorted({row[0]: row for rows in held.values() for row in rows}.values(), key=lambda row: row[1]):
        repository, branch, status = key.split(":")[2], entry.get("branch"), str(entry.get("status"))
        slot = (repository, str(branch or key))
        if status != "cancelled":  # a cancelled retry leaves the failure it was to replace, as `reads.stale_lane_ended` does
            ahead.pop(slot, None)
        if at := _instant(entry.get("enqueued_at")):
            queued[slot] = at
        if status == "merged":
            first.pop(slot, None)
            if ended := _instant(entry.get("finished_at")):
                closed[slot] = ended
        elif at:
            first.setdefault(slot, at)
        if key not in mine or status == "cancelled":
            continue
        worktrees[slot] = entry.get("worktree")
        named = str(entry.get("title") or branch or f"sd:{entry.get('item')}"), repository.partition("/")[2]
        if status == "merged":
            landed.append({**slice_("landed", *named, entry.get("finished_at")),
                           "seconds": _span(_instant(entry.get("started_at")), _instant(entry.get("finished_at")))})
            merged[slot] = landed[-1]
        elif status in reads.LANE_RESERVED:
            ahead[slot] = slice_("lane", *named, entry.get("enqueued_at"), status)
        else:
            ahead[slot] = slice_("waiting", *named, entry.get("finished_at"), f"{status.replace('_', ' ')} in the lane")
    carried = {**merged, **ahead}
    for run in runs:
        registered = repos.row_for(connection, run["repo"]) if run["repo"] else None
        slug = github_slug(registered["remote"]) if registered else None
        slot, started = ("/".join(slug or ()).lower(), run["branch"]), _instant(run["created_at"])
        newest[slot] = run["id"]
        if started and not (slot in closed and closed[slot] >= started):
            first[slot] = min(first.get(slot, started), started)
        if started and slot in queued and queued[slot] >= started:
            continue
        if run["released_at"] is None:
            ahead[slot] = slice_("building", run["branch"], repos.short(run["repo"]), run["created_at"])
        elif activity_reads.NO_DIFF in (run["detail"] or ""):
            ahead.pop(slot, None)  # nothing to land, whatever an earlier run of the branch left
            first.pop(slot, None)
        elif run["outcome"] == "done" or run["step"] in COMMITTED:
            bundle = carried.get((slot[0], teammate._into(connection, dict(run)) or ""))
            since, ended = _instant(bundle["at"]) if bundle else None, _instant(run["released_at"])
            if since and ended and since >= ended:
                continue
            if _landed_by_hand(run, items):
                ahead.pop(slot, None)
                first.pop(slot, None)
                continue
            ahead[slot] = slice_("waiting", run["branch"], repos.short(run["repo"]), run["released_at"], UNQUEUED)
    for slot, one in ahead.items():
        one["since"] = first[slot].isoformat() if slot in first else one["at"]
        one["run"] = newest.get(slot)
    paths = {"/".join(github_slug(row["remote"]) or ()).lower(): row["path"] for row in repos.registered(connection)}
    lanes = [{"id": "", "build": None, "repo": paths.get(slot[0]), "branch": slot[1], "released_at": "",
              "work_path": tree if isinstance(tree := worktrees[slot], str) else ""} for slot in ahead if slot not in newest]
    landed.sort(key=lambda one: _instant(one["at"]) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return sorted([*ahead.values(), *landed], key=lambda one: STATES.index(one["state"])), lanes
