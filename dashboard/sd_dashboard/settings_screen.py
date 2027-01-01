"""Settings' Fleet section (sd:3989): the `sd.*` keys whose one value serves every machine.

The pack keeps them as setting rows in the workflow database (`sd_lib.FLEET_KEYS`). This page reads them with
`sd config list` and writes one with `sd config set`, each the pack's own function in this process (`pack_call`,
sd:15112): the pack holds each key's pattern, description and the row-wins rule, so none is copied here. Each row shows its value, its source (`database`, `file`
or `default`) and its description; a key whose pattern is a list of words gets a select.

A failed list is named and lists nothing. A refused set answers the pack's reason (400). A set names the value shown
(`before`), and a row that changed since refuses with 409, as the rows below do (sd:15942): a companions tick sends the
whole value, so one built on an older read replaced a change made since.

This machine (sd:16666) is the same path for the keys in `MACHINE`, which the pack keeps in this machine's `config.json`.

The Plugins section (sd:12087) is the same path, with no `before`, for each registered plugin's declared keys: the plugin list
names the prefixes that declare `config`, `sd config list <prefix>` reads each, and a set is
`sd config set <prefix>.<key> <value>`, whose refusal (the manifest's `pattern`) answers 400 with sd's reason.

A built-in plugin (sd:16113), one that ships in the pack's `plugins/`, is in the Built in group, on or off: `add` turns it on and
`remove` off, with no preview, as its code is the pack's.

Above the keys (sd:15418), each registered plugin is a row with its manifest's `description` and the commit the
dashboard loaded it at (`v2.plugins.LOADED`); Install lists each `sd-plugin.json` in a repository row's checkout or one
folder below it that no registration names, a prefix another plugin holds marked not installable. `POST
/api/settings/plugins {verb, name}` runs `sd plugin add|update|remove`. The dashboard reads plugins at its start, so
what is registered now and what was loaded differ until a restart (`pending`, read again each time, so a verb run in a
terminal counts and a cut-off one shows what it left). `POST /api/settings/restart` answers 409 while nothing differs
or when launchd would not start the server again, else sets the deadline the server's tick exits at (`server.py`).

The Dashboard section (sd:5109) holds the adversarial review's model and effort (`adversarial.SETTINGS`), the rows each page declares (`Page.settings`, sd:13737), the contribution automation logins
(`contribution_github.AUTOMATION_SETTINGS`), the Deep review's model, effort, bound and
sub-agent cap (`adversarial.DEEP`, sd:5784), the display zone (sd:11406), the dashboard lists (`setting_rows.LISTS`, then the pages' own) and Issues' categories (sd:11204,
`issues.settings_row`, kept in the view store Issues reads):
setting rows read and written on the page's own connection (`sd_db.writes`), as no `sd config` prefix declares them.

- A single value posts `/api/settings/row {key, value, before}`: `before` is the row value the page showed, a row that
  changed since refuses with 409, and an empty value unsets.
- A list posts `/api/settings/list {key, text, before}`, as Home's tiles do (sd:3987): `before` is the digest of the
  source and text the page showed (`setting_rows.digest`). The text must parse with the list's own grammar (400, each
  problem named). The write reads the row again and refuses a digest that differs (409). `set_setting` then checks the
  row in its own transaction. An empty text writes a cleared row.
"""

from __future__ import annotations

import contextlib
import importlib.machinery
import json
import re
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path, PurePosixPath

from sd_db.ship import this_host

from . import pack_call, pack_library

__all__ = ["FLEET", "available", "document", "pending", "request", "request_list", "request_plugin", "request_plugins",
           "request_restart", "request_row", "rows"]

#: `sd plugin add|update|remove`'s ceiling: an update's git steps take up to 120 s each (`sd_main_plugin.GIT_SECONDS`).
#: Past it sd is stopped; a cut-off update leaves its journal, which the next `sd plugin update` reads.
VERB_SECONDS = 300.0

#: The plugin verbs Settings runs (sd:15418).
VERBS = ("add", "update", "remove")

#: A plugin repository's address (sd:15772): https with no login in it, or ssh. No other git transport: `ext::` runs a command.
REPO_URL = re.compile(r"(?:https://[A-Za-z0-9.-]+(?::[0-9]+)?/|ssh://git@[A-Za-z0-9.-]+(?::[0-9]+)?/|git@[A-Za-z0-9.-]+:)"
                      r"((?:[A-Za-z0-9_][A-Za-z0-9_.-]*/)*[A-Za-z0-9_][A-Za-z0-9_.-]*?)(?:\.git)?/?")
CLONE_SECONDS = 120.0

#: One verb at a time: two updates of one checkout would each move it and put it back under the other.
VERB_LOCK = threading.Lock()

#: How long the Install list waits on one checkout (`available`): its files on a stalled volume are one row, not a
#: stalled page (lead review of build/sd-4697).
CHECKOUT_SECONDS = 5.0

#: Each checkout read still running, by checkout, with its answer box (`_bounded`).
_READING: dict[str, tuple] = {}
_READING_LOCK = threading.Lock()

#: The manifest's name, as `sd_main_base.MANIFEST_NAME` has it.
MANIFEST = "sd-plugin.json"

#: The most of one manifest the Install list reads; a manifest is a few KiB.
MANIFEST_BYTES = 1 << 20

#: A plugin prefix (`sd_main_base.PREFIX_PATTERN`).
PREFIX = re.compile(r"[a-z]{2,8}")

#: The pack's `sd_lib.FLEET_KEYS`, in the order the page lists them; `test_v2_settings` pins the two equal.
FLEET = ("fleet_owners", "copilot_review", "review_tool_changes", "hub_name", "status_companions",
         "notion_private_folder", "notion_team_folder", "notion_experiments", "notion_experiment_tasks", "ticket_guard",
         "run_limit", "preview")

#: The `sd.*` keys of this machine alone that the page sets, each with what unset reads as (sd:16666): the sandbox of
#: the builders it starts, and the repositories exempt from it (sd:16741).
MACHINE = {"builder_sandbox": "off", "builder_sandbox_exempt": None}

#: Plain names for the deep review's settings, where the key's last word is not one.
DEEP_NAMES = {"bound_minutes": "time limit", "agents": "most helper agents at once"}

#: A pattern that is a list of words, which the page offers as a select.
CHOICES = re.compile(r"[a-z]+(\|[a-z]+)+")

#: A plugin setting's name: a registered prefix, then a key the manifest declares (`sd_main_base` FIELD_PATTERN).
PLUGIN_KEY = re.compile(r"(?!sd\.)([a-z]{2,8})\.([A-Za-z0-9_-]+)")


def _row(key: str, spec: dict) -> dict:
    pattern = spec["pattern"] if isinstance(spec.get("pattern"), str) else ""
    return {"key": key, "value": spec.get("value") if isinstance(spec.get("value"), str) else None,
            "source": spec["source"], "description": str(spec.get("description") or ""),
            "choices": pattern.split("|") if CHOICES.fullmatch(pattern) else None}


def _entries() -> list[dict]:
    """The registered plugins as `sd plugin list --json` prints them, in this process (sd:15112). The pack reads each
    folder on its own bound and lists one still silent as unreadable, so a stalled volume is one row and Restart
    still answers (lead review of build/sd-4697)."""
    return pack_call("sd_main_plugin", "described", pack_call("sd_main_plugin", "registry", pack_call("sd_lib", "machine_config")))


def _text(value) -> str | None:
    return value if isinstance(value, str) and value else None


def installed(entries: list[dict]) -> list[dict]:
    """Each registered plugin (sd:15418): its folder, which names it to Update and Remove, its prefix, its description, whether the dashboard loaded it and at which commit, or why it skipped it, and the problem
    `sd plugin list` names. A checkout that moved since shows in `pending`."""
    from .v2 import plugins

    loaded = {entry["root"]: entry for entry in plugins.LOADED}
    skipped = {entry["root"]: entry["why"] for entry in plugins.SKIPPED if entry.get("root")}
    rows = []
    for entry in entries:
        root, prefix = str(entry.get("root") or ""), _text(entry.get("prefix"))
        problem = entry.get("why") if not entry.get("readable") else (
            entry.get("interfaceError") or entry.get("manifestError") or entry.get("dashboardError") or entry.get("interfaceWarning"))
        rows.append({"prefix": prefix, "root": root, "name": _text(entry.get("name")), "builtin": bool(entry.get("builtin")),
                     "description": _text(entry.get("description")),
                     "loaded": root in loaded,
                     "loaded_head": _text(loaded.get(root, {}).get("head")), "skipped": str(skipped.get(root) or ""),
                     "problem": str(problem or "")})
    return rows


def built_ins_off(entries: list[dict]) -> list[dict]:
    """Each built-in plugin `entries` leaves out (sd:16113), as `installed` rows it: this machine turned it off, or an
    installed plugin holds its prefix, and then `why` names that plugin's folder, as an offer does."""
    held = {entry["prefix"]: entry["root"] for entry in entries if _text(entry.get("prefix")) and not entry.get("builtin")}
    on = {entry["root"] for entry in entries}
    off = pack_call("sd_main_plugin", "described", [root for root in pack_call("sd_main_plugin", "shipped").values() if root not in on])
    return [{**row, "off": True, "why": f"Not installable: prefix {row['prefix']} is held by {held[row['prefix']]}"
             if row["prefix"] in held else ""} for row in installed(off)]


