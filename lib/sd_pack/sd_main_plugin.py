"""`sd plugin`: the registry, add, list, lock, update and remove (pack sd:11310)."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import functools
import hashlib
import importlib
import json
import os
import pathlib
import queue
import shlex
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from types import ModuleType

import sd_lib
from sd_main_base import (
    CORE_SETTINGS,
    LOCK_NAME,
    MANIFEST_NAME,
    PREFIX_PATTERN,
    RESERVED_PREFIXES,
    Refusal,
    UsageError,
)
from sd_main_manifest import (
    read_manifest,
    validate_channels,
    validate_config,
    validate_description,
    validate_interface,
    validate_issues,
    validate_kinds,
    validate_manifest_keys,
    validate_name,
    validate_pages,
    validate_payload,
    validate_prefix,
    validate_store,
    validate_vendor,
    validate_workflow,
)


def installed_roots(config: dict[str, object]) -> list[str]:
    """The stored list, `plugins`: what `add` and `dropped` write back. A config without plugins simply lacks it."""

    plugins = config.get("plugins")
    if plugins is None:
        return []
    if not isinstance(plugins, list) or not all(isinstance(p, str) for p in plugins):
        raise Refusal("machine config `plugins` is not a list of paths")
    return [str(p) for p in plugins]


#: The machine config's list of built-in prefixes that are off here (sd:16113). A missing one names nothing, so every
#: built-in is on; a name this pack ships no folder for is ignored and kept.
OFF_KEY = "plugins_off"


def turned_off(config: dict[str, object]) -> list[str]:
    off = config.get(OFF_KEY)
    if off is None:
        return []
    if not isinstance(off, list) or not all(isinstance(p, str) for p in off):
        raise Refusal(f"machine config `{OFF_KEY}` is not a list of names")
    return [str(p) for p in off]


def shipped() -> dict[str, str]:
    """Prefix -> root of each built-in plugin: a folder of this checkout's own `plugins/`, on or off."""

    top = pathlib.Path(__file__).resolve().parents[2] / "plugins"
    return {path.parent.name: str(path.parent) for path in sorted(top.glob(f"*/{MANIFEST_NAME}"))}


def registry(config: dict[str, object]) -> list[str]:
    """The plugin roots that are on: the installed ones, then each built-in this machine has not turned off.

    In that order an installed plugin that holds a built-in's prefix keeps it, in `scan` and in `described`. The off
    list alone decides for a built-in, a stored root that is one's folder included."""

    ours, off = shipped(), turned_off(config)
    return [*(root for root in installed_roots(config) if root not in ours.values()),
            *(root for prefix, root in ours.items() if prefix not in off)]


def is_off(prefix: str) -> bool:
    """Whether this machine turned the built-in `prefix` off."""

    return prefix in turned_off(sd_lib.machine_config())


def refuse_off(prefix: str, name: str) -> None:
    """Refuse a verb of the built-in `prefix`, which people call `name`, while it is off here; before it writes."""

    if is_off(prefix):
        raise UsageError(f"{name} is off on this machine, so nothing was written: turn it on in Settings, Plugins")


#: Root -> the prefix it registered with: the settings a remove may delete are that prefix's, not the
#: one its manifest names now (lane review of sd:12211). `add` writes it, `remove` drops it.
PREFIXES_KEY = "plugin_prefixes"


#: Prefix -> key -> the registered root that wrote that `config.<prefix>` key, or "" for an unowned one: a key
#: `add` found, or one a removed root left (lane review of sd:12211). A key no entry names was written while
#: the prefix's current registration held it: `add` names every key it finds, so a key outlives no
#: registration unnamed. `remove` deletes only the keys its own root wrote since its `add`, and a removed
#: root owns nothing (`disown`): a path is all the record knows of a plugin (sd:13217).
OWNERS_KEY = "plugin_setting_owners"


def setting_owners(config: dict[str, object], prefix: str) -> dict[str, str]:
    """`prefix`'s entry under OWNERS_KEY; a value that is not a string names no owner."""
    held = config.get(OWNERS_KEY)
    mine = held.get(prefix) if isinstance(held, dict) else None
    return {str(k): v for k, v in mine.items() if isinstance(v, str)} if isinstance(mine, dict) else {}


def set_owners(config: dict[str, object], prefix: str, owners: dict[str, str]) -> None:
    """Replace `prefix`'s entry under OWNERS_KEY, dropping an emptied one and an emptied map."""
    held = config.get(OWNERS_KEY)
    rest = {k: v for k, v in held.items() if k != prefix} if isinstance(held, dict) else {}
    if owners:
        rest[prefix] = dict(sorted(owners.items()))
    if rest:
        config[OWNERS_KEY] = rest
    else:
        config.pop(OWNERS_KEY, None)


def disown(config: dict[str, object], root: str) -> None:
    """Every OWNERS_KEY entry that names `root` becomes unowned, under each prefix: a root that is not
    registered owns nothing. The same plugin added there again and another plugin at its path read alike,
    so neither's remove deletes a key an earlier registration left; `sd config unset` does (sd:13217)."""
    held = config.get(OWNERS_KEY)
    for prefix in sorted(held) if isinstance(held, dict) else ():
        owners = setting_owners(config, prefix)
        if root in owners.values():
            set_owners(config, prefix, {k: "" if v == root else v for k, v in owners.items()})


def recorded_prefixes(config: dict[str, object]) -> dict[str, str]:
    """Each registered root's prefix at `add`; a value that is not a string names none."""
    held = config.get(PREFIXES_KEY)
    return {str(k): v for k, v in held.items() if isinstance(v, str)} if isinstance(held, dict) else {}


#: How long a scan waits for a plugin root to answer on a quiet machine (sd:2540).
ROOT_READ_SECONDS = 5.0


def root_read_seconds() -> float:
    """ROOT_READ_SECONDS stretched by the one-minute load per core, at most 3x.

    A gate at load 3 per core read a local manifest past 5 s and skipped it:
    a starved process is not a hung mount (pack sd:6798). An unreadable load
    reads as quiet.
    """

    try:
        load = os.getloadavg()[0] / (os.cpu_count() or 1)
    except OSError:
        load = 1.0
    return ROOT_READ_SECONDS * min(3.0, max(1.0, load))


#: Root -> the reads its one live thread has yet to make, each with the time its caller stops waiting.
_ROOT_READS: dict[str, list[tuple[float, Callable[[], None]]]] = {}
_ROOT_READS_LOCK = threading.Lock()


def _read_in_turn(root: str, deadline: float, read: Callable[[], None]) -> None:
    """Run `read`, which must not raise, on `root`'s one daemon thread, unless `deadline` passes first (sd:15541).

    The dashboard calls `scan` and `described` in its own process, so a thread per call left one more blocked on a
    stalled root each time. A read waits its turn instead of sharing the answer of one begun before it was asked
    for, which could be older than the caller's own write. A thread whose open() never returns holds its root
    unanswered until the process ends.
    """
    with _ROOT_READS_LOCK:
        waiting = _ROOT_READS.get(root)
        if waiting is None:
            # The thread takes the lock first, so it finds the read below; a start that fails leaves no entry.
            threading.Thread(target=_serve_root, args=(root,), daemon=True, name=f"sd plugin root {root}").start()
            waiting = _ROOT_READS[root] = []
        now = time.monotonic()
        waiting[:] = [*(held for held in waiting if held[0] > now), (deadline, read)]


def _serve_root(root: str) -> None:
    while True:
        with _ROOT_READS_LOCK:
            waiting = _ROOT_READS[root]
            if not waiting:
                del _ROOT_READS[root]
                return
            deadline, read = waiting.pop(0)
        if time.monotonic() < deadline:
            read()


