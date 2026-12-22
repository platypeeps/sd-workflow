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

__all__ = ["PACK_MODULES", "__version__", "pack_bin", "pack_library", "pack_module", "runner_environment"]

__version__ = "0.1.0"

#: The pack `bin/` modules this process imports: `sd_lane`, for the Queue's read, and what it imports in turn
#: (`sd_release`, the release chain after a merge, sd:6881); `sd_research_publish`,
#: for the mirror queue and the research.conf.py trust record (sd:5102); `sd_registry`, for the external-review
#: consent Suggest labels checks before it sends a row (sd:12212).
#: `runtime.build_digests` hashes each, so a pack update to one restarts the server like a library update.
#: `sd_lane`'s and `sd_research_publish`'s verb modules ride with them since sd:11310.
PACK_MODULES = ("sd_lane", "sd_lane_base", "sd_lane_checks", "sd_lane_git", "sd_lane_land", "sd_lane_owners",
                "sd_lane_process", "sd_lane_prune", "sd_lane_queue", "sd_lane_run", "sd_lane_train", "sd_lane_watch",
                "sd_lib",
                "sd_registry", "sd_release", "sd_ship_workflow", "sd_research_publish",
                "sd_research_publish_base", "sd_research_publish_delivery", "sd_research_publish_hook",
                "sd_research_publish_images", "sd_research_publish_queue", "sd_research_publish_requests",
                "sd_research_publish_targets", "sd_research_publish_text")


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


def plugin_module(name: str):
    """`name` from the `lib/` of the registered plugin whose prefix it spells (sd:15130): `sd_research_publish` is
    `research`'s. The folder goes on `sys.path` after core's, so its modules import each other and core by name.

    Found by prefix, never by searching every plugin, so one plugin cannot answer for another's module. The build digest
    does not cover these: a plugin update reaches a running server at its restart, as its pages do.
    """
    match = PLUGIN_MODULE.fullmatch(name)
    if match is None:
        raise ImportError(f"{name} is not one of the pack modules the build digest covers, nor a plugin's sd_<prefix>_*")
    prefix = match.group(1)
    sd_lib, plugins = importlib.import_module("sd_lib"), importlib.import_module("sd_main_plugin")
    try:
        found = plugins.scan(plugins.registry(sd_lib.machine_config()), prefix)
    except (sd_lib.ConfigError, plugins.Refusal) as error:
        raise ImportError(f"{name} ships with the {prefix} plugin, which cannot be looked up: {error}") from error
    if prefix not in found:
        raise ImportError(f"{name} ships with the {prefix} plugin, which is not registered here (sd plugin add)")
    library = found[prefix][0].parent / "lib"
    if not (library / f"{name}.py").is_file() and not (library / name / "__init__.py").is_file():
        raise ImportError(f"{name} ships with the {prefix} plugin, but the {prefix} plugin at "
                          f"{library.parent} ships no lib/{name}.py")
    if str(library) not in sys.path:
        sys.path.append(str(library))
    try:
        return importlib.import_module(name)
    except Exception as error:  # noqa: BLE001 - a plugin's module that breaks is named, never a page that fails to read
        raise ImportError(f"{name} did not load from the {prefix} plugin at {library.parent}: "
                          f"{type(error).__name__}: {error}") from error