def pending(entries: list[dict]) -> list[dict]:
    """What a restart would change (sd:15418): each plugin registered since the start (`added`), dropped since
    (`removed`), or whose checkout left the commit it was loaded at (`updated`), by folder. A folder sd could not read
    now (a stalled volume: unreadable, with no checkout) has no head to compare, so it is no update. A built-in has none
    either: a changed file of it restarts the server as a changed build (`runtime.build_digests`, sd:16113)."""
    from .v2 import plugins

    was = {entry["root"]: entry.get("head") for entry in (*plugins.LOADED, *plugins.SKIPPED) if entry.get("root")}
    now = {str(entry["root"]): entry.get("head") for entry in entries if entry.get("root")}
    unknown = {str(entry["root"]) for entry in entries if entry.get("root") and not entry.get("readable")
               and "checkout" not in entry}
    names = {str(entry["root"]): entry["prefix"] for entry in (*plugins.LOADED, *plugins.SKIPPED, *entries)
             if entry.get("root") and _text(entry.get("prefix"))}
    changes = [(root, "added") for root in now if root not in was] + [(root, "removed") for root in was if root not in now]
    changes += [(root, "updated") for root in now if root in was and root not in unknown and now[root] != was[root]]
    return [{"name": names.get(root, root), "root": root, "change": change} for root, change in sorted(changes)]


def _offer(manifest, root, held: dict) -> dict:
    """One manifest the Install list offers: what it declares, and why it cannot be installed ("" when it can)."""
    offer: dict = {"root": str(root), "prefix": None, "description": None, "pages": False, "kinds": [], "config": [], "why": ""}
    try:
        with manifest.open("rb") as handle:
            raw = handle.read(MANIFEST_BYTES + 1)
        if len(raw) > MANIFEST_BYTES:
            raise ValueError(f"it is larger than {MANIFEST_BYTES} bytes")
        body = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError) as error:  # a bad encoding or JSON is a ValueError
        return {**offer, "why": f"Not installable: its {MANIFEST} does not read: {error}"}
    if not isinstance(body, dict):
        return {**offer, "why": f"Not installable: its {MANIFEST} is not a JSON object"}
    prefix, kinds, config, dashboard = body.get("prefix"), body.get("kinds"), body.get("config"), body.get("dashboard")
    offer.update(prefix=_text(prefix), description=_text(body.get("description")),
                 pages=isinstance(dashboard, dict) and "pages" in dashboard,
                 kinds=sorted(k for k in kinds if isinstance(k, str)) if isinstance(kinds, dict) else [],
                 config=sorted(k for k in config if isinstance(k, str)) if isinstance(config, dict) else [])
    try:
        pack_call("sd_main_manifest", "validate_interface", body)
    except ValueError as error:
        return {**offer, "why": f"Not installable: {error}"}
    if not isinstance(prefix, str) or not PREFIX.fullmatch(prefix):
        offer["why"] = "Not installable: it names no prefix of two to eight lowercase letters"
    elif prefix in held:
        offer["why"] = f"Not installable: prefix {prefix} is held by {held[prefix]}"
    return offer


def _in_checkout(path, held: dict, registered: set) -> dict[str, dict]:
    """The offers at one checkout or one folder below it, by folder; the only part that reads the checkout's files."""
    top = path.resolve()
    if not top.is_dir():
        return {}  # a repository with no checkout on this machine
    found: dict[str, dict] = {}
    for manifest in (top / MANIFEST, *sorted(top.glob(f"*/{MANIFEST}"))):
        root = manifest.parent.resolve()
        if (root != top and top not in root.parents) or str(root) in registered:
            continue
        if manifest.is_file():
            found[str(root)] = _offer(manifest, root, held)
    return found


def _keep(read, box: list) -> None:
    try:
        box.append(read())
    except Exception as error:  # noqa: BLE001 - answered to the caller, who names it
        box.append(error)


def _bounded(reads: dict, seconds: float) -> dict:
    """Each `reads[key]()`'s answer or the exception it raised, by key, or None for one still silent after `seconds`;
    each in its own daemon thread.

    A read stalled on a volume (an ejected or hung disk) blocks its thread, not the page. While that thread lives, the
    key answers None at once, with no second thread beside it: a stalled volume holds one thread, and an answer read
    against an older state is never used."""
    import time

    started = {}
    with _READING_LOCK:
        for key, read in reads.items():
            if key in _READING and _READING[key][0].is_alive():
                continue
            box: list = []
            _READING[key] = (threading.Thread(target=_keep, args=(read, box), daemon=True, name=f"settings read {key}"),
                             box)
            _READING[key][0].start()
            started[key] = _READING[key]
    deadline = time.monotonic() + seconds
    for thread, _ in started.values():
        thread.join(max(0.0, deadline - time.monotonic()))
    return {key: started[key][1][0] if key in started and started[key][1] else None for key in reads}


def clones_folder():
    """Where Add repository clones (sd:15772). The folder is the list of added repositories: there is no other store.
    Its `.removed` child holds each clone Remove moved aside (`_aside`); nothing lists it and nothing empties it."""
    import os
    from pathlib import Path

    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "sd-ai-command-pack" / "plugin-repos"


def clones() -> list:
    folder = clones_folder()
    return sorted(p for p in folder.iterdir() if (p / ".git").is_dir() and not p.name.startswith(".")) if folder.is_dir() else []


def _git(*args: str, cwd=None, seconds: float = 20.0, stdin: str | None = None, action: str = ""):
    import os

    fed: dict = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, timeout=seconds, check=False,
                          **fed, env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "https:ssh",
                                       **({"GIT_REFLOG_ACTION": action} if action else {})})


def repositories() -> list[dict]:
    """Each added repository: its folder and the address it came from."""
    return [{"root": str(p), "name": p.name, "url": _git("config", "--get", "remote.origin.url", cwd=p).stdout.strip()} for p in clones()]


def _clone(url: str):
    """Clone a plugin repository, whose plugins the Install list then offers. Nothing in it runs until one is installed."""
    import shutil
    import tempfile

    name = "-".join(REPO_URL.fullmatch(url)[1].split("/")[-2:])
    folder = clones_folder()
    target = folder / name
    with VERB_LOCK:
        if target.exists():
            raise ValueError(f"{name} is already added, at {target}")
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder, prefix=".clone-") as tmp:
            fresh = f"{tmp}/repo"
            try:
                done = _git("clone", "--quiet", "--", url, fresh, seconds=CLONE_SECONDS)
            except subprocess.TimeoutExpired:
                raise ValueError(f"git clone of {url} ran past {CLONE_SECONDS:g} seconds; nothing was added") from None
            if done.returncode:
                raise ValueError(f"git clone of {url} failed: {(done.stderr.strip().splitlines() or ['no reason given'])[-1]}")
            from pathlib import Path

            found = _in_checkout(Path(fresh), {}, set())
            if not found:
                raise ValueError(f"{url} holds no {MANIFEST} at its top or one folder below; nothing was added")
            shutil.move(fresh, target)
    return {"verb": "clone", "name": str(target), "said": [f"added {name}: {len(found)} plugins"]}


def _keep_commits(clone: Path) -> None:
    """Refuse a clone with a commit no remote-tracking ref holds: one HEAD or any ref reaches, or one only a reflog
    names, made on a pinned HEAD before another version was picked (lead review, sd:15862).

    The reflogs of HEAD and the local refs only (sd:15921): a remote-tracking ref's names each tip its remote rewrote
    since, which is no work of the clone's. Read from git's files, as each entry names the commit left too, and that is
    the last mention once the entry that made it expired; `git log -g` prints the commit reached. A clone with no such
    file, as under git's reftable store, is asked for every reflog."""
    logs = clone / ".git" / "logs"
    named, asked = "", ["--reflog"]
    if (logs / "HEAD").is_file():
        mine = [logs / "HEAD", *(p for p in logs.glob("refs/**/*") if p.is_file() and p.relative_to(logs).parts[1] != "remotes")]
        try:
            entries = [line.split(" ", 2) for log in mine for line in log.read_text(encoding="utf-8", errors="replace").splitlines()]
        except OSError as error:
            raise ValueError(f"{clone.name} has a git log that does not read, {error}: {clone}") from None
        named = "".join(f"{commit}\n" for commit in {commit for entry in entries for commit in entry[:2]} if commit.strip("0"))
        asked = ["--ignore-missing", "--stdin"]
    for positive, fed, what in (
            (["HEAD", "--all"], None, "unpushed commits, or"),
            (asked, named, "a commit that no branch or tag holds, only git's log of the clone (git reflog): made here, or since "
                           "rewritten on the remote. Or")):
        done = _git("log", "--oneline", "-1", *positive, "--not", "--remotes", cwd=clone, stdin=fed)
        if done.returncode or done.stdout.strip():
            raise ValueError(f"{clone.name} has {what} git could not say: {clone}")


