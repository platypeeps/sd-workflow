"""The dashboard: the front door, rebuilt on the one database.

Three screens land here read-only -- Today, Backlog and Item -- and every row
on them comes through `sd_db`. Nothing in this package opens a database of its
own; the only `sqlite3` connection opened anywhere is `sd_db.database`'s, which is
requirement 2 and criterion 2's grep.

There is no frontend build step and there will not be one: no `package.json`,
no `node_modules`, no bundler config under this folder. One stylesheet and one
script, both hand-written, both served from `static/`. The `pyproject.toml`
beside this package builds a wheel of the Python, which is a different thing:
it adds no asset pipeline and changes nothing about how `static/` is served.
"""

from __future__ import annotations

import importlib
import os
import re
import sys
from pathlib import Path

# The dashboard SIGKILLs a git read at its timeout; a plain status killed in
# its index write left a stale index.lock that failed later pulls. Its git
# children take no optional lock, as collectors.py sets too (sd:11722).
os.environ["GIT_OPTIONAL_LOCKS"] = "0"

__all__ = ["PACK_MODULES", "__version__", "pack_bin", "pack_call", "pack_library", "pack_module", "runner_environment"]

__version__ = "0.1.0"

#: The pack `bin/` modules this process imports: `sd_lane`, for the Queue's read, and what it imports in turn
#: (`sd_release`, the release chain after a merge, sd:6881); `sd_registry`, for the external-review
#: consent Suggest labels checks before it sends a row (sd:12212); `sd_review_material`, for the lines a preview item's
#: size counts as review does (sd:16351); `sd_main_store` and what it imports, for the
#: `sd store` and `sd config` reads and writes `pack_call` makes (sd:15112). The mirror queue's `sd_research_publish` is the
#: research plugin's (sd:13594), so `plugin_module` finds it.
#: `runtime.build_digests` hashes each, so a pack update to one restarts the server like a library update.
#: `sd_lane`'s verb modules ride with them since sd:11310.
PACK_MODULES = ("sd_lane", "sd_lane_base", "sd_lane_checks", "sd_lane_git", "sd_lane_land", "sd_lane_owners",
                "sd_lane_process", "sd_lane_prune", "sd_lane_queue", "sd_lane_run", "sd_lane_train", "sd_lane_watch",
                "sd_handoff_rows", "sd_lib", "sd_main_base", "sd_main_config", "sd_main_manifest", "sd_main_plugin",
                "sd_main_sections", "sd_main_store",
                "sd_registry", "sd_release", "sd_review_lenses", "sd_review_material", "sd_route", "sd_ship_workflow")


def pack_library():
    """The command pack checkout's `lib/`, which holds `sd_db` (sd:2997).

    The checkout this package sits in, since the dashboard moved into the pack
    (sd:5987): a dashboard and the library it serves come from one commit.
    `bootstrap.py` and the restart probe put this folder first on `sys.path`,
    so no copy installed in the interpreter answers in its place. Here and not
    in `runtime`, so the bootstrap reads it before it runs that module as
    `__main__`.
    """
    return Path(__file__).resolve().parents[2] / "lib"


def runner_environment(environ=None) -> dict:
    """`environ`, the server's by default, with `pack_library()` as the whole `PYTHONPATH` (sd:5987).

    A runner the server starts as a file or with `-m` gets none of `bootstrap.py`'s `sys.path`, and the
    runtime interpreter has no installed `sd_db`; every such start passes this as its environment.
    """
    return {**(os.environ if environ is None else environ), "PYTHONPATH": str(pack_library())}


def pack_bin(library_root=None) -> Path:
    """The pack checkout's `bin/`, beside the `lib/` whose `sd_db` this process loaded, so the two match."""
    if library_root is None:
        import sd_db

        library_root = Path(sd_db.__file__).resolve().parent
    return Path(library_root).parent.parent / "bin"


def pack_folders(library_root=None) -> tuple[Path, Path]:
    """`pack_bin()` and the `lib/sd_pack/` beside it, where the pack's helper modules moved (sd:11310)."""
    folder = pack_bin(library_root)
    return folder, folder.parent / "lib" / "sd_pack"


#: A module a plugin ships for core to call: `sd_<prefix>` or `sd_<prefix>_<rest>`, its plugin's prefix (sd:15130).
PLUGIN_MODULE = re.compile(r"sd_([a-z]{2,8})(?:_[a-z0-9_]+)?")


def pack_module(name: str):
    """One of `PACK_MODULES`, imported from `pack_folders()` (sd:4955): the read a pack command makes, without its process.

    The folder goes last on `sys.path`, so it shadows neither this package nor `sd_db`. `ImportError` when the folder
    or the module is missing, as in an installed copy outside a checkout; the caller runs the command instead.
    Any other name is a plugin's, looked up after core (`plugin_module`).
    """
    for folder in map(str, pack_folders()):
        if folder not in sys.path:
            sys.path.append(folder)
    if name not in PACK_MODULES:
        return plugin_module(name)
    return importlib.import_module(name)


def pack_call(module: str, name: str, *args, **kwargs):
    """`<module>.<name>(...)`, an `sd` verb's own function in this process (sd:15112); its refusal is a `ValueError`.

    For `sd store` and `sd config` alone: a short read or write whose one wait is the database's busy timeout. A
    lane verb or the research kit can hang or exit, so each stays a child process with its own time limit.
    """
    try:
        base, lib, rows = (pack_module(one) for one in ("sd_main_base", "sd_lib", "sd_handoff_rows"))
        call = getattr(pack_module(module), name)
    except ImportError as error:
        raise ValueError(f"the command pack did not load: {error}") from error
    try:
        return call(*args, **kwargs)
    except (base.Refusal, base.UsageError, lib.ConfigError, rows.RowsRefusal) as error:
        raise ValueError(str(error)) from error


def plugin_module(name: str):
    """`name` from the `lib/` of the registered plugin whose prefix it spells (sd:15130): `sd_research_publish` is
    `research`'s, found by `sd_main_plugin.module`. The build digest does not cover these: a plugin update reaches a
    running server at its restart, as its pages do.
    """
    match = PLUGIN_MODULE.fullmatch(name)
    if match is None:
        raise ImportError(f"{name} is not one of the pack modules the build digest covers, nor a plugin's sd_<prefix>_*")
    prefix = match.group(1)
    try:
        return importlib.import_module("sd_main_plugin").module(prefix, name)
    except ImportError:
        raise
    except Exception as error:  # noqa: BLE001 - a plugin's module that breaks is named, never a page that fails to read
        raise ImportError(f"{name} did not load from the {prefix} plugin: {type(error).__name__}: {error}") from error