def scan(roots: list[str], wanted: str | None = None, *,
         complete: bool = False) -> dict[str, tuple[pathlib.Path, dict[str, object]]]:
    """Prefix -> (manifest path, manifest), for every root that answered in time.

    A prefix lives in its manifest, not in the root's path, so no lookup knows
    the owning root before it reads. On 2026-10-01 one root on an external
    volume waited on an open() under launchd for 16 hours, and every
    `sd config get` for any plugin prefix waited behind it (sd:2537). So each
    root reads in its own daemon thread (`_read_in_turn`): a lookup for `wanted` returns once its
    owner answers, and a root still silent after ROOT_READ_SECONDS is skipped
    with a warning. A daemon thread does not hold the process open at exit.
    A root without a readable manifest is skipped too: it must not stop an
    unrelated registration, and `list` reports it.

    Two roots can still carry one prefix: a manifest edited after
    registration, or a registration from before `registered` refused a
    silent root. The earlier registry entry owns it then, never the root
    that answers first, so a store write lands in the same plugin every
    time. A lookup for `wanted` returns once every root listed before its
    owner has answered or timed out. When one of those earlier roots timed
    out, it may be the owner, so the prefix refuses as ambiguous instead of
    passing to the later root: the same manifests must never route to two
    plugins across runs.
    """

    answers: queue.Queue[tuple[str, pathlib.Path, dict[str, object] | None]] = queue.Queue()

    def read_plugin_root(root: str) -> None:
        path, manifest = pathlib.Path(root) / MANIFEST_NAME, None
        try:
            manifest = read_manifest(path)
        except Refusal:
            pass
        except Exception as error:  # noqa: BLE001 - the thread serves the next read too
            print(f"warning: plugin root {root}: its {MANIFEST_NAME} does not read: {error!r}", file=sys.stderr)
        answers.put((root, path, manifest))

    order = list(dict.fromkeys(roots))
    pending = list(order)
    bound = root_read_seconds()
    deadline = time.monotonic() + bound
    for root in pending:
        _read_in_turn(root, deadline, functools.partial(read_plugin_root, root))
    answered: dict[str, tuple[pathlib.Path, dict[str, object]]] = {}

    def owner_in_registry_order() -> dict[str, tuple[pathlib.Path, dict[str, object]]] | None:
        for root in order:
            if root in pending:
                return None
            if root in answered and answered[root][1].get("prefix") == wanted:
                return {wanted: answered[root]} if wanted is not None else None
        return None

    while pending:
        if wanted is not None and (owner := owner_in_registry_order()) is not None:
            return owner
        try:
            root, path, manifest = answers.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            break
        pending.remove(root)
        if manifest is not None:
            answered[root] = (path, manifest)
    if pending and complete:
        raise Refusal(f"plugin root(s) {', '.join(pending)} did not answer within {bound:.2g}s, "
                      f"so no prefix can be shown unclaimed; make each readable or remove it from the "
                      f"machine config, then run this again")
    for root in pending:
        print(f"warning: skipped plugin root {root}: its {MANIFEST_NAME} did not answer within "
              f"{bound:.2g}s", file=sys.stderr)
    found: dict[str, tuple[pathlib.Path, dict[str, object]]] = {}
    silent: list[str] = []
    for root in order:
        if root in pending:
            silent.append(root)
        elif root in answered and isinstance(prefix := answered[root][1].get("prefix"), str) and prefix:
            if prefix in found:
                continue
            if silent and wanted in (None, prefix):
                raise Refusal(f"prefix {prefix!r} is ambiguous: plugin root(s) {', '.join(silent)}, "
                              f"registered before {root}, did not answer within {bound:.2g}s "
                              f"and may own it; make each readable or remove it from the machine "
                              f"config, then run this again")
            found[prefix] = answered[root]
    return found


def registered(roots: list[str]) -> dict[str, pathlib.Path]:
    """Prefix -> manifest path, for every root whose manifest still reads; see `scan`.

    Registration asks this to keep prefixes unique, so a root that does not
    answer refuses instead of being skipped: a silent root may own the very
    prefix being registered, and a second owner would be shadowed by the
    earlier registry entry on every lookup. A lookup may skip a stalled
    root; a uniqueness check may not.
    """

    return {prefix: path for prefix, (path, _) in scan(roots, complete=True).items()}


def module(prefix: str, name: str) -> ModuleType:
    """`name` from the `lib/` of the plugin registered as `prefix` (sd:15130), for core code that calls a plugin's engine.

    The folder goes on `sys.path` after core's, so its modules import each other and core by name. Found by prefix, never
    by searching every plugin, so one plugin cannot answer for another's module. One already loaded answers without a
    second look at the registry, so a long-lived server reads no manifest per request. `ImportError` says what is missing.
    """
    if name in sys.modules:
        return importlib.import_module(name)  # waits while another thread is still loading it
    try:
        found = scan(registry(sd_lib.machine_config()), prefix)
    except (sd_lib.ConfigError, Refusal) as error:
        raise ImportError(f"{name} ships with the {prefix} plugin, which cannot be looked up: {error}") from error
    if prefix not in found:
        raise ImportError(f"{name} ships with the {prefix} plugin, which is not registered here (sd plugin add)")
    library = found[prefix][0].parent / "lib"
    if not (library / f"{name}.py").is_file() and not (library / name / "__init__.py").is_file():
        raise ImportError(f"{name} ships with the {prefix} plugin, but the {prefix} plugin at "
                          f"{library.parent} ships no lib/{name}.py")
    if str(library) not in sys.path:
        sys.path.append(str(library))
    return importlib.import_module(name)


@contextlib.contextmanager
def config_lock(path: pathlib.Path | None = None) -> Iterator[None]:
    """Hold the machine config from its read to `write_config` (sd:15418): `flock` on its folder, as each write
    replaces the file. Hold it for no question and no read of a plugin's files without a time limit: the next one waits.
    `path` is the config of another home than this process's, as the installer's `--home` names.
    """

    folder = (path or sd_lib.machine_config_path()).parent
    folder.mkdir(parents=True, exist_ok=True)
    handle = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)


def write_config(config: dict[str, object], path: pathlib.Path) -> None:
    """Replace `path` atomically, keeping every key this command did not touch.

    The machine config predates this command and holds settings nothing here
    understands. It is read, modified in place and written whole, so an
    unrelated key survives a registration; a rename-into-place means a failed
    write leaves the old file rather than half of a new one.
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    # The thread too: the dashboard writes settings from its request threads (sd:15112).
    scratch = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    scratch.write_text(json.dumps(config, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    scratch.replace(path)


def named_manifest(path: str, does: str) -> pathlib.Path:
    """The manifest of the plugin folder, or of its own manifest file, that `path` names; `does` says what the verb
    does to that folder."""
    root = pathlib.Path(path).expanduser().resolve()
    if root.is_file() and root.name != MANIFEST_NAME:
        # sd:15862: the folder is what the verb takes, and every later read takes that folder's own manifest, not this file.
        raise Refusal(f"{root} is not a plugin folder or its {MANIFEST_NAME}: {does} {root.parent}, "
                      f"and every later read takes {root.parent / MANIFEST_NAME}")
    return root / MANIFEST_NAME if root.is_dir() else root


def refuse_foreign_built_in(root: pathlib.Path) -> None:
    """Refuse another pack checkout's built-in (sd:16113): installed, it would hold the prefix and serve that
    checkout's code in place of this pack's own. A machine may run `sd` from a tree that is not the reader's clone."""

    ours = shipped()
    if str(root) not in ours.values() and root.parent.name == "plugins" and (
            root.parents[1] / "lib" / "sd_pack" / "sd_main_plugin.py").is_file():
        own = f"turn on this pack's own with `sd plugin add {root.name}`" if root.name in ours else "update this pack to get it"
        raise Refusal(f"{root} is another pack checkout's built-in: {own}")