def _keep_tags(clone: Path) -> None:
    """Refuse a clone with an annotated tag its remote does not hold (second review, sd:15862). The tag object, its
    message and signature, is in no commit the unpushed read sees, and git records no fetch of a tag: only the remote
    can say. A clone with no annotated tag asks nothing."""
    tags = _git("for-each-ref", "--format=%(objecttype) %(objectname)%09%(refname)", "refs/tags", cwd=clone)
    mine = {line[4:] for line in tags.stdout.splitlines() if line.startswith("tag ")}
    if not (tags.returncode or mine):
        return
    held = None
    if not tags.returncode:
        try:
            held = _git("ls-remote", "--tags", "--refs", "origin", cwd=clone, seconds=30)
        except subprocess.TimeoutExpired:
            pass
    if held is None or held.returncode:
        raise ValueError(f"{clone.name} may hold an annotated tag of its own: its tags could not be checked: {clone}")
    only = sorted(mine - set(held.stdout.splitlines()))
    if only:
        raise ValueError(f"{clone.name} holds the tag {only[0].partition('refs/tags/')[2]}, which its remote does not: "
                         f"push it, or move the clone aside by hand: {clone}")


def _keep_worktrees(clone: Path) -> None:
    """Refuse a clone with a linked worktree (lead review, sd:15862): its commits and its records are in the clone's
    git directory, and Remove's other reads see the clone's own HEAD, branches, tags and stash only."""
    listed = _git("worktree", "list", "--porcelain", cwd=clone)
    others = [line[len("worktree "):] for line in listed.stdout.splitlines() if line.startswith("worktree ")][1:]
    if others:
        raise ValueError(f"{clone.name} has a linked worktree, {others[0]}: remove it first (git worktree remove): {clone}")
    if listed.returncode:
        raise ValueError(f"{clone.name} has worktrees git could not list: {clone}")


def _keep_submodules(clone: Path) -> None:
    """Refuse a clone with an initialized submodule (lead review, sd:15862): its commits, stash and branches are under
    the clone's `.git/modules`, where none of Remove's reads looks, and Remove does not walk in to judge them. A
    submodule `.gitmodules` names and nobody initialized has no folder there."""
    modules = clone / ".git" / "modules"
    held = sorted(p.name for p in modules.iterdir()) if modules.is_dir() else []
    if held:
        raise ValueError(f"{clone.name} has an initialized submodule, {held[0]}: its work is not read, so move the "
                         f"clone aside by hand: {clone}")


def _keep_flagged(clone: Path) -> None:
    """Refuse a clone with a file the index hides from `git status` (lead review, sd:15862): marked skip-worktree or
    assume-unchanged, an edit to it is in no read of Remove's. The flag alone refuses; the file is not compared.
    `git ls-files -v` tags a skip-worktree entry `S` and writes the tag of an assume-unchanged one in lower case."""
    # ls-files-form: plain -- each entry's tag is read; an unmerged path listed once per stage changes no answer.
    listed = _git("ls-files", "-v", "-z", cwd=clone)
    hidden = [entry[2:] for entry in listed.stdout.split("\0") if entry[:1].islower() or entry[:1] == "S"]
    if hidden:
        raise ValueError(f"{clone.name} hides {hidden[0]} from git status (skip-worktree or assume-unchanged), so an edit "
                         f"to it is not seen: clear the flag, or move the clone aside by hand: {clone}")
    if listed.returncode:
        raise ValueError(f"{clone.name} has files git could not list: {clone}")


def _aside(clone: Path) -> Path:
    """Move a clone into `.removed` beside the clones and answer where it is (lead ruling, sd:15862): Remove deletes
    nothing. Review after review found one more thing in a clone that Remove's reads do not see, last a hook under
    `.git/hooks`; a clone moved whole keeps them all. The same folder's child, so the rename stays on one volume."""
    import os
    import time

    dest = clones_folder() / ".removed" / f"{clone.name}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"
    try:
        dest.parent.mkdir(exist_ok=True)
        if os.path.lexists(dest):  # a rename replaces an empty folder: never over, and never into, one that is there
            raise FileExistsError(f"{dest} exists")
        clone.rename(dest)
    except OSError as error:
        raise ValueError(f"{clone.name} was not moved, and is where it was: {error}") from None
    return dest


def _forget(root: str):
    """Take an added repository off the list: move its clone aside (`_aside`), never delete it. Only one of `clones()`,
    with no plugin registered from it. A clone with work of its own is refused first, as an early warning and no longer
    the last guard: a changed or ignored file, a file an index flag hides, an unpushed commit, a stash, a linked
    worktree, an initialized submodule, an annotated tag its remote does not hold."""
    with VERB_LOCK:
        clone = next((p for p in clones() if str(p) == root), None)
        if clone is None:
            raise ValueError(f"{root} is not an added repository")
        real = str(clone.resolve())
        used = [str(e.get("prefix") or e["root"]) for e in _entries() if f"{e['root']}/".startswith(f"{real}/")]
        if used:
            raise ValueError(f"{clone.name} still has installed plugins: {', '.join(used)}. Remove them first.")
        _keep_worktrees(clone)  # first: the unpushed read sees a worktree's commit too, and this one names the worktree
        # Outside review (sd:15862): a file git ignores and a stash are in neither of the first two reads, and each can
        # be the only copy of someone's work. A compiled file in a `__pycache__` is the dashboard's own, written when it
        # loads a plugin's pages.
        # `--untracked-files=all` (lead review, sd:15862): the clone's `status.showUntrackedFiles=no` hid an untracked draft.
        for args, what in ((("status", "--porcelain", "--ignored", "--untracked-files=all"), "changed files"),
                           (("stash", "list"), "stashed work")):  # before the unpushed read, which sees a stash as a ref
            done = _git(*args, cwd=clone)
            # A compiled file only (lead review, sd:15862): any other file under a `__pycache__` is someone's. Git
            # quotes a path with a space or a letter that is not ASCII, so the quotes come off before the name is read.
            found = [line for line in done.stdout.splitlines()
                     if not (line.startswith("!! ") and line.rstrip('"').endswith(".pyc")
                             and "__pycache__" in line[3:].strip('"').split("/")[:-1])]
            if not done.returncode and found and all(line.startswith("!! ") for line in found):
                raise ValueError(f"{clone.name} holds {found[0][3:]}, a file git ignores and no remote keeps: "
                                 f"move it, or move the clone aside by hand: {clone}")
            if done.returncode or found:
                raise ValueError(f"{clone.name} has {what}, or git could not say: {clone}")
        _keep_commits(clone)
        _keep_flagged(clone)
        _keep_submodules(clone)
        _keep_tags(clone)
        dest = _aside(clone)
    return {"verb": "forget", "name": root,
            "said": [f"moved {root} to {dest}: nothing was deleted; delete that folder by hand when you no longer need it"]}


def available(connection: sqlite3.Connection, entries: list[dict]) -> list[dict]:
    """The Install list (sd:15418): each `sd-plugin.json` at a repository row's checkout or one folder below it that no
    registration names, by folder. No store of its own: the manifests the checkouts hold. A folder that resolves
    outside its checkout, a link out, is left out. Each checkout reads on its own bound (`CHECKOUT_SECONDS`): one on a
    stalled volume is one row that says so, and the rest still list (lead review of build/sd-4697)."""
    from sd_db import paths, repos

    held = {entry["prefix"]: str(entry.get("root")) for entry in entries if _text(entry.get("prefix"))}
    registered = {str(entry.get("root")) for entry in entries}
    tops = {}
    for row in repos.registered(connection):
        try:
            top = paths.expand(row["path"])
        except (ValueError, paths.PathRefused):
            continue
        tops[str(top)] = top
    tops.update((str(p), p) for p in clones())
    read = _bounded({key: (lambda top=top: _in_checkout(top, held, registered)) for key, top in tops.items()},
                    CHECKOUT_SECONDS)
    found: dict[str, dict] = {}
    for key, answer in sorted(read.items()):
        if isinstance(answer, dict):
            for root, offer in answer.items():
                found.setdefault(root, {**offer, "repo": key})
            continue
        why = f"did not answer within {CHECKOUT_SECONDS:g}s" if answer is None else f"does not read: {answer}"
        found.setdefault(key, {"root": key, "prefix": None, "description": None, "pages": False, "kinds": [],
                               "config": [], "why": f"Not installable: its checkout {why}"})
    return [found[root] for root in sorted(found)]


def _keys(prefix: str) -> tuple[list[dict], str]:
    """One plugin's declared keys, each named `<prefix>.<key>`, or why they were not read."""
    try:
        listed = pack_call("sd_main_config", "config_values", prefix)
    except ValueError as error:
        return [], f"{prefix}: {error}; fix it with `sd config set {prefix}.<key> <value>`"
    return [{**_row(f"{prefix}.{key}", spec), "prefix": prefix} for key, spec in listed.items()], ""


def _plugins(entries: list[dict]) -> tuple[list[dict], str]:
    """Each registered plugin's declared keys, by prefix then key (sd:12087), and why any plugin's keys were not read:
    one plugin's unreadable list (a stored value its new manifest refuses) leaves the others' controls, as a bad one
    blanked every plugin's (sd:12211 lead review). The prefixes read at once: while one plugin's folder stalls, sd
    holds each prefix registered after it for its bound, and one after another that was a bound per plugin."""
    from concurrent.futures import ThreadPoolExecutor

    prefixes = sorted({e["prefix"] for e in entries if isinstance(e.get("prefix"), str) and e.get("config")})
    with ThreadPoolExecutor(max_workers=max(1, min(8, len(prefixes)))) as pool:
        read = list(pool.map(_keys, prefixes))
    return [row for rows, _ in read for row in rows], "; ".join(why for _, why in read if why)


def _core() -> dict:
    listed = pack_call("sd_main_config", "config_values", "sd")
    return {"fleet": [_row(key, listed[key]) for key in FLEET], "host": this_host(),
            "machine": [{**_row(key, listed[key]), "default": default} for key, default in MACHINE.items()]}


def document(*, now: str, connection: sqlite3.Connection | None = None) -> dict:
    """The Fleet, This machine and Plugins sections: each key's row, or None with the reason its list was not read. With a
    connection, the Plugins section's registered plugins, the Install list and what waits for a restart too."""
    try:
        doc: dict = {"read": now, **_core(), "reason": ""}
    except ValueError as failed:
        doc = {"read": now, "fleet": None, "machine": None, "reason": str(failed)}
    # sd:15913: each registered repository as the `repo` table spells it, the spelling `sd.status_companions` holds, for
    # the row's picker. None with no connection: the page then keeps the plain field, as an empty list would mark every
    # repository the value names as not registered. A table that does not read raises, as the Install list's read does.
    from sd_db import repos

    doc["registered"] = [row["path"] for row in repos.registered(connection)] if connection is not None else None
    try:
        entries = _entries()
        plugins, reason = _plugins(entries)
    except ValueError as failed:
        return {**doc, "plugins": None, "plugins_reason": str(failed), "installed": None, "available": None, "restart": []}
    doc = {**doc, "plugins": plugins, "plugins_reason": reason, "installed": installed(entries),
               "off": built_ins_off(entries), "restart": pending(entries)}
    return {**doc, "available": available(connection, entries) if connection is not None else None, "repos": repositories()}


def _unset_hint(name: str) -> str:
    """One scoped command per store: a plain unset with no line here clears the shared row (sd:13217)."""
    return (f"{name} takes a value; unset the shared row with sd config unset --shared {name}; "
            f"sd config unset --local {name} removes this machine's line.")


def request(payload) -> object:
    """`POST /api/settings/fleet {key, value, before}`: the write `sd config set` makes, or `ValueError` (400) before it."""
    key, value, before = payload.get("key"), payload.get("value"), payload.get("before")
    if (set(payload) != {"key", "value", "before"} or key not in (*FLEET, *MACHINE) or not isinstance(value, str)
            or not (before is None or isinstance(before, str))):
        raise ValueError(f"Expected {{key, value, before}}, the key one of {', '.join((*FLEET, *MACHINE))}.")
    value = value.strip()
    if key in FLEET and (not value or value.startswith("-")):  # a machine key has no shared row to unset
        raise ValueError(_unset_hint(f"sd.{key}"))
    return lambda connection: _set("sd", key, value, before=before)


def request_plugin(payload) -> object:
    """`POST /api/settings/plugin {key, value}`, the key `<prefix>.<key>`: `sd config set` checks that the prefix is
    registered and the value fits the manifest's pattern, and its refusal answers 400, as one here does."""
    key, value = payload.get("key"), payload.get("value")
    found = PLUGIN_KEY.fullmatch(key) if isinstance(key, str) else None
    if set(payload) != {"key", "value"} or not found or not isinstance(value, str):
        raise ValueError("Expected {key, value}, the key <prefix>.<key> of a registered plugin.")
    value = value.strip()
    if not value or value.startswith("-"):
        raise ValueError(_unset_hint(key))
    return lambda connection: _set(found[1], found[2], value)


#: A full commit id, as the preview names it and the verb takes it back.
COMMIT = re.compile(r"[0-9a-f]{40}")
#: What a pages folder runs: the page's script, and each file Python here imports, compiled ones too (sd:16010). `.pyd` is
#: Windows' extension module, which `all_suffixes` names there only.
CODE = (".js", ".pyd", *importlib.machinery.all_suffixes())
#: The files of a plugin's checkout that run on this machine: its pages' code, its manifest's commands, its scripts, and
#: the skills and agents the next `sd_install.py --user` copies for the operator's agents to follow (sd:15862).
RUNS = re.compile(rf"(?:^|/)(?:sd-plugin\.json|bin/[^/]+|(?:skills|agents)/.+|[^/]+(?:\.sh|{'|'.join(map(re.escape, CODE))}))$")
PREVIEW_COMMITS = 30
PREVIEW_FILES = 80
PREVIEW_VERSIONS = 5


def _head(folder: str) -> tuple[str | None, str | None]:
    """The git checkout `folder` is in and its HEAD commit, or None for each: a folder outside git has no commit to pin.
    Git that did not answer is a refusal, not that folder: read as one, Install ran with no commit (outside review, sd:15862)."""
    if not Path(folder).is_dir():  # git has nowhere to start; sd refuses the folder itself
        return None, None
    try:
        top, head = _git("rev-parse", "--show-toplevel", cwd=folder), _git("rev-parse", "HEAD", cwd=folder)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(f"git did not answer for {folder}: read it again") from error
    if top.returncode or head.returncode or not COMMIT.fullmatch(head.stdout.strip()):
        return None, None
    return top.stdout.strip(), head.stdout.strip()


def _versions(top: str, latest: str | None) -> list[dict]:
    """The versions a checkout offers: Latest, the head of origin's default branch, then its newest tags, each with its commit."""
    found = [{"label": "Latest", "commit": latest, "follow": True}] if latest else []
    listed = _git("for-each-ref", "--sort=-version:refname", f"--count={PREVIEW_VERSIONS}",
                  "--format=%(refname:short)%09%(objectname)%09%(*objectname)", "refs/tags", cwd=top)
    for line in listed.stdout.splitlines():
        name, plain, peeled = (line.split("\t") + ["", ""])[:3]
        if COMMIT.fullmatch(peeled or plain):
            found.append({"label": name, "commit": peeled or plain, "follow": False})
    return found


def _default(top: str) -> str:
    """origin's default branch, by its short name ("main"), or "" when the checkout names none."""
    head = _git("symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD", cwd=top).stdout.strip()
    if head.startswith("origin/"):
        return head[len("origin/"):]
    return next((name for name in ("main", "master")
                 if _git("rev-parse", "-q", "--verify", f"refs/remotes/origin/{name}", cwd=top).returncode == 0), "")


def _following(top: str) -> bool:
    """Whether the checkout follows Latest: on origin's default branch, tracking it. The hub's refresh job (repo-sync's
    plugin step) moves such a checkout to each new commit; any other state, a detached HEAD first, it leaves alone."""
    branch = _default(top)
    tracked = _git("rev-parse", "--symbolic-full-name", "@{upstream}", cwd=top).stdout.strip()
    return bool(branch) and _on(top) == branch and tracked == f"refs/remotes/origin/{branch}"


def _on(top: str) -> str:
    """The branch the checkout's HEAD is on, or "" when it is detached."""
    return _git("symbolic-ref", "-q", "--short", "HEAD", cwd=top).stdout.strip()


def _attach(top: str, commit: str, action: str = "") -> None:
    """Put a checkout on origin's default branch at `commit`, tracking origin: it follows Latest. A clone the dashboard
    made, or one that was on that branch before `sd plugin update --commit` pinned it (`_update_at`). A branch that
    holds a commit `commit` does not is refused, never moved."""
    branch = _default(top)
    if not branch:
        raise ValueError(f"{top} names no default branch on origin, so it cannot follow Latest: pick a version.")
    # Lead review (sd:15862): `-B` moves the branch, and a commit only it holds is then under no ref. A pinned clone is
    # detached, so no check of HEAD sees the branch: a commit made on it before the pin was lost here.
    if not _git("show-ref", "--verify", "--quiet", f"refs/heads/{branch}", cwd=top).returncode:
        ahead = _git("rev-list", "--count", f"{commit}..refs/heads/{branch}", cwd=top).stdout.strip()
        if ahead != "0":
            raise ValueError(f"Not moved: {branch} in {top} holds {ahead or 'some'} commit{'s' * (ahead != '1')} that "
                             f"{commit[:12]} does not. Merge or reset it by hand, or pick a version.")
    for args in (("checkout", "--no-overwrite-ignore", "-B", branch, commit), ("branch", f"--set-upstream-to=origin/{branch}", branch)):
        done = _git(*args, cwd=top, seconds=60, action=action)
        if done.returncode:
            raise ValueError(f"git did not put {top} on {branch}: {(done.stderr.strip().splitlines() or ['no reason given'])[-1]}")