def add(args: argparse.Namespace) -> int:
    # A built-in goes by its name, as in `remove`: its folder is the running pack's, wherever that is.
    manifest_path = named_manifest(shipped().get(args.path, args.path), "`add` registers")
    manifest = read_manifest(manifest_path)
    refuse_foreign_built_in(manifest_path.parent)

    plugin_root = str(manifest_path.parent)
    warning = validate_interface(manifest)
    validate_manifest_keys(manifest)
    validate_prefix(manifest, known={})
    validate_description(manifest)
    validate_name(manifest)
    validate_channels(manifest)
    validate_pages(manifest, manifest_path.parent)
    kinds = validate_kinds(manifest, manifest_path.parent)
    validate_config(manifest)
    validate_issues(manifest)
    validate_vendor(manifest, manifest_path.parent)
    validate_payload(manifest, manifest_path.parent)
    store = validate_store(manifest, kinds, registering=True)
    validate_workflow(manifest, kinds, store)

    with config_lock():
        config_path = sd_lib.machine_config_path()
        config = sd_lib.machine_config(config_path)
        roots = registry(config)
        if plugin_root in shipped().values():
            return restore_built_in(config, manifest, plugin_root)
        if plugin_root in roots:
            raise Refusal(f"{plugin_root} is already registered")
        prefix = validate_prefix(manifest, known=registered(roots))
        config["plugins"] = sorted({*installed_roots(config), plugin_root})
        config[PREFIXES_KEY] = {**recorded_prefixes(config), plugin_root: prefix}
        # A key already filed under the prefix was written by an earlier registration: this one does not own it,
        # and a record that names this root is an earlier registration's too, as the root was not registered.
        disown(config, plugin_root)
        owners = setting_owners(config, prefix)
        set_owners(config, prefix, {**{k: "" for k in settings(config, prefix)}, **owners})
        write_config(config, config_path)
    print(f"registered {prefix} from {plugin_root}")
    if warning:
        print(f"warning: {prefix}: {warning}", file=sys.stderr)
    return 0


def restore_built_in(config: dict[str, object], manifest: dict[str, object], root: str) -> int:
    """`add` for a built-in, under its `config_lock`: the prefix leaves the off list, unless an installed plugin holds it."""

    prefix = validate_prefix(manifest, known=registered([r for r in installed_roots(config) if r != root]))
    off = turned_off(config)
    if prefix not in off:
        raise Refusal(f"{prefix} is on already")
    set_off(config, {*off} - {prefix})
    print(f"turned on {prefix}")
    return 0


def set_off(config: dict[str, object], names: set[str]) -> None:
    """Write the off list, under the caller's `config_lock`; an emptied one goes, as a missing one says the same."""

    config[OFF_KEY] = sorted(names)
    if not names:
        del config[OFF_KEY]
    write_config(config, sd_lib.machine_config_path())


def _dashboard_block(manifest: dict[str, object], root: str) -> dict[str, object]:
    """The dashboard's part of `describe`: `pages`, or `dashboardError` when the block does not read."""

    try:
        pages = validate_pages(manifest, pathlib.Path(root))
    except Refusal as refusal:
        # Reported rather than dropped: a manifest whose dashboard block has
        # gone bad since registration is a tab that stopped appearing, and the
        # loader turns this into a visible row.
        # The rest of the manifest is still read: kinds, rules and settings are not the dashboard's (lead
        # review of sd:12211).
        return {"dashboardError": str(refusal)}
    return {} if pages is None else {"pages": str(pages)}


def _interface_block(manifest: dict[str, object]) -> dict[str, object]:
    """The interface's part of `describe`: the version used, and why the pack warns or refuses (sd:15848).

    `interfaceError` is not `manifestError`: that one refuses every plugin's kinds and the installer, and a version
    mismatch is no unreadable manifest. Only this plugin's pages stop."""

    version = manifest.get("interface", 1)
    try:
        warning = validate_interface(manifest)
    except Refusal as refusal:
        return {"interfaceError": str(refusal), **({"interface": version} if type(version) is int else {})}
    return {"interface": version, **({"interfaceWarning": warning} if warning else {})}


def describe(root: str) -> dict[str, object]:
    """One registered root, read from its manifest now rather than recalled."""

    # A built-in has no checkout of its own to name: its commit is the pack's (sd:16113).
    where: dict[str, object] = {"builtin": True} if root in shipped().values() else (
        checkout_of(pathlib.Path(root)) if pathlib.Path(root).is_dir() else {})
    try:
        manifest = read_manifest(pathlib.Path(root) / MANIFEST_NAME)
    except Refusal as refusal:
        return {"root": root, "readable": False, "why": str(refusal), **where}
    entry: dict[str, object] = {"root": root, "readable": True, **where}
    prefix = manifest.get("prefix")
    if isinstance(prefix, str):
        entry["prefix"] = prefix
    entry.update(_interface_block(manifest))
    # A newer interface may add a key or change the pages block. Its pages do not load here, and either refusal would
    # refuse every plugin's kinds, or the installer, for a version mismatch (sd:15848).
    served = "interfaceError" not in entry
    if served:
        entry.update(_dashboard_block(manifest, root))
    try:
        # A prefix edited since `add` to a reserved one would hold the backbone's settings (review of build/sd-3953).
        validate_prefix(manifest, known={})
        kinds = validate_kinds(manifest, pathlib.Path(root))
        settings = validate_config(manifest)
        issues = validate_issues(manifest)
        vendor = validate_vendor(manifest, pathlib.Path(root))
        store = validate_store(manifest, kinds)
        workflow = validate_workflow(manifest, kinds, store)
    except Refusal as refusal:
        # Same treatment as `dashboardError` and for the same reason: a
        # manifest that has gone bad since registration is a store that
        # stopped working, and `list` is where somebody finds out.
        entry["manifestError"] = str(refusal)
        return entry
    if kinds:
        entry["kinds"] = sorted(kinds)
        # Each kind as `validate_kind` checked it: what `sd_db.records.rules_for` reads (sd:3975).
        entry["rules"] = kinds
    if settings:
        entry["config"] = sorted(settings)
    if issues:
        entry["issues"] = issues
    if vendor:
        entry["vendor"] = sorted(vendor)
    if store is not None:
        entry["store"] = store
    if workflow:
        entry["workflow"] = workflow
    try:
        # A misspelled `skills` reads as one left out, and `sd_install.py --user` would prune its files: it
        # refuses on `manifestError`. Last, so the kinds and settings above are still listed.
        if served:
            validate_manifest_keys(manifest)
        entry["description"] = validate_description(manifest)  # None lists as No description (sd:15418)
        if (name := validate_name(manifest)) is not None:
            entry["name"] = name  # what Settings calls the plugin, in place of its prefix (sd:15772)
        if channels := validate_channels(manifest):
            entry["channels"] = channels  # how it delivers a message to the operator (sd_notify)
        # What `sd_install.py --user` copies into ~/.claude (sd:15129).
        entry.update(validate_payload(manifest, pathlib.Path(root)))
    except Refusal as refusal:
        entry["manifestError"] = str(refusal)
    return entry