def _managed(top: str | None) -> bool:
    """Whether the dashboard cloned this checkout (Plugin repositories), so it may move it to a picked version."""
    return bool(top) and Path(top).resolve().is_relative_to(clones_folder().resolve())


def preview(parameters: dict) -> object:
    """`GET /api/settings/plugins/preview?verb=&name=[&commit=]` (sd:15772): what Install or Update would bring in, read
    before it runs. Plugin code runs in the dashboard's process, so the operator sees the commit, the commits and files
    that change, which of them run, and the commands the manifest declares; the verb then runs at that commit only.
    `versions` is what may be picked: Latest, the default, then the newest tags. An Install picks one only in a
    repository the dashboard cloned; your own folder installs as it stands."""
    one = lambda key: (parameters.get(key) or [None])[0] if isinstance(parameters.get(key), list) else parameters.get(key)  # noqa: E731 - parse_qs lists
    verb, name, want = one("verb"), one("name"), one("commit")
    if (verb not in ("add", "update") or not isinstance(name, str) or not name.startswith("/") or len(name) > 4096
            or (want is not None and not COMMIT.fullmatch(want))):
        raise ValueError("Expected ?verb=add|update&name=<a plugin's folder, as an absolute path>, and commit as 40 hex digits.")
    top, head = _head(name)
    out: dict = {"verb": verb, "name": name, "checkout": top, "from": head, "to": head, "commits": [], "more": 0, "back": 0,
                 "files": [], "files_total": 0, "runs": 0, "dirty": False, "declares": {}, "versions": [], "moves": [],
                 "following": False, "managed": False,
                 "why": "", "note": ""}
    try:
        if not top:
            if verb == "update":
                return {**out, "why": f"{name} is not in a git checkout, so it has nothing to update."}
            own = _declares(Path(name))
            return {**out, "declares": own, "note": "This folder is not under git, so no commit pins what you install.",
                    "why": "" if own else UNREAD.format(at="in its folder")}
        out["dirty"] = bool(_git("status", "--porcelain", "--", name, cwd=top).stdout.strip())
        out.update(following=_following(top), managed=_managed(top))
        moves = verb == "update" or _managed(top)
        latest = None
        if moves:
            if _git("fetch", "--quiet", "--tags", cwd=top, seconds=30).returncode:
                out["note"] = "git fetch failed, so this compares with what was fetched before."
            # origin's default branch, which `_attach` puts the clone on, never the upstream of the branch it sits on (sd:15917).
            branch = _default(top)
            if branch:
                latest = _git("rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}^{{commit}}", cwd=top).stdout.strip()
            out["versions"] = _versions(top, latest)
        to = want or (latest if moves else None) or head
        siblings: list[dict] = []
        if verb == "update" and not (want or latest):
            return {**out, "why": "Its checkout names no default branch on origin, so there is no Latest to move to."}
        if to != head:
            if not moves:
                return {**out, "why": "This folder is your own checkout, so it installs as it stands: move it yourself to install another version."}
            if _git("cat-file", "-e", f"{to}^{{commit}}", cwd=top).returncode:
                return {**out, "why": f"This checkout holds no commit {to[:12]}."}
            log = _git("log", "--format=%h %s", f"--max-count={PREVIEW_COMMITS + 1}", f"{head}..{to}", cwd=top).stdout.splitlines()
            back = _git("rev-list", "--count", f"{to}..{head}", cwd=top).stdout.strip()
            # `-z` (lead review, sd:15862): git quotes a path that is not ASCII, and the closing quote hid its extension.
            # A rename or a copy is its status and two paths, any other change one; the last is the path that comes in.
            names = iter(_git("diff", "--name-status", "-z", head, to, cwd=top).stdout.split("\0"))
            changed = [[status, *(next(names, "") for _ in range(2 if status[:1] in "RC" else 1))] for status in names if status]
            files = [{"change": parts[0][:1], "path": parts[-1], "runs": bool(RUNS.search(parts[-1]))} for parts in changed]
            siblings = [e for e in _entries() if e.get("checkout") == top and e.get("root") != name]
            others = [str(e.get("prefix") or e["root"]) for e in siblings]
            out.update(to=to, commits=log[:PREVIEW_COMMITS], more=max(0, len(log) - PREVIEW_COMMITS), back=int(back or 0),
                       files=sorted(files, key=lambda f: (not f["runs"], f["path"]))[:PREVIEW_FILES], files_total=len(files),
                       runs=sum(f["runs"] for f in files), moves=others)
        # For an Update too (lead review, sd:15862): a commit that adds a channel's command showed none in the question.
        own = _declares(Path(name)) if to == head else _declares_at(top, to, Path(name).resolve().relative_to(Path(top).resolve()))
        out["declares"] = _with_siblings(top, str(to), own, siblings)
        if not out["declares"]:
            return {**out, "why": UNREAD.format(at="in its folder" if to == head else f"at {str(to)[:12]}")}
    except PagesUnread as unread:
        at = "in its folder" if out["to"] == out["from"] else f"at {str(out['to'])[:12]}"
        return {**out, "why": f"The dashboard.pages folder of this plugin, or of one that moves with it, could not be read {at}: {unread}. "
                              "The code it would run cannot be shown. Read it, then use `sd plugin add` or `sd plugin update` in a terminal."}
    except (OSError, subprocess.TimeoutExpired) as error:
        return {**out, "why": f"git did not answer: {type(error).__name__}"}
    return out


#: Why a preview asks nothing (lead review, sd:15862): `_declares` and `_declares_at` answer `{}` for a manifest they cannot
#: read, and the question then showed no command, while the install follows a link and the pack runs what it finds.
UNREAD = (f"{MANIFEST} of this plugin, or of one that moves with it, {{at}} is a link, is missing or is not a JSON object, so the "
          "commands it would run cannot be shown. Read it, then use `sd plugin add` or `sd plugin update` in a terminal.")


def _with_siblings(top: str, commit: str, own: dict, siblings: list[dict]) -> dict:
    """`own`, the picked plugin's `declares`, with what each registered plugin the move takes along declares at `commit`
    (lead review, sd:15929): the move puts every plugin of the checkout there, and a command it adds to a sibling runs as
    the picked one's does. Same keys, so the page reads it as before; a sibling's entry names it: `bb: bin/x send`."""
    out = dict(own)
    for entry in siblings:
        label = str(entry.get("prefix") or entry["root"])
        theirs = _declares_at(top, commit, Path(entry["root"]).resolve().relative_to(Path(top).resolve()))
        if not (own and theirs):
            return {}
        for key, found in theirs.items():
            out[key] = out.get(key, 0) + found if key == "code_total" else [*out.get(key, []), *(f"{label}: {one}" for one in found if one)]
    return out


def _declares_at(top: str, commit: str, folder: Path) -> dict:
    """`_declares` for a version not checked out: its manifest and its pages' code files, read from the commit."""
    at = "" if str(folder) == "." else f"{folder.as_posix()}/"
    shown = _git("show", f"{commit}:{at}{MANIFEST}", cwd=top)
    linked = _git("ls-tree", commit, "--", f"{at}{MANIFEST}", cwd=top).stdout.startswith("120000")  # `show` prints a link's target
    try:
        body = json.loads(shown.stdout) if shown.returncode == 0 and not linked else None
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return {}
    pages = _pages(body)
    return _runs(body, _code(pages, _files_at(top, commit, PurePosixPath(folder.as_posix()), pages)) if pages else [])


class PagesUnread(Exception):
    """A pages folder the preview cannot read, and why. An empty code list would say that the plugin adds none (sd:15933)."""


def _pages(body: dict) -> PurePosixPath | None:
    """The pages folder a manifest names, or None where it names none; what the pack's `validate_pages` refuses is unread."""
    dashboard = body.get("dashboard")
    if dashboard is None or (isinstance(dashboard, dict) and "pages" not in dashboard):
        return None
    named = dashboard["pages"] if isinstance(dashboard, dict) else None
    if not isinstance(named, str) or not named.strip() or PurePosixPath(named).is_absolute() or ".." in PurePosixPath(named).parts:
        raise PagesUnread(f"{named!r} names no folder inside the plugin")
    return PurePosixPath(named)


def _code(pages: PurePosixPath, files) -> list[str]:
    """The code of a pages folder's (path, whether it is a link) files. A link of another name may be a package the
    dashboard imports, so it is named too."""
    return sorted(f"{pages / path}{'' if path.endswith(CODE) else ' (a link, not followed)'}"
                  for path, link in files if link or path.endswith(CODE))


def _files_at(top: str, commit: str, plugin: PurePosixPath, pages: PurePosixPath) -> list[tuple[str, bool]]:
    """Each file of a pages folder in a commit, with its links followed as the disk follows them (sd:15933): git's own
    `--follow-symlinks` stops at a `.`, as in a link to the plugin's root."""
    listed = _git("ls-tree", "-r", "-t", "-z", commit, cwd=top)
    if listed.returncode:
        raise PagesUnread("git did not list the commit")
    rows = (row.partition("\t") for row in listed.stdout.split("\0") if row)
    tree = {path: about.split() for about, _, path in rows}  # mode, type, object
    at: list[str] = []
    todo, links = [*reversed((plugin / pages).parts)], 0
    while todo:
        part = todo.pop()
        if part == ".." and at:
            at.pop()
            continue
        mode, _, held = tree.get("/".join([*at, part]), ("", "", ""))
        if mode == "120000" and links < 40:
            links += 1
            blob = _git("cat-file", "blob", held, cwd=top)
            if blob.returncode or not blob.stdout:
                raise PagesUnread(f"git did not read the link {'/'.join([*at, part])!r}")
            target = PurePosixPath(blob.stdout)
            if not target.is_absolute():
                todo += reversed(target.parts)
                continue
        if mode != "040000":
            raise PagesUnread(f"{str(pages)!r} leads to no folder")
        at.append(part)
    if tuple(at[:len(plugin.parts)]) != plugin.parts:
        raise PagesUnread(f"{str(pages)!r} leads outside the plugin")
    under = "".join(f"{part}/" for part in at)
    return [(path[len(under):], not mode.startswith("100")) for path, (mode, *_) in tree.items() if path.startswith(under) and mode != "040000"]


def _files_in(root: Path, pages: PurePosixPath) -> list[tuple[str, bool]]:
    """`_files_at` for the folder on disk. Of a `__pycache__`, only what git tracks: the rest is this machine's own cache."""
    import os

    def stop(error: OSError):
        raise error

    folder, found = root / pages, []
    try:
        if not folder.is_dir():
            raise PagesUnread(f"{str(pages)!r} leads to no folder")
        if not folder.resolve().is_relative_to(root.resolve()):
            raise PagesUnread(f"{str(pages)!r} leads outside the plugin")
        for at, folders, files in os.walk(folder, onerror=stop):
            folders[:] = [name for name in folders if name not in ("__pycache__", ".git")]
            paths = [Path(at) / name for name in (*folders, *files)]
            found += [(path.relative_to(folder).as_posix(), path.is_symlink()) for path in paths if path.is_symlink() or path.name in files]
        # Outside git this lists nothing. A tracked cache file can run in place of its source (sd:16010).
        for name in _git("ls-files", "-z", "--deduplicate", cwd=folder).stdout.split("\0"):
            if "__pycache__" in PurePosixPath(name).parts and os.path.lexists(folder / name):
                found.append((name, (folder / name).is_symlink()))
    except OSError as error:
        raise PagesUnread(f"{str(pages)!r}: {error.strerror}") from None
    return found