def described(roots: list[str]) -> list[dict[str, object]]:
    """`describe` for every root, each on its own daemon thread, as `scan` reads (sd:2555).

    A root still silent after ROOT_READ_SECONDS is listed unreadable, with a
    warning, instead of holding the whole list behind one stalled open().
    A built-in is left out while an installed plugin holds its prefix (sd:16113).
    """

    answers: queue.Queue[tuple[int, dict[str, object] | BaseException]] = queue.Queue()

    def describe_root(index: int, root: str) -> None:
        try:
            answers.put((index, describe(root)))
        except BaseException as error:  # noqa: BLE001 - raised again on the caller's thread
            answers.put((index, error))

    bound = root_read_seconds()
    deadline = time.monotonic() + bound
    for index, root in enumerate(roots):
        _read_in_turn(root, deadline, functools.partial(describe_root, index, root))
    entries: dict[int, dict[str, object]] = {}
    while len(entries) < len(roots):
        try:
            index, entry = answers.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            break
        if isinstance(entry, BaseException):
            raise entry
        entries[index] = entry
    silent = f"its {MANIFEST_NAME} did not answer within {bound:.2g}s"
    for index, root in enumerate(roots):
        if index not in entries:
            print(f"warning: skipped plugin root {root}: {silent}", file=sys.stderr)
            entries[index] = {"root": root, "readable": False, "why": silent}
    held = {entry["prefix"] for entry in entries.values() if entry.get("prefix") and not entry.get("builtin")}
    return [entry for _, entry in sorted(entries.items()) if not (entry.get("builtin") and entry.get("prefix") in held)]


def plugin_api(args: argparse.Namespace) -> int:
    """`sd plugin api PATH` (sd:14782): one plugin page's GET, printed as JSON, without a browser session; hub only.

    The dashboard refuses `/api/<prefix>/...` without a session, so a session could not verify a page's rows. This
    loads the registered plugins' pages and runs the read on a read-only connection; exit 1 unless it answers 200.
    """
    import datetime
    import importlib

    import sd_handoff_rows

    sd_db = sd_handoff_rows.library()
    from sd_db.database import refuse_hub_only
    from sd_db.remote import HubOnly

    dashboard = str(pathlib.Path(__file__).resolve().parents[2] / "dashboard")
    sys.path.insert(0, dashboard)
    connection = sd_handoff_rows.connect(sd_db, write=False)
    try:
        refuse_hub_only(connection, "sd plugin api")
        # By name, as `sd_operations` loads the dashboard: it is not on bin/'s lint path.
        pages = importlib.import_module("sd_dashboard.v2.plugins")
        pages.install(described(registry(sd_lib.machine_config())))
        now = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        status, document = pages.read(connection, args.path, now=now)
    except (HubOnly, ValueError, sd_db.SdDbError) as error:
        raise Refusal(str(error)) from error
    finally:
        connection.close()
        sys.path.remove(dashboard)
    print(json.dumps(document, ensure_ascii=False))
    if status != 200:
        print(f"sd: {args.path} answered {status}", file=sys.stderr)
        return 1
    return 0