def _declares(root: Path) -> dict:
    """What a manifest says the plugin runs: its pages' code files, and each channel's command."""
    try:
        body = None if (root / MANIFEST).is_symlink() else json.loads((root / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(body, dict):
        return {}
    pages = _pages(body)
    return _runs(body, _code(pages, _files_in(root, pages)) if pages else [])


def _runs(body: dict, code: list[str]) -> dict:
    """What a manifest says the plugin runs, with its pages' code files: the gate's `declares`. `skills`, `agents` and `bin`
    are the names the next `sd_install.py --user` copies beside the pack's or links on PATH (sd:15862)."""
    named = lambda key: [n for n in body[key] if isinstance(n, str)] if isinstance(body.get(key), list) else []  # noqa: E731
    channels = body.get("channels") if isinstance(body.get("channels"), list) else []
    # Lead review (sd:15862): a `send` that is no list of strings is a line that says so; joined, a number raised TypeError.
    said = lambda send: (" ".join(send) if isinstance(send, list) and all(isinstance(word, str) for word in send)  # noqa: E731
                         else "no command: its send is not a list of strings")
    return {"code": code[:PREVIEW_FILES], "code_total": len(code),
            "commands": [said(c.get("send", [])) for c in channels if isinstance(c, dict)],
            "skills": named("skills"), "agents": named("agents"), "bin": named("bin"),
            "config": sorted(k for k in body["config"] if isinstance(k, str)) if isinstance(body.get("config"), dict) else [],
            "kinds": sorted(k for k in body["kinds"] if isinstance(k, str)) if isinstance(body.get("kinds"), dict) else []}


def request_plugins(payload) -> object:
    """`POST /api/settings/plugins {verb, name}` (sd:15418): each verb takes a plugin's absolute folder. Not a prefix:
    two folders can hold one (sd:2540), and `sd plugin remove <prefix>` takes the earlier, not the row chosen.
    `ValueError` (400) before sd runs; sd's refusal answers 400 with its reason."""
    verb, name, commit, follow = payload.get("verb"), payload.get("name"), payload.get("commit"), payload.get("follow") is True
    if set(payload) - {"commit", "follow"} != {"verb", "name"} or verb not in (*VERBS, "clone", "forget") or not isinstance(name, str):
        raise ValueError("Expected {verb, name}, the verb add, update, remove, clone or forget; add and update take the "
                         "commit their preview named.")
    name = name.strip()
    if verb == "clone":
        if len(name) > 500 or not REPO_URL.fullmatch(name):
            raise ValueError("Add takes a git address: https://host/owner/repo with no login in it, or git@host:owner/repo.")
        return lambda connection: _clone(name)
    folder = name.startswith("/") and len(name) <= 4096 and not any(ord(c) < 32 or ord(c) == 127 for c in name)
    if not folder:
        raise ValueError(f"{verb.capitalize()} takes a plugin's folder, as an absolute path.")
    # sd:15772, the install gate: Install and Update run at the commit the preview showed, and at no other.
    if verb == "update":
        if not isinstance(commit, str) or not COMMIT.fullmatch(commit):
            raise ValueError("Update takes the commit its preview named: read what changes first.")
        return lambda connection: _update_at(name, commit, follow)
    if verb == "add" and name in pack_call("sd_main_plugin", "shipped").values():
        return lambda connection: _verb(verb, name)  # a built-in (sd:16113): the pack's own code, so no preview shows it
    if verb == "add":
        top, head = _head(name)
        # A picked mode is applied to a clone the dashboard made also when HEAD has nowhere to move (outside review,
        # sd:15862): a version at the clone's commit detaches it, or the nightly refresh moves what the operator pinned.
        if head != commit or (_managed(top) and (follow != _following(top) or _held(str(top)))):
            if not isinstance(commit, str) or not COMMIT.fullmatch(commit) or not _managed(top):
                raise ValueError("Not installed: the folder is not at the commit the preview named. Read the preview again.")
            return lambda connection: _add_at(name, top, commit, follow)
    return lambda connection: _forget(name) if verb == "forget" else _verb(verb, name)


def _update_at(name: str, commit: str, follow: bool, action: str = ""):
    """Update to the commit the preview named. A version pins the checkout there, detached. Latest (`follow`) leaves it
    on origin's default branch, where the hub's refresh job moves it to each new commit: a checkout already there
    fast-forwards, a clone the dashboard made is pinned at the commit and then put on the branch, and your own checkout
    in another state is left to you.

    Every move is `sd plugin update --commit`, at the commit shown (sd:15862). A plain `sd plugin update` fetches first
    and moves to whatever is newest by then, a commit no preview showed; so a checkout on the branch is pinned at the
    commit too and put back on its branch, which must fast-forward there, as sd asks of a plain update."""
    top, head = _head(name)
    if not follow or not top or not head:  # `_head` names both or neither
        return _verb("update", name, "--commit", commit, action=action)
    if _following(top):
        if _git("rev-parse", "--verify", "--quiet", "@{upstream}^{commit}", cwd=top).stdout.strip() != commit:
            raise ValueError("Not updated: the repository moved since you read the preview. Read it again.")
        if head == commit:
            return {"verb": "update", "name": name, "said": [f"at {commit[:12]}, following Latest"]}
        if _git("merge-base", "--is-ancestor", head, commit, cwd=top).returncode:
            raise ValueError(f"Not updated: {_on(top)} in {top} does not fast-forward to {commit[:12]}. Merge or reset it by "
                             "hand, or pick a version.")
    elif not _managed(top):
        raise ValueError(f"Not updated: {top} is your own checkout and is not on origin's default branch. Switch it "
                         "there to follow Latest, or pick a version.")
    branch = _on(top)
    moved = _verb("update", name, "--commit", commit, action=action) if head != commit else {"verb": "update", "name": name, "said": []}
    if isinstance(moved, tuple):
        return moved
    try:
        _attach(top, commit, action)
    except ValueError as refused:
        raise ValueError(f"{str(refused).rstrip('.')}.{_back(top, head, branch)}") from None
    return {**moved, "said": [*moved["said"], "following Latest"]}


def _back(top: str, head: str | None, branch: str) -> str:
    """Put a checkout that a refused Install or Update moved back at `head`, on `branch` when it was on one (sd:15862),
    and say which it is. Left where the refusal found it, its registered plugins load at the refused commit on the next
    restart, under a page that said nothing was installed."""
    if not head:
        return ""
    try:
        if (_head(top)[1], _on(top)) == (head, branch):
            return ""
        done = _git("checkout", "--no-overwrite-ignore", *(("-B", branch, head) if branch else ("--detach", head)), cwd=top, seconds=60)
        why = (done.stderr.strip().splitlines() or ["no reason given"])[-1] if done.returncode else ""
    except (OSError, subprocess.TimeoutExpired, ValueError) as error:  # ValueError: `_head`, over the same two
        why = type(error.__cause__ or error).__name__
    return f" {top} was not put back at {head[:12]}: {why}" if why else f" {top} is back at {head[:12]}."


#: What git's own log of HEAD says of a move `_add_at` makes: the branch ("-" for none) and commit to go back to, and the plugin.
MOVED = re.compile(r"sd install from (\S+) ([0-9a-f]{40}) for (.+)")


def _held(top: str) -> tuple[str, str] | None:
    """The commit and branch the clone was at before an Install that stopped between its move and `sd plugin add`
    (sd:15894), or None. Any later move writes a newer entry over it, a registered plugin means that Install ended, and a
    branch that has moved since holds commits `_back` would drop."""
    found = MOVED.fullmatch(_git("log", "-g", "-1", "--format=%gs", "HEAD", cwd=top).stdout.strip())
    if not found or found[3] in [_logged(e.get("root")) for e in _entries()]:
        return None
    branch, head = found[1].removeprefix("-"), found[2]
    tip = _git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", cwd=top).stdout.strip() if branch else head
    return (head, branch) if tip in (head, _head(top)[1]) else None


def _logged(root: object) -> str:
    """A plugin's folder as git's log spells it: git folds each run of spaces there into one."""
    return " ".join(str(Path(str(root)).resolve()).split())


def _add_at(name: str, top: str, commit: str, follow: bool = False):
    """Install a picked version from a repository the dashboard cloned: move the clone to `commit`, then register.

    A clone that holds registered plugins moves through `sd plugin update`, which validates each of them and rolls back;
    one that holds none is switched when it has no changed file: detached for a version, on origin's default branch for
    Latest (`follow`). A refused Install puts the clone back where it was (`_back`): the plugins registered from it moved with it.
    Each move names that place in git's log of HEAD, so a retry of an Install that stopped here goes back there too (`_held`)."""
    head, branch = _held(top) or (_head(top)[1], _on(top))
    action = f"sd install from {branch or '-'} {head} for {_logged(name)}"
    members = [e for e in _entries() if e.get("checkout") == top]
    if members:
        moved = _update_at(str(members[0]["root"]), commit, follow, action)
        if isinstance(moved, tuple):
            return moved
    else:
        if _git("status", "--porcelain", cwd=top).stdout.strip():
            raise ValueError(f"Not installed: {top} has changed files, so it was not moved to {commit[:12]}.")
        if follow:
            _attach(top, commit, action)
        else:
            done = _git("checkout", "--no-overwrite-ignore", "--detach", commit, cwd=top, seconds=60, action=action)
            if done.returncode:
                raise ValueError(f"Not installed: git did not move {top} to {commit[:12]}: {(done.stderr.strip().splitlines() or ['no reason given'])[-1]}")
    try:
        added = _verb("add", name)
    except ValueError as refused:
        raise ValueError(f"{str(refused).rstrip('.')}.{_back(top, head, branch)}") from None
    if not isinstance(added, tuple):  # past its bound the outcome is unknown, and the way back stays
        with contextlib.suppress(OSError, ValueError, subprocess.TimeoutExpired):  # installed, whatever the log then says
            now = str(_head(top)[1])
            _git("reflog", "write", "HEAD", now, now, "sd installed", cwd=top)
    return added


def _verb(verb: str, name: str, *more: str, action: str = ""):
    """`sd plugin <verb>` as a child process with its own bound: an update's git steps can hang, which `pack_call` leaves
    out (sd:15112). Nothing on stdin: `sd plugin remove` reads its question's answer there, and no answer is no.
    `action` is what git's log says of a checkout the verb moves (`_held`)."""
    import os

    env = {**os.environ, "GIT_REFLOG_ACTION": action} if action else None
    try:
        with VERB_LOCK:
            done = subprocess.run([sys.executable, str(pack_library().parent / "bin" / "sd"), "plugin", verb, name, *more],
                                  capture_output=True, text=True, timeout=VERB_SECONDS, check=False, stdin=subprocess.DEVNULL, env=env)
    except subprocess.TimeoutExpired:
        return 504, {"error": f"sd plugin {verb} ran past its {VERB_SECONDS:g} seconds, so whether {name} changed is "
                              "unknown; read it again", "unknown": True}
    if done.returncode:
        lines = done.stderr.strip().splitlines()
        said = [line.removeprefix("sd: ") for line in lines if line.startswith("sd: ")] + lines
        raise ValueError(f"sd plugin {verb} {name} refused: {said[0] if said else f'exit {done.returncode}'}")
    return {"verb": verb, "name": name, "said": done.stdout.strip().splitlines()[-20:]}


def request_restart(payload) -> object:
    """`POST /api/settings/restart {}` (sd:15418): stop the server for launchd to start again, once a plugin verb
    changed what is registered. 409 while nothing waits for it, when launchd would not start it again, or when the
    start check fails."""
    if payload:
        raise ValueError("Expected {}.")
    return lambda connection: _restart()


def _restart():
    import os
    import time

    from .v2 import plugins

    changes = pending(_entries())
    if not changes:
        return 409, {"error": "Nothing to restart for: the dashboard serves the plugins registered now."}
    if plugins.PROBE is None:
        return 409, {"error": "This dashboard did not start from its LaunchAgent, so nothing would start it again; "
                              "restart it where it runs."}
    # The changed build's start check first: a replacement that cannot start, as one ahead of the installed sd_db,
    # would exit and start again under launchd in a loop, so this one keeps serving and says why.
    reason = plugins.PROBE()
    if reason:
        return 409, {"error": f"The new start would fail, so this one keeps serving: {reason}"}
    plugins.RESTART_AFTER = time.monotonic() + plugins.RESTART_SECONDS
    return 202, {"restarting": True, "pid": os.getpid(), "changes": changes}


def _set(prefix: str, key: str, value: str, **shown: str | None):
    from sd_db import writes

    name = f"{prefix}.{key}"
    try:
        was, database = pack_call("sd_main_config", "replace_setting", name, value, **shown)
    except writes.SettingStale as stale:
        return 409, {"error": str(stale), "reload": True}
    except ValueError as error:
        raise ValueError(f"sd config set {name} refused: {error}") from None
    return {"key": key if prefix == "sd" else name, "value": value, "was": was or None, "database": database}


def _scalars() -> dict:
    """Every core single-value row the page edits, by key: `(description, pattern or None)`."""
    from sd_db.contribution_github import AUTOMATION_SETTINGS

    from .adversarial import DEEP, PATTERNS
    from .adversarial import SETTINGS as REVIEW
    from .now_screen import (
        ADVISORY_KEY,
        ADVISORY_TEXT,
        DISPLAY_ZONE_KEY,
        DISPLAY_ZONE_TEXT,
    )

    return {DISPLAY_ZONE_KEY: (DISPLAY_ZONE_TEXT, None), **{key: (text, PATTERNS[key]) for key, text in REVIEW.items()},
            ADVISORY_KEY: (ADVISORY_TEXT, "on"), **AUTOMATION_SETTINGS,
            **{key: (f"The deep review's {DEEP_NAMES.get(key.rsplit('.', 1)[1], key.rsplit('.', 1)[1])}: {wants}. Unset is {default}.", pattern)
               for key, (default, pattern, wants) in DEEP.items()}}


def core_keys() -> set[str]:
    """Every key the core's own rows hold: a page's setting may take none of them (`v2.plugins`, sd:13737).

    One is a row Settings does not list, saved by its own code: the shared upload link's hash."""
    from . import issues, setting_rows, upload_link

    return {*setting_rows.LISTS, *_scalars(), issues.CATEGORIES_SETTING, upload_link.KEY}


def _declared(lines: bool) -> dict:
    """The pages' own rows (`Page.settings`, sd:13737) by key: their lists, or their single values."""
    from . import v2

    return {key: entry for key, entry in v2.settings().items() if entry.lines is lines}


def _owner(key: str) -> dict:
    """`{"plugin": prefix}` for a row a plugin's page declares, which Settings shows on that plugin's view (sd:15772)."""
    from . import v2

    page = next((p for p in (*v2.registry.PAGES[len(v2.CORE):], *v2.registry.PARTS) if any(entry.key == key for entry in p.settings)), None)
    if page is None and (key in _github_keys() or OWNER_KEY.fullmatch(key)):
        # Stage 1 of GitHub as a plugin (operator 2026-12-24): these rows keep their core keys until the forge work
        # renames them, and sit on the plugin's view while it is installed.
        page = next((p for p in v2.registry.PAGES[len(v2.CORE):] if p.routes[0] == "/github"), None)
    return {"plugin": page.prefix} if page else {}


def _github_keys() -> set[str]:
    from sd_db.contribution_github import AUTOMATION_SETTINGS

    return set(AUTOMATION_SETTINGS)


def _list(key: str):
    """A core list's parser: text to problems."""
    from . import places, plugin_budget, reports_screen, usage_screen, v2

    return {"dashboard.rail_order": lambda text: v2.parse_rail_order(text)[1],
            "dashboard.realms": lambda text: places.parse_realms(text)[1],
            "dashboard.report_families": lambda text: reports_screen.parse_families(text)[1],
            # pack sd:9257, sd:9260: system's agent-meter reads these two.
            "dashboard.usage_providers": lambda text: usage_screen.parse_providers(text)[1],
            "dashboard.status_services": lambda text: usage_screen.parse_services(text)[1],
            "dashboard.plugin_budgets": lambda text: plugin_budget.parse(text)[1]}[key]


def rows(connection) -> dict:
    """The Dashboard section: each setting's row, or None with the reason the database did not answer."""
    from sd_db import writes
    from sd_db.contribution_github import AUTOMATION_SETTINGS
    from sd_db.errors import SdDbError

    from . import issues, setting_rows, v2
    from .adversarial import DEEP
    from .adversarial import SETTINGS as REVIEW
    from .now_screen import (
        ADVISORY_KEY,
        ADVISORY_TEXT,
        DISPLAY_ZONE_KEY,
        DISPLAY_ZONE_TEXT,
    )

    def scalar(key, text, held, pattern=None):
        value = held.get(key)
        return {"key": key, "value": value, "source": "database" if value else "unset", "description": text,
                "choices": pattern.split("|") if pattern and CHOICES.fullmatch(pattern) else None}

    out = {}
    singles = _declared(lines=False)
    try:
        held = writes.read_settings(connection, [*REVIEW, *DEEP, ADVISORY_KEY, DISPLAY_ZONE_KEY, *singles, *AUTOMATION_SETTINGS])
        lists = []
        for key, text in (*setting_rows.LISTS.items(), *((key, entry.text) for key, entry in _declared(lines=True).items())):
            origin, found = setting_rows.current(connection, key)
            lists.append({"key": key, "value": found, "lines": True,
                          "source": "database" if found is not None else "unset",
                          "problem": "", "digest": setting_rows.digest(origin, found),
                          "description": text, "choices": None, **_owner(key)})
        if "Tickets" in v2.SECTIONS and v2.part("Jira"):  # groups of Jira issues on Tickets (sd:16363, sd:16365): one off, not listed, and the names stay
            lists.append({**issues.settings_row(connection), "plugin": "issues"})
    except (SdDbError, sqlite3.Error, LookupError) as failed:
        out.update(dashboard=None, dashboard_reason=f"the workflow database did not answer: {failed}")
    else:
        known = _scalars()
        out.update(dashboard=lists + [scalar(DISPLAY_ZONE_KEY, DISPLAY_ZONE_TEXT, held), scalar(ADVISORY_KEY, ADVISORY_TEXT, held)]
                   + [{**scalar(key, entry.text, held, entry.pattern), **_owner(key)} for key, entry in singles.items()]
                   + [{**scalar(key, text, held), **_owner(key)} for key, (text, _) in AUTOMATION_SETTINGS.items()] + [scalar(key, text, held) for key, text in REVIEW.items()]
                   + [scalar(key, known[key][0], held, known[key][1]) for key in DEEP] + owner_rows(connection),
                   dashboard_reason="")
    return out


#: An owner's policy preset row (sd:11412): what `sd db repo declare owner:LOGIN policy JSON` writes.
OWNER_KEY = re.compile(r"policy\.owner\.[a-z][a-z0-9_]*")
OWNER_TEXT = ("The policy preset of GitHub owner {owner}: a JSON object of commit_convention, under each of its "
              "repositories' own policy. `sd db repo declare owner:LOGIN policy JSON` writes it too.")


def owner_rows(connection) -> list[dict]:
    """Each owner preset row the database holds, as an editable Dashboard field, by key (sd:11412)."""
    from sd_db import writes

    keys = writes.setting_keys(connection, "policy.owner.")

    held = writes.read_settings(connection, [key for key in keys if OWNER_KEY.fullmatch(key)])
    return [{"key": key, "value": value, "source": "database", "choices": None, **_owner(key),
             "description": OWNER_TEXT.format(owner=key.removeprefix("policy.owner."))}
            for key, value in held.items() if value is not None]


def owner_problem(key: str, value: str) -> str:
    """Why `value` is no preset the policy reader reads, or "" (`sd_repo_policy.preset_problems`)."""
    from . import pack_module

    try:
        preset = json.loads(value)
    except (ValueError, RecursionError) as error:
        return f"it is not JSON: {error}"
    policy = pack_module("sd_lib").sibling("sd_repo_policy", "sd_repo_policy.py")
    return "; ".join(policy.preset_problems(key, preset))


def display_zone_problem(value: str) -> str:
    """Why `value` is no zone the page can show times in, or "" (sd:11406)."""
    from zoneinfo import ZoneInfo

    try:
        ZoneInfo(value)
    except (ValueError, KeyError, OSError):  # ZoneInfoNotFoundError is a KeyError
        return "it names no IANA time zone, such as Europe/Lisbon"
    return ""


def request_row(payload) -> object:
    """`POST /api/settings/row {key, value, before}`: one setting row, `before` the value shown; an empty value unsets."""
    from .now_screen import DISPLAY_ZONE_KEY

    own = _declared(lines=False)
    known = {**_scalars(), **{key: (entry.text, entry.pattern) for key, entry in own.items()}}
    key, value, before = payload.get("key"), payload.get("value"), payload.get("before")
    if isinstance(key, str) and OWNER_KEY.fullmatch(key) and set(payload) == {"key", "value", "before"} \
            and isinstance(value, str) and (before is None or isinstance(before, str)):
        value = value.strip() or None
        if value is not None and owner_problem(key, value):
            raise ValueError(f"{key} does not take that preset: {owner_problem(key, value)}.")
        return lambda connection: _set_row(connection, key, value, before)
    if (set(payload) != {"key", "value", "before"} or key not in known or not isinstance(value, str)
            or not (before is None or isinstance(before, str))):
        raise ValueError(f"Expected {{key, value, before}}, the key one of {', '.join(known)}.")
    value, pattern = value.strip() or None, known[key][1]
    if value is not None and pattern and not re.fullmatch(pattern, value):
        raise ValueError(f"{key} does not take {value!r}: {known[key][0]}")
    if value is not None and key == DISPLAY_ZONE_KEY and display_zone_problem(value):
        raise ValueError(f"{key} does not take {value!r}: {display_zone_problem(value)}.")
    parse = own[key].problems if key in own else None
    problems = parse(value) if value is not None and parse is not None else []
    if problems:
        raise ValueError(f"{key} does not take {value!r}: {'; '.join(problems)}.")
    return lambda connection: _set_row(connection, key, value, before)


def _set_row(connection, key: str, value: str | None, before: str | None):
    from sd_db import writes

    try:
        was = writes.set_setting(connection, key, value, before=before)
    except writes.SettingStale as stale:
        return 409, {"error": str(stale), "reload": True}
    return {"key": key, "value": value, "was": was}


def request_list(payload) -> object:
    """`POST /api/settings/list {key, text, before}`: one dashboard list's row, or `ValueError` (400)."""
    from sd_db import writes

    from . import issues, setting_rows, v2

    if set(payload) == {"key", "text", "before"} and payload["key"] == issues.CATEGORIES_SETTING and "Tickets" in v2.SECTIONS and v2.part("Jira"):
        return issues.save_lines(payload)
    own = _declared(lines=True)
    known = (*setting_rows.LISTS, *own)
    if (set(payload) != {"key", "text", "before"} or payload["key"] not in known
            or not isinstance(payload["text"], str) or not isinstance(payload["before"], str)):
        raise ValueError(f"Expected {{key, text, before}}, the key one of {', '.join(known)}.")
    key, text = payload["key"], payload["text"].strip()
    parse = own[key].problems if key in own else _list(key)
    problems = parse(text) if text and parse is not None else []
    if problems:
        raise ValueError(f"{key} was not saved: {'; '.join(problems)}.")
    if len(text) > writes.SETTING_VALUE_LENGTH:
        raise ValueError(f"{key} was not saved: it is over {writes.SETTING_VALUE_LENGTH} characters.")

    def write(connection):
        try:
            origin, shown = setting_rows.current(connection, key)
        except LookupError as unread:
            return 503, {"error": f"{key} not read: {unread}; nothing was saved"}
        if setting_rows.digest(origin, shown) != payload["before"]:
            return 409, {"error": f"{key} changed since this page read it; nothing was saved. Read it again.", "reload": True}
        try:
            was = writes.set_setting(connection, key, text or None, before=shown if origin == "database" else None)
        except writes.SettingStale:
            return 409, {"error": f"{key} changed since this page read it; nothing was saved. Read it again.", "reload": True}
        return {"key": key, "value": text or None, "was": was, "digest": setting_rows.digest("database", text or None)}

    return write