def plugin_list(args: argparse.Namespace) -> int:
    entries = described(registry(sd_lib.machine_config()))
    if args.json:
        json.dump(entries, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return 0
    if not entries:
        print("no plugins registered")
        return 0
    for entry in entries:
        mark = "  built-in" if entry.get("builtin") else ""
        if not entry["readable"]:
            print(f"?  {entry['root']}{mark}  UNREADABLE: {entry['why']}")
            continue
        if entry.get("dashboardError"):
            suffix = f"  dashboard: {entry['dashboardError']}"
        elif entry.get("pages"):
            suffix = f"  pages: {entry['pages']}"
        else:
            suffix = ""
        if entry.get("head"):
            suffix += f"  head: {str(entry['head'])[:12]}"
        if said := entry.get("interfaceError") or entry.get("interfaceWarning"):
            suffix += f"  interface: {said}"
        if entry.get("manifestError"):
            suffix += f"  manifest: {entry['manifestError']}"
        for key in ("kinds", "config", "vendor"):
            declared = entry.get(key)
            if isinstance(declared, list) and declared:
                suffix += f"  {key}: {', '.join(str(n) for n in declared)}"
        if entry.get("issues"):
            suffix += f"  issues: {entry['issues']}"
        store = entry.get("store")
        if isinstance(store, dict):
            suffix += f"  store: {store['driver']}"
        workflow = entry.get("workflow")
        if isinstance(workflow, dict):
            suffix += f"  workflow: {', '.join(sorted(workflow))}"
        print(f"{entry.get('prefix', '?')}  {entry['root']}{mark}{suffix}")
        print(f"    {entry.get('description') or 'No description'}")
    return 0


def digest(path: pathlib.Path) -> str:
    """A content hash of one file, or of a tree, that does not depend on where.

    A directory is hashed from its POSIX-relative paths in sorted order plus
    each file's bytes, so the same content pins to the same value on a
    different machine and under a different checkout name. Path and content are
    separated by a NUL and each entry framed by its length, so `a/bc` + `d`
    cannot hash as `a/b` + `cd`.

    A symlink inside a vendored tree refuses. Following it would pin content
    from outside the checkout under a name that claims to be inside it, and
    hashing the link text instead would pin a string rather than the content
    the lock exists to fix.
    """

    sha = hashlib.sha256()
    if path.is_file() and not path.is_symlink():
        sha.update(path.read_bytes())
        return f"sha256:{sha.hexdigest()}"
    if not path.is_dir():
        raise Refusal(f"{path} is neither a regular file nor a directory")
    for child in sorted(path.rglob("*"), key=lambda p: p.relative_to(path).as_posix()):
        if child.is_symlink():
            raise Refusal(f"{child} is a symlink; a vendored tree must hold real files")
        if child.is_dir():
            continue
        if not child.is_file():
            raise Refusal(f"{child} is not a regular file")
        name = child.relative_to(path).as_posix().encode("utf-8")
        body = child.read_bytes()
        sha.update(str(len(name)).encode("ascii") + b"\0" + name)
        sha.update(str(len(body)).encode("ascii") + b"\0" + body)
    return f"sha256:{sha.hexdigest()}"


def compute_lock(manifest_path: pathlib.Path) -> dict[str, object]:
    """What `sd-plugin.lock` should say about the plugin at `manifest_path`.

    The manifest is hashed as **bytes on disk** rather than as re-serialised
    JSON. A lock over the parsed object would go on matching after a key was
    reordered or a comment-shaped whitespace change landed, which is a diff a
    reviewer sees and the lock does not -- and the point of pinning the
    manifest is that the two agree.
    """

    manifest = read_manifest(manifest_path)
    root = manifest_path.parent
    vendor = validate_vendor(manifest, root)
    interface = manifest.get("interface")
    return {
        "interface": interface if isinstance(interface, int) else None,
        "manifest": digest(manifest_path),
        "vendor": {
            name: {**entry, "hash": digest(root / entry["path"])}
            for name, entry in sorted(vendor.items())
        },
    }


def plugin_lock(args: argparse.Namespace) -> int:
    """Write `sd-plugin.lock`, or report how the checkout has drifted from it.

    `--check` is the half with a consumer: it is what a plugin's own CI runs to
    assert that neither its manifest nor its vendored content moved without the
    lock moving with them. Writing is the maintainer's act and needs no
    ceremony beyond doing it.
    """

    manifest_path = named_manifest(args.path, "`lock` pins")
    computed = compute_lock(manifest_path)
    lock_path = manifest_path.parent / LOCK_NAME

    if not args.check:
        lock_path.write_text(json.dumps(computed, indent=2, sort_keys=True) + "\n",
                             encoding="utf-8")
        print(f"locked {manifest_path.parent}")
        return 0
    check_lock(manifest_path, computed)
    print(f"{manifest_path.parent} matches its {LOCK_NAME}")
    return 0


def check_lock(manifest_path: pathlib.Path, computed: dict[str, object] | None = None) -> None:
    """Refuse when the checkout has drifted from its `sd-plugin.lock`, naming what moved."""

    computed = compute_lock(manifest_path) if computed is None else computed
    lock_path = manifest_path.parent / LOCK_NAME
    if not lock_path.exists():
        raise Refusal(f"no {LOCK_NAME} at {manifest_path.parent}; run `sd plugin lock` first")
    try:
        recorded = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:  # ValueError: bad JSON or bytes that are not UTF-8
        raise Refusal(f"cannot read {lock_path}: {error}") from None
    if not isinstance(recorded, dict):
        raise Refusal(f"cannot read {lock_path}: it holds {type(recorded).__name__}, not an object")
    if recorded == computed:
        return
    # Named rather than counted. "drifted" sends somebody diffing two hashes by
    # eye; the entry that moved is the one they need.
    drifted: list[str] = []
    if recorded.get("manifest") != computed["manifest"]:
        drifted.append(MANIFEST_NAME)
    now = computed["vendor"]
    assert isinstance(now, dict)  # compute_lock builds it; narrows for the type checker
    vendor = recorded.get("vendor")
    was = vendor if isinstance(vendor, dict) else {}
    for name in sorted(set(was) | set(now)):
        if was.get(name) != now.get(name):
            drifted.append(f"vendor.{name}")
    if recorded.get("interface") != computed["interface"]:
        drifted.append("interface")
    raise Refusal(f"{lock_path} is stale: {', '.join(drifted)} changed")


#: How long one git step of `sd plugin update` may run before it is stopped (sd:12087).
GIT_SECONDS = 120.0


def plugin_git(checkout: pathlib.Path, *args: str, timeout: float = GIT_SECONDS) -> tuple[int, str]:
    """`git -C checkout args`: its exit and its output, stdout then stderr.

    In its own process group, so a timeout ends the helpers a fetch starts
    (ssh, a credential helper) and not only git. No prompt: a fetch that would
    ask for a password fails instead of waiting on a terminal nobody watches.
    """

    try:
        process = subprocess.Popen(["git", "-C", str(checkout), *args], stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, start_new_session=True,
                                   env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    except OSError as error:
        return 127, f"git did not start: {error}"
    try:
        out, err = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):  # a grandchild may hold the pipes
            process.communicate(timeout=5)
        return 124, f"git {' '.join(args)} did not finish within {timeout:.0f}s"
    return process.returncode, (out + err).strip()


def checkout_of(root: pathlib.Path) -> dict[str, object]:
    """`checkout` (the git top level holding `root`) and its `head`, or nothing outside git.

    Plugins in one checkout share one `HEAD`, so they update together: the
    commit is read here each time and recorded nowhere (sd:12087).
    """

    code, top = plugin_git(root, "rev-parse", "--show-toplevel", timeout=ROOT_READ_SECONDS)
    if code or not top:
        return {}
    code, head = plugin_git(root, "rev-parse", "--verify", "--quiet", "HEAD", timeout=ROOT_READ_SECONDS)
    return {"checkout": str(pathlib.Path(top).resolve()), "head": head if code == 0 and head else None}


def resolve_plugin(name: str, entries: list[dict[str, object]]) -> dict[str, object]:
    """The registered entry `name` means: a registered root by its path, else a prefix.

    A root is matched by path first, so a plugin whose manifest no longer reads,
    and so has no prefix to name it by, can still be named.
    """

    path = str(pathlib.Path(name).expanduser().resolve())
    for entry in entries:
        if entry["root"] == path:
            return entry
    for entry in entries:
        if entry.get("prefix") == name:
            return entry
    known = ", ".join(str(e.get("prefix") or e["root"]) for e in entries) or "none"
    raise Refusal(f"no registered plugin has prefix or root {name!r} (registered: {known})")


def validate_root(root: pathlib.Path, *, was: object, others: list[str]) -> None:
    """Every `add` check against the manifest on disk now, and its lock when it has one.

    `was` is the prefix the root carried before the move: a changed prefix
    would leave the plugin's settings rows under a name nothing reads.
    """

    manifest_path = root / MANIFEST_NAME
    manifest = read_manifest(manifest_path)
    warning = validate_interface(manifest)
    validate_manifest_keys(manifest)
    prefix = manifest.get("prefix")
    if isinstance(was, str) and prefix != was:
        raise Refusal(f"its prefix changed from {was!r} to {prefix!r}; its settings stay under {was!r}")
    if not isinstance(was, str):
        validate_prefix(manifest, known=registered(others))
    validate_description(manifest)
    validate_name(manifest)
    validate_channels(manifest)
    validate_pages(manifest, root)
    kinds = validate_kinds(manifest, root)
    validate_config(manifest)
    validate_issues(manifest)
    validate_vendor(manifest, root)
    validate_payload(manifest, root)
    store = validate_store(manifest, kinds, registering=True)
    validate_workflow(manifest, kinds, store)
    if (root / LOCK_NAME).exists():
        check_lock(manifest_path)
    if warning:
        print(f"warning: {prefix}: {warning}", file=sys.stderr)


#: The update journal, in the checkout's git directory: written before the checkout moves, ended when the
#: update finishes or goes back. It is the one record of a cut-off update; git's reflog names every move
#: of HEAD, a finished update's and the operator's too (review of sd:12087).
JOURNAL_NAME = "sd-plugin-update.json"


def journal_path(checkout: pathlib.Path) -> pathlib.Path:
    code, where = plugin_git(checkout, "rev-parse", "--absolute-git-dir")
    if code or not where:
        raise Refusal(f"git names no git directory for {checkout}: {where}")
    return pathlib.Path(where) / JOURNAL_NAME


def cut_off_update(journal: pathlib.Path, head: str) -> dict[str, object] | None:
    """The journal of an update cut off after its checkout to `head`, or None; any other journal is ended.

    A file on disk: one that does not read, is not its shape, or names no
    target HEAD is at (nothing moved, or HEAD moved since) names no way back.
    `targets` is every commit the update moved to: a re-run that names a newer
    one and is refused its checkout leaves HEAD at the earlier one, still cut off.
    """

    try:
        found = json.loads(journal.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        found = None
    prefixes = found.get("prefixes") if isinstance(found, dict) else None
    if (isinstance(found, dict) and isinstance(found.get("old"), str) and isinstance(found.get("targets"), list)
            and head in found["targets"] and found["old"] != head and isinstance(found.get("branch"), (str, type(None)))
            and isinstance(prefixes, dict) and all(isinstance(v, str) for v in prefixes.values())):
        return found
    journal.unlink(missing_ok=True)
    return None


def write_journal(journal: pathlib.Path, body: dict[str, object]) -> None:
    """Replace the journal atomically, before the checkout moves."""
    scratch = journal.with_name(f"{journal.name}.{os.getpid()}.tmp")
    scratch.write_text(json.dumps(body), encoding="utf-8")
    scratch.replace(journal)


def clean_head(checkout: pathlib.Path) -> str:
    """The checkout's HEAD commit; a dirty tree or no commit refuses before anything moves."""

    code, dirty = plugin_git(checkout, "status", "--porcelain", "--untracked-files=all")
    if code:
        raise Refusal(f"git status in {checkout} failed: {dirty}")
    if dirty:
        raise Refusal(f"{checkout} has uncommitted or untracked files; commit or remove them, then update:\n"
                      + "\n".join(dirty.splitlines()[:5]))
    code, old = plugin_git(checkout, "rev-parse", "--verify", "--quiet", "HEAD")
    if code or not old:
        raise Refusal(f"{checkout} has no commit at HEAD")
    return old


def way_back(checkout: pathlib.Path, pending: dict[str, object] | None, old: str,
             members: list[dict[str, object]]) -> tuple[str, str | None, dict[str, str]]:
    """Where a refusal puts the checkout, the branch HEAD was on there, and each root's prefix there.

    From a cut-off update's journal when there is one; else from the checkout
    as it stands, before anything moves.
    """

    if pending:
        branch = pending["branch"]
        prefixes = pending["prefixes"]
        return (str(pending["old"]), branch if isinstance(branch, str) else None,
                {str(k): str(v) for k, v in prefixes.items()} if isinstance(prefixes, dict) else {})
    code, on = plugin_git(checkout, "symbolic-ref", "--quiet", "--short", "HEAD")
    return (old, on if code == 0 and on else None,
            {str(e["root"]): str(e["prefix"]) for e in members if isinstance(e.get("prefix"), str)})


def update_checkout(checkout: pathlib.Path, members: list[dict[str, object]], commit: str | None,
                    roots: list[str]) -> list[str]:
    """Move one checkout to its target, validate every plugin in it, and put it back on a refusal.

    Returns the lines that name each plugin moved. A target equal to `HEAD` is
    validated without a move. A re-run finishes an update cut off after its
    checkout from that update's journal: the commit and branch to go back to,
    and each plugin's prefix before the move (sd:12087 failure table).
    """

    old = clean_head(checkout)
    journal = journal_path(checkout)
    pending = cut_off_update(journal, old)
    back, branch, was = way_back(checkout, pending, old, members)
    code, out = plugin_git(checkout, "fetch", "--quiet")
    if code:
        raise Refusal(f"git fetch in {checkout} failed, so nothing moved: {out}")
    target = update_target(checkout, commit, branch, old if pending else None)
    # The prefix before the move: the journal's for a plugin it names, else the manifest's now.
    members = [{**e, "prefix": was.get(str(e["root"]), e.get("prefix"))} for e in members]
    members += gone_members(checkout, roots, members, was)
    member_roots = [str(e["root"]) for e in members]
    others = [r for r in roots if r not in member_roots]
    # A pin detaches even at HEAD's commit: on a branch, a later plain update would move past it
    # (lead review of sd:12211).
    if target != old or commit:
        where = checkout_move(checkout, commit, branch, target)
        if target != old:
            agreed(checkout, old, target)
        if target != back:
            # Added to, not replaced: HEAD stays at an earlier target when git refuses this checkout.
            earlier = pending["targets"] if pending and isinstance(pending["targets"], list) else []
            write_journal(journal, {"old": back, "branch": branch, "targets": [*earlier, target], "prefixes": was})
        # Git overwrites an ignored file the target tracks unless told not to.
        code, out = plugin_git(checkout, *CHECKOUT, "--quiet", *where)
        if code:
            if not pending:
                journal.unlink(missing_ok=True)
            raise Refusal(f"git checkout {target[:12]} in {checkout} failed, so nothing moved: {out}")
    try:
        roll_back(checkout, members, others, target, (back, branch))
    except Refusal:
        if plugin_git(checkout, "rev-parse", "--verify", "--quiet", "HEAD") == (0, back):
            journal.unlink(missing_ok=True)  # it went back: nothing is cut off
        raise
    journal.unlink(missing_ok=True)
    return moved_lines(checkout, members, old, target)


#: How many commits, and how many files, `update` shows before it moves a checkout.
SHOWN = 20


def agreed(checkout: pathlib.Path, old: str, target: str) -> None:
    """Show what the move from `old` to `target` changes and, on a terminal, ask; a No refuses (sd:16124).

    On stderr, as the question is, and indented: stdout is the result, and a caller reads the line of stderr
    that starts with `sd: ` as the reason of a failure. A commit's subject and a path are another person's
    text, so a character that does not print, as an escape sequence's, is a `?`.
    """

    def _shown(*args: str) -> list[str]:
        code, out = plugin_git(checkout, *args)
        if code:
            raise Refusal(f"git {args[0]} in {checkout} failed, so what changes is unread and nothing moved: {out}")
        return ["".join(c if c.isprintable() else "?" for c in line).strip() for line in out.splitlines()]

    log = _shown("log", "--no-color", "--no-show-signature", "--left-right", "--format=%m %h %s", f"{old}...{target}")
    commits = [("+" if line.startswith(">") else "-") + line[1:] for line in log]
    more = [f"and {len(commits) - SHOWN} more commits"] if len(commits) > SHOWN else []
    stat = _shown("diff", "--no-color", f"--stat=100,70,{SHOWN}", old, target)
    named = _shown("diff", "--no-color", "--no-renames", "--name-only", old, target, "--", f":(glob)**/{MANIFEST_NAME}")
    print(f"{checkout}: {old[:12]} -> {target[:12]}", file=sys.stderr)
    for line in [*commits[:SHOWN], *more, *stat, *(f"changes a manifest: {name}" for name in named)]:
        print(f"  {line}", file=sys.stderr)
    if sys.stdin is None or not sys.stdin.isatty():
        return
    if not asked(f"Move {checkout} to {target[:12]}?"):
        raise Refusal(f"you did not agree to the update of {checkout}, so nothing moved")
    if clean_head(checkout) != old:
        raise Refusal(f"{checkout} moved while the question waited, so this update stopped; run it again")


def moved_lines(checkout: pathlib.Path, members: list[dict[str, object]], old: str, target: str) -> list[str]:
    """The lines `update` prints: each plugin's move, and that plugins of one checkout move together."""
    said = [f"{e.get('prefix') or e['root']}: {old[:12]} -> {target[:12]}" if old != target
            else f"{e.get('prefix') or e['root']}: at {target[:12]}" for e in members]
    if len(members) > 1:
        said.append(f"one checkout, {checkout}: these {len(members)} plugins share its HEAD and moved together")
    return said


def gone_members(checkout: pathlib.Path, roots: list[str], members: list[dict[str, object]],
                 was: dict[str, str]) -> list[dict[str, object]]:
    """The registered roots of this checkout its listing missed: a root with no folder names no checkout.

    Lead review of sd:12211: a cut-off update whose target deleted a sibling's
    folder validated the others alone on its re-run and ended the journal. Each
    root the journal records, and each registered root gone from under the
    checkout, is validated with the rest, so a missing one refuses.
    """
    have = {str(e["root"]) for e in members}
    return [{"root": root, "prefix": was.get(root)} for root in roots if root not in have and (
        root in was or (not pathlib.Path(root).is_dir() and pathlib.Path(root).is_relative_to(checkout)))]


def update_target(checkout: pathlib.Path, commit: str | None, branch: str | None, cut_off: str | None) -> str:
    """The commit `update` moves to: `--commit`, else the upstream of `branch`, the branch HEAD is on.

    A detached HEAD is a pin: with no `--commit` it refuses rather than guess
    a branch, unless it finishes a cut-off update (`cut_off`, HEAD now), which
    then validates where it stands.
    """
    if commit:
        spec = f"{commit}^{{commit}}"
    elif branch:
        spec = f"{branch}@{{upstream}}^{{commit}}"
    elif cut_off:
        return cut_off
    else:
        raise Refusal(f"{checkout}'s HEAD is detached, so it follows no branch and nothing moved: switch it to "
                      f"a branch (git -C {shlex.quote(str(checkout))} switch <branch>), or pin with --commit SHA")
    code, found = plugin_git(checkout, "rev-parse", "--verify", "--quiet", spec)
    if code == 0 and found:
        return found
    raise Refusal(f"{checkout} has no {'commit ' + repr(commit) if commit else 'upstream for ' + str(branch)} "
                  f"to move to; give --commit SHA")


def checkout_move(checkout: pathlib.Path, commit: str | None, branch: str | None, target: str) -> list[str]:
    """The `git checkout` arguments that move the checkout to `target`; a refusal before anything moves.

    Lane review of sd:12211: a detached HEAD has no `@{u}`, so only a pin
    (`--commit`) detaches. An ordinary update fast-forwards the branch HEAD is
    on and keeps HEAD there, and refuses one that would drop the branch's commits.
    """
    if commit or not branch:
        return ["--detach", target]
    code, tip = plugin_git(checkout, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    if code or not tip:
        raise Refusal(f"branch {branch} in {checkout} did not read, so nothing moved: {tip}")
    code, out = plugin_git(checkout, "merge-base", "--is-ancestor", tip, target)
    if code == 1:
        raise Refusal(f"{branch} in {checkout} does not fast-forward to its upstream {target[:12]}, so nothing "
                      f"moved: merge or reset it by hand, or pin with --commit SHA")
    if code:
        raise Refusal(f"git merge-base in {checkout} failed, so nothing moved: {out}")
    return ["-B", branch, target]


#: The checkout `update` runs, and the one it names for the operator: git overwrites an ignored
#: file the other commit tracks unless told not to, so the named command carries the flag too.
CHECKOUT = ("checkout", "--no-overwrite-ignore")


def said_checkout(checkout: pathlib.Path, *where: str) -> str:
    """The checkout command to run by hand, quoted for a shell; `<commit>` stays a placeholder."""
    return shlex.join(["git", "-C", str(checkout), *CHECKOUT, *where]).replace("'<commit>'", "<commit>")


def roll_back(checkout: pathlib.Path, members: list[dict], others: list[str], target: str,
              way: tuple[str, str | None]) -> None:
    """Validate every plugin in the checkout at `target`; on a refusal, put it back on `way` and refuse.

    `way` is a commit and the branch HEAD was on there: the checkout goes back
    to the branch when there was one, so a refused update leaves it as it was.
    """
    back, branch = way
    problems: list[str] = []
    for entry in members:
        try:
            validate_root(pathlib.Path(str(entry["root"])), was=entry.get("prefix"), others=others)
        except Refusal as refusal:
            problems.append(f"{entry.get('prefix') or entry['root']}: {refusal}")
        except Exception as error:  # noqa: BLE001 - any failure to validate refuses, so the checkout goes back
            problems.append(f"{entry.get('prefix') or entry['root']}: did not validate: "
                            f"{type(error).__name__}: {error}")
    if problems:
        refused = "; ".join(problems)
        if back == target:
            # A pin at HEAD's commit detached HEAD: put it back on its branch (lane review of sd:12211).
            if (branch and plugin_git(checkout, "symbolic-ref", "--quiet", "HEAD")[0]
                    and plugin_git(checkout, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}") == (0, back)):
                code, out = plugin_git(checkout, *CHECKOUT, "--quiet", branch)
                if code:
                    raise Refusal(f"{checkout} at {target[:12]} is refused: {refused}. Going back to {branch} "
                                  f"failed: {out}. Run: {said_checkout(checkout, branch)}")
                raise Refusal(f"{checkout} at {target[:12]} is refused, so it is back on {branch}: {refused}")
            raise Refusal(f"{checkout} at {target[:12]} is refused and no earlier commit is known to go back to "
                          f"(no cut-off update's journal names one): {refused}. Move it with: {said_checkout(checkout, '--detach', '<commit>')}")
        # The branch only while it is still at the commit: a branch moved since would not be the way back.
        tip = plugin_git(checkout, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")[1] if branch else ""
        # At `target`, the update fast-forwarded the branch: it goes back with HEAD (lane review of sd:12211).
        where = ([branch] if branch and tip == back else ["-B", branch, back] if branch and tip == target
                 else ["--detach", back])
        code, out = plugin_git(checkout, *CHECKOUT, "--quiet", *where)
        if code:
            raise Refusal(f"{checkout} at {target[:12]} is refused: {refused}. Going back to {back} failed: "
                          f"{out}. Clear what git names, then run: {said_checkout(checkout, *where)}")
        raise Refusal(f"{checkout} at {target[:12]} is refused, so it is back at {back[:12]}: {refused}")


#: Said after a lifecycle verb: the dashboard reads plugins once, at its start.
RESTART = "Restart the dashboard to serve the change: Health names its kickstart line."


def plugin_update(args: argparse.Namespace) -> int:
    """Move each named plugin's checkout to its upstream, or to `--commit`, and validate every plugin in it.

    A built-in is no member of any: it moves with the pack, whose checkout this never touches (sd:16113)."""

    entries = described(registry(sd_lib.machine_config()))
    # The built-ins' too: a plugin that renames its prefix to one of theirs is refused.
    roots = [str(entry["root"]) for entry in entries]
    if args.name:
        chosen = [resolve_plugin(args.name, entries)]
        if chosen[0].get("builtin"):
            raise Refusal(f"{args.name} is built in: it moves with the pack, so there is nothing to update")
    elif args.commit:
        raise UsageError("--commit needs NAME: one commit belongs to one checkout")
    else:
        chosen = [entry for entry in entries if not entry.get("builtin")]
    if not chosen:
        print("no plugins to update")
        return 0
    checkouts: list[str] = []
    code = 0
    for entry in chosen:
        top = entry.get("checkout")
        if not isinstance(top, str):
            print(f"sd: {entry['root']} is not in a git checkout, so it has nothing to update", file=sys.stderr)
            code = 1
        elif top not in checkouts:
            checkouts.append(top)
    moved = False
    for top in checkouts:
        try:
            for line in update_checkout(pathlib.Path(top), [e for e in entries if e.get("checkout") == top], args.commit, roots):
                print(line)
            moved = True
        except Refusal as refusal:
            print(f"sd: {refusal}", file=sys.stderr)
            code = 1
    if moved:
        print(RESTART)
    return code


def setting_keys(prefix: str) -> list[str]:
    """The `<prefix>.*` setting rows that hold a value now; none on a machine with no database."""

    connection = sd_lib.fleet_connection()
    if connection is None:
        return []
    from sd_db import writes as sd_writes  # noqa: PLC0415 - fleet_connection imported the library
    try:
        keys = [row[0] for row in connection.execute(
            "SELECT DISTINCT key FROM state WHERE kind = 'setting' AND key LIKE ?", (f"{prefix}.%",))]
        held = sd_writes.read_settings(connection, keys)
    finally:
        connection.close()
    return sorted(key for key, value in held.items() if value is not None)


def removable_settings(entry: dict[str, object], entries: list[dict[str, object]],
                       config: dict[str, object]) -> tuple[str | None, dict[str, object]]:
    """The prefix whose settings `entry` owns, or None, and the `config.<prefix>` keys `remove` may delete;
    it says what it keeps. It reads no database: the remove's write must not wait on the hub (review of sd:12211).

    Lane review of sd:12211: a registration owns the prefix it registered
    with, as `add` recorded it; the manifest's prefix now may be one a removed
    plugin kept settings under. A prefix another registered root names, now
    or at its `add`, or a key the core reads, is not this plugin's to delete.
    """

    root, named = str(entry["root"]), entry.get("prefix")
    if not isinstance(named, str):
        print(f"sd: {root}'s manifest does not read, so no settings can be named for it", file=sys.stderr)
        return None, {}
    recorded = recorded_prefixes(config)
    prefix = recorded.get(root)
    if prefix is None:
        print(f"sd: {root} has no prefix recorded from its `add`, so remove keeps the settings for {named}",
              file=sys.stderr)
        return None, {}
    if prefix != named:
        print(f"sd: {root} registered as {prefix} and its manifest names {named} now; remove names {prefix}'s "
              f"settings alone", file=sys.stderr)
    if not PREFIX_PATTERN.fullmatch(prefix) or prefix in RESERVED_PREFIXES:
        # As `add` refuses it: `sd` would name the core's rows, and `%` every row.
        print(f"sd: {root}'s prefix {prefix!r} is not a plugin prefix, so it names no settings", file=sys.stderr)
        return None, {}
    silent = next((str(e["root"]) for e in entries if e is not entry and not isinstance(e.get("prefix"), str)), None)
    if silent:
        # As `registered` refuses for `add`: a root that names no prefix may own this one.
        print(f"sd: {root} keeps the settings for {prefix}: {silent} does not read, so it may own that prefix; "
              f"remove or repair it first", file=sys.stderr)
        return None, {}
    sharer = next((str(e["root"]) for e in entries if e is not entry
                   and prefix in (e.get("prefix"), recorded.get(str(e["root"])))), None)
    if sharer:
        print(f"sd: {root} keeps the settings for {prefix}: {sharer} names that prefix too", file=sys.stderr)
        return None, {}
    for key in sorted(k for k in CORE_SETTINGS if k.startswith(f"{prefix}.")):
        print(f"sd: remove keeps {key}: the core dashboard reads it", file=sys.stderr)
    owners = setting_owners(config, prefix)
    filed = {}
    for key, value in settings(config, prefix).items():
        if f"{prefix}.{key}" in CORE_SETTINGS:
            continue
        if owners.get(key, root) != root:
            print(f"sd: remove keeps {prefix}.{key}: this registration did not write it; "
                  f"`sd config unset {prefix}.{key}` deletes it", file=sys.stderr)
            continue
        filed[key] = value
    return prefix, filed


def shared_rows(prefix: str) -> list[str] | str:
    """The workflow database's `<prefix>.*` rows `remove` names and keeps, or why they could not be read: the
    message reads them after the remove's write, best effort, so a hub that does not answer fails no remove."""

    try:
        return [k for k in setting_keys(prefix) if k not in CORE_SETTINGS]
    except Exception as error:  # noqa: BLE001 - the remove landed; an unread list is unknown, and said so
        return f"{type(error).__name__}: {error}" if not isinstance(error, sd_lib.ConfigError) else str(error)


def asked(question: str) -> bool:
    """A y/N answer read from stdin; no terminal and nothing piped in reads as no."""

    print(f"{question} [y/N] ", end="", file=sys.stderr, flush=True)
    answer = sys.stdin.readline() if sys.stdin is not None and not sys.stdin.closed else ""
    if not answer.endswith("\n"):
        print(file=sys.stderr)
    return answer.strip().lower() in ("y", "yes")


def handed_on(config: dict[str, object], prefix: str, filed: dict[str, object], *, delete: bool) -> None:
    """Deleted keys leave the owner record; kept ones are unowned from here on, so no later remove deletes
    them (sd:13217, ruling #138199)."""

    owners = setting_owners(config, prefix)
    if delete:
        set_owners(config, prefix, {k: v for k, v in owners.items() if k not in filed})
    else:
        set_owners(config, prefix, {**owners, **dict.fromkeys(filed, "")})


def dropped(config: dict[str, object], root: str, owned: str | None, filed: dict[str, object], *,
            delete: bool) -> None:
    """`config` without `root`'s registration and, when `delete`, without the `filed` keys it owns."""

    config["plugins"] = [r for r in installed_roots(config) if r != root]
    kept_prefixes = {k: v for k, v in recorded_prefixes(config).items() if k != root}
    if kept_prefixes:
        config[PREFIXES_KEY] = kept_prefixes
    else:
        config.pop(PREFIXES_KEY, None)
    if owned:
        handed_on(config, owned, filed, delete=delete)
    # Whichever way the remove kept a key (a core key, a prefix it could not name), `root` owns it no more.
    disown(config, root)
    held = config.get(SETTINGS_KEY)
    if delete and filed and owned and isinstance(held, dict) and isinstance(held.get(owned), dict):
        kept = {k: v for k, v in held[owned].items() if k not in filed}
        rest = {k: v for k, v in held.items() if k != owned} | ({owned: kept} if kept else {})
        if rest:
            config[SETTINGS_KEY] = rest
        else:
            config.pop(SETTINGS_KEY, None)


def plugin_remove(args: argparse.Namespace) -> int:
    """Drop one registration; ask before deleting this machine's settings for it (sd:12087).

    The `config.<prefix>` keys in this machine's file go in the same write
    that drops the registration, so a cut-off remove changes nothing. The
    workflow database's rows stay (review of sd:12211): they are the fleet's,
    and a registration is one machine's. No record says which other machines
    register the plugin, so a remove here cannot know it is the last one; it
    names each row and `sd config unset --shared`, which deletes one.
    A built-in is turned off instead: its prefix joins the off list and its settings stay (sd:16113).
    """

    config_path = sd_lib.machine_config_path()
    entries = described(registry(sd_lib.machine_config(config_path)))
    entry = resolve_plugin(args.name, entries)
    root = str(entry["root"])
    if entry.get("builtin"):
        name = pathlib.Path(root).name
        with config_lock():
            config = sd_lib.machine_config(config_path)
            set_off(config, {*turned_off(config), name})
        print(f"turned off {name}; its settings stay")
        print(RESTART)
        return 0
    owned, filed = removable_settings(entry, entries, sd_lib.machine_config(config_path))
    prefix = owned or entry.get("prefix")
    count = len(filed)
    delete = bool(count) and asked(f"delete {count} settings for {prefix} from this machine's config?")
    with config_lock():
        config = sd_lib.machine_config(config_path)
        dropped(config, root, owned, filed, delete=delete)
        write_config(config, config_path)
    print(f"removed {prefix or root} ({root}); its checkout stays on disk")
    removed_settings(root, prefix, count=count, delete=delete, owned=owned is not None)
    print(RESTART)
    return 0


def removed_settings(root: str, prefix: object, *, count: int, delete: bool, owned: bool) -> None:
    """What `remove`, its write done, did with `prefix`'s settings: the file keys, and the shared rows it keeps,
    read now, after the write (`shared_rows`)."""

    if count and delete:
        print(f"deleted {count} settings for {prefix}")
    elif count:
        print(f"kept {count} settings for {prefix}: they come back with `sd plugin add {shlex.quote(str(root))}`, "
              f"and no later remove deletes them; to delete one, add it again and run "
              f"`sd config unset {prefix}.<key>`")
    rows = shared_rows(str(prefix)) if owned else []
    if isinstance(rows, str):
        print(f"could not list the shared settings for {prefix} in the workflow database ({rows}); any there "
              f"stay. To delete one, run "
              f"`sd config unset --shared {prefix}.<key>`")
    elif rows:
        print(f"kept {len(rows)} shared settings for {prefix} in the workflow database: another machine may "
              f"register {prefix} and read them. To delete them, run: "
              + "; ".join(f"`sd config unset --shared {key}`" for key in rows))


# Plugin settings live under one machine-config key, namespaced by prefix,
# rather than at the config root. The root already holds keys this command
# knows nothing about -- `plugins`, `google.accounts` -- and a plugin free to
# write beside them could shadow one. A namespace makes the collision
# impossible instead of policed.
SETTINGS_KEY = "config"


def settings(config: dict[str, object], prefix: str) -> dict[str, object]:
    """One plugin's stored settings out of the machine config."""

    stored = config.get(SETTINGS_KEY)
    if stored is None:
        return {}
    if not isinstance(stored, dict):
        raise Refusal(f"machine config `{SETTINGS_KEY}` is not an object")
    mine = stored.get(prefix)
    if mine is None:
        return {}
    if not isinstance(mine, dict):
        raise Refusal(f"machine config `{SETTINGS_KEY}.{prefix}` is not an object")
    return mine
