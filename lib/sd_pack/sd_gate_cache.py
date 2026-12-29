"""The local gate's Rust build cache (sd:2493): warm `CARGO_TARGET_DIR` folders per repository.

A Rust repository builds into a warm folder the gate owns, not into the
fresh worktree's own `target/`: every merge gate used to compile
every dependency cold. `cargo_target` hands the run one folder of a small
per-repository pool under `<cache>/<repository>/`, as `CARGO_TARGET_DIR`.
Cargo's fingerprints decide what to rebuild, and a fresh worktree's sources
are newer than any recorded build, so the repository's own crates compile
again and only unchanged dependencies are reused. A folder serves one gate
at a time, held by `flock` for the whole run: cargo's own lock covers a
build, but cargo-nextest runs the test binaries after releasing it, so a
second gate's build could replace them mid-run. When every folder is held,
the run builds cold in its worktree, as before. The operator's own
`CARGO_TARGET_DIR` never reaches the check, and which folder a run took does
not bind its receipt: the folder is a cache, not an input.

A warm run also gets `CARGO_INCREMENTAL=0` (`WARM_ENVIRONMENT`), and a cold one too (sd:11186). Cargo
prunes nothing in these folders, and each gate still adds about 0.26 GB to
the one it takes. So the gate bounds the whole cache (sd:2598): once it holds
its folder, `prune` removes the least recently used free folders, any
repository's, until the cache fits `sd.gate_cache_gb`. A folder another gate
holds is skipped, since removing it needs its lock; the gate's own folder
goes last, before its run starts. A pruned folder costs its next gate one
cold build, and the gate names each one on stderr.

The gate's worktree is housekeeping of the same kind (sd:2739). A killed gate
never runs the `finally` that removes it, so its entry stays registered.
`worktree_place` names each gate's temporary folder after its pid, and first
removes every gate worktree whose named process is gone. Only a worktree
named `tree` in a folder `sd-local-gate-<pid>-<suffix>` directly in the temp
dir counts as a gate's: a checkout elsewhere with a like name is never touched.
A live gate's worktree stays; so does a folder from before this rule. The
dead gate's whole folder goes with its worktree, the check's `TMPDIR` included (sd:3032).
The same start removes what a run outside the gate left in the temp dir (`reap_temporary`): an sd folder whose
named pid is gone. Nothing goes by age, so every other entry stays; macOS purges those.

On the hub the gate's folder goes on the RAM disk once it is ready (`sd_tmpdisk`, sd:7557), and the check's
`TMPDIR` with it. A gate start then cleans both places: the disk, and the inherited temp dir that older gates
and runs used. A commit that tracks a `Cargo.toml` goes there only with `sd_tmpdisk.RUST_FREE` free, and else
stays off it, even from a temp dir on it: with no warm folder free its build goes cold into the worktree's
`target/`, about 4.5 GB (sd:10972). A commit that tracks a Dockerfile or a compose file never goes there:
Docker Desktop's VM keeps handles to the paths its check bind-mounts, so the disk could not detach (sd:13435).
Off the disk, a temp dir too long for a unix socket, as launchd's is, gives way to `/tmp` (sd:16257).
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import os
import pathlib
import re
import shutil
import sys
import tempfile
from typing import Iterator, Mapping, TextIO, TypedDict

import sd_gate_slots
import sd_lib
import sd_tmpdisk

#: Where the gate keeps its build caches; unset reads `${XDG_CACHE_HOME:-~/.cache}/sd/gate`.
CACHE_VARIABLE = "SD_GATE_CACHE_DIR"
#: How many warm Rust build folders one repository keeps; 0 switches the cache off.
CARGO_TARGETS_VARIABLE = "SD_GATE_CARGO_TARGETS"
#: The floor: one merge lane per repository, plus one review gate beside it; the gate slots raise it.
DEFAULT_CARGO_TARGETS = 2
#: Set for every Rust gate, warm or cold (sd:11186). Each gate's worktree is new, so rustc's incremental sessions never pay off, and on
#: macOS they and their session-named object files grew a folder by about 4 GB a gate; 0.26 GB without.
WARM_ENVIRONMENT = {"CARGO_INCREMENTAL": "0"}
#: The cache's bound in gigabytes for one run; `sd.gate_cache_gb` sets it for the machine, and 0 is no bound.
CACHE_GB_VARIABLE = "SD_GATE_CACHE_GB"
#: Two folders of the one Rust repository gated here measured 9 GB cold and about 18 GB after five builds.
DEFAULT_CACHE_GB = 40
GIB = 1024 ** 3
#: A gate's temporary folder: this prefix, then the pid of the gate that owns it, then `-` (sd:2739).
GATE_PREFIX = "sd-local-gate-"
#: The whole folder name `tempfile` makes from that prefix; nine digits keep a pid within `os.kill`'s range.
GATE_FOLDER = re.compile(r"sd-local-gate-([0-9]{1,9})-[a-z0-9_]+")
#: A file name that marks a head whose check may bind-mount its tree into Docker: Docker Desktop's VM then
#: keeps handles to the deleted paths, and the RAM disk can never detach (sd:13435).
DOCKER_FILE = re.compile(r"Dockerfile(?:\.[^/]+)?|[^/]+\.Dockerfile|(?:docker-)?compose(?:\.[^/.]+)*\.ya?ml")
#: The check's own `TMPDIR`, beside the gate's worktree: the gate's cleanup removes what the check's tests leave (sd:3032).
#: One letter, so a socket under it fits macOS's path cap (sd:3086); `sd_tmpdisk.LONGEST` counts on it.
TEMPORARY = "t"
#: An sd folder that names its owner's pid; it goes once the pid is gone. `sd_tmpdisk` holds the one pattern.
OWNED = sd_tmpdisk.OWNED


def running(pid: int) -> bool:
    """Whether a process `pid` exists; one owned by another user does."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def reap_temporary(temporary: pathlib.Path, *, owners: bool = True) -> int:
    """Remove the user's entries directly in `temporary` that are `OWNED` by a dead pid; how many went.

    Age proves nothing: a live process or the operator may still read an old entry (sd:3032 review). A dead gate's
    folder counts too: its worktree was another repository's, so `worktree_place` never saw it. `owners=False`
    skips the owner check, for the RAM disk: it mounts with ownership off, so its owner reads whatever the
    volume's owner is, not who made the entry (sd:7557).
    """
    try:
        entries = list(os.scandir(temporary))
    except OSError:
        return 0
    removed = 0
    for entry in entries:
        owned = OWNED.fullmatch(entry.name)
        if not owned or running(int(owned[1])):
            continue
        try:
            status = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if owners and status.st_uid != os.getuid():
            continue
        if entry.is_dir(follow_symlinks=False):
            shutil.rmtree(entry.path, ignore_errors=True)
        else:
            with contextlib.suppress(OSError):
                os.unlink(entry.path)
        removed += not os.path.lexists(entry.path)
    return removed


class Place(TypedDict):
    """`tempfile.TemporaryDirectory`'s keywords for a gate's folder."""

    dir: str | None  # None: `tempfile`'s default
    prefix: str


def worktree_place(root: pathlib.Path, head: str) -> Place:
    """`tempfile`'s `dir` and `prefix` for this gate's temporary folder, after removing `root`'s gate worktrees
    whose gate process is gone and the temp dirs' leftovers (`reap_temporary`).

    The folder goes on the RAM disk when `sd_tmpdisk` reads it ready, and when `head` may track a `Cargo.toml`
    only with room for a cold `target/`; a read of `head` that fails counts as one that does. Such a head on a
    disk without that room, a head that may track a Dockerfile or compose file (`DOCKER_FILE`, sd:13435), or a
    disk not ready, never goes on the disk,
    even from a temp dir that lies on it (`gate_temporary`). Both places are cleaned first, the inherited one too
    (older gates and runs left their folders there), and the disk whatever its free space (`reap_places`).
    """
    inherited = str(pathlib.Path(tempfile.gettempdir()).resolve())
    listed = sd_lib.git_output(["ls-tree", "-r", "-z", "--name-only", head], root)
    names = {pathlib.PurePosixPath(name).name for name in (listed or "").split("\0") if name}
    rust = listed is None or "Cargo.toml" in names
    docker = listed is None or any(DOCKER_FILE.fullmatch(name) for name in names)
    places = [pathlib.Path(place) for place in sd_tmpdisk.reap_places(inherited)]
    for temporary in places:
        if removed := reap_temporary(temporary, owners=not sd_tmpdisk.within(temporary)):
            print(f"sd gate: removed {removed} temp entries from {temporary} (sd:3032)", file=sys.stderr)
    resolved = {place.resolve() for place in places}
    listing = sd_lib.git_output(["worktree", "list", "--porcelain"], root) or ""
    for line in listing.splitlines():
        tree = pathlib.Path(line.removeprefix("worktree "))
        named = GATE_FOLDER.fullmatch(tree.parent.name)
        if line.startswith("worktree ") and named and tree.name == "tree" \
                and tree.parent.parent.resolve() in resolved and not running(int(named[1])):
            sd_lib.git_output(["worktree", "remove", "--force", str(tree)], root)
            shutil.rmtree(tree.parent, ignore_errors=True)  # and the check's `TMPDIR` beside it (sd:3032)
    # Placed after the reap, so the room it freed counts; a Rust head needs room for a cold `target/` (sd:10972).
    # A Docker head stays off the disk whatever its room: its bind mounts pin the disk (sd:13435).
    place = sd_tmpdisk.off_disk(inherited) if docker else sd_tmpdisk.gate_temporary(inherited, rust=rust)
    return {"dir": place, "prefix": f"{GATE_PREFIX}{os.getpid()}-"}


def gate_folder(root: pathlib.Path, head: str) -> tempfile.TemporaryDirectory[str]:
    """The gate's temporary folder at `worktree_place`, off the disk when placing it there fails (sd:11002), and
    with room for a unix socket's path (`socket_room`, sd:16257).

    It takes the user's own group, and what the check makes in it inherits that: macOS gives a new folder its
    parent's group, `/tmp`'s is `wheel`, and outside its groups a user's `chmod` drops the setgid bit (sd:16380).
    """
    place = worktree_place(root, head)
    inherited = str(pathlib.Path(tempfile.gettempdir()).resolve())

    def make(folder: str | None) -> tempfile.TemporaryDirectory[str]:
        made = tempfile.TemporaryDirectory(dir=sd_tmpdisk.socket_room(folder), prefix=place["prefix"])
        os.chown(made.name, -1, os.getegid())
        return made

    return sd_tmpdisk.placed(make, place["dir"], inherited)


def check_temporary(parent: str) -> str:
    """The check's `TMPDIR`, made empty in the gate's folder `parent` (sd:3032)."""
    (folder := pathlib.Path(parent) / TEMPORARY).mkdir()
    return str(folder)


def cache_root(environ: Mapping[str, str]) -> pathlib.Path:
    """The folder that holds every repository's gate build cache."""
    if named := environ.get(CACHE_VARIABLE):
        return pathlib.Path(named)
    cache = environ.get("XDG_CACHE_HOME") or str(pathlib.Path(environ.get("HOME", "~")).expanduser() / ".cache")
    return pathlib.Path(cache) / "sd" / "gate"


def cargo_pool(environ: Mapping[str, str]) -> int:
    """The pool size `SD_GATE_CARGO_TARGETS` names; a value that is not a count switches the cache off.

    Unset, one folder per gate slot and at least two: a gate past the pool builds cold in its worktree, and
    on the gate RAM disk a cold Rust build filled the volume (sd:11450).
    """
    text = environ.get(CARGO_TARGETS_VARIABLE)
    if text is None:
        try:
            slots, _ = sd_gate_slots.configured(environ, sd_lib.core_setting("gate_slots", dict(environ)))
        except (ValueError, sd_lib.ConfigError):
            slots = 0
        return max(DEFAULT_CARGO_TARGETS, slots)
    return int(text) if text.isascii() and text.isdigit() else 0


def cache_bound(environ: Mapping[str, str]) -> int:
    """The cache's bound in bytes: `SD_GATE_CACHE_GB`, then `sd.gate_cache_gb`, then 40 GB; 0 is no bound."""
    text = environ.get(CACHE_GB_VARIABLE)
    if text is None:
        try:
            text = sd_lib.core_setting("gate_cache_gb", dict(environ))
        except sd_lib.ConfigError:
            text = None
    try:
        return int(float(text) * GIB) if text is not None else DEFAULT_CACHE_GB * GIB
    except ValueError:
        return DEFAULT_CACHE_GB * GIB


def folder_bytes(folder: pathlib.Path) -> int:
    """The bytes of every file under `folder`."""
    total = 0
    for base, _, names in os.walk(folder):
        for name in names:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(base, name)).st_size
    return total


def folder_lock(folder: pathlib.Path) -> pathlib.Path:
    """The lock file that guards a warm folder; its mtime is the folder's last use."""
    return folder.parent / f"{folder.name}.lock"


def last_used(folder: pathlib.Path) -> float:
    """When a gate last took `folder`; never, for a folder without its lock file."""
    try:
        return folder_lock(folder).stat().st_mtime
    except OSError:
        return 0.0


def hold_unless_held(path: pathlib.Path) -> TextIO | None:
    """An open handle holding `path`'s lock, or None when another gate holds it."""
    handle = open(path, "a")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def prune(root: pathlib.Path, held: pathlib.Path, bound: int) -> list[tuple[pathlib.Path, int]]:
    """Remove the least recently used free folders under `root` until it fits `bound` bytes; `held` goes last.

    The caller holds `held`'s lock. Every other folder is removed only under its
    own lock, so a folder another gate is using stays. 0 is no bound.
    """
    if bound <= 0:
        return []
    sizes = {folder: folder_bytes(folder) for folder in root.glob("*/cargo-target.*") if folder.is_dir()}
    total = sum(sizes.values())
    order = sorted((folder for folder in sizes if folder != held), key=last_used)
    pruned: list[tuple[pathlib.Path, int]] = []
    for folder in order + ([held] if held in sizes else []):
        if total <= bound:
            break
        handle = None if folder == held else hold_unless_held(folder_lock(folder))
        if folder != held and handle is None:
            continue
        shutil.rmtree(folder, ignore_errors=True)
        if handle is not None:
            handle.close()
        total -= sizes[folder]
        pruned.append((folder, sizes[folder]))
    return pruned


def uses_cargo(tree: pathlib.Path) -> bool:
    """Whether the commit tracks a `Cargo.toml`, at the top or below it."""
    listed = sd_lib.git_output(["ls-files", "-z", "--deduplicate", "--", "*Cargo.toml"], tree) or ""
    return any(pathlib.PurePosixPath(name).name == "Cargo.toml" for name in listed.split("\0") if name)


@contextlib.contextmanager
def cargo_target(root: pathlib.Path, tree: pathlib.Path, environ: Mapping[str, str]) -> Iterator[str | None]:
    """The first free warm build folder of `root`'s repository, held until the block ends; None for a cold build.

    None when `tree` tracks no `Cargo.toml`, the pool is 0, every folder is
    held by another gate, or the cache cannot be made. The repository is named
    by its git common directory, so every worktree of one repository shares
    the pool.
    """
    pool = cargo_pool(environ)
    if pool <= 0 or not uses_cargo(tree):
        yield None
        return
    common = sd_lib.git_output(["rev-parse", "--path-format=absolute", "--git-common-dir"], root) or str(root)
    common_path = pathlib.Path(common).resolve()
    name = common_path.parent.name if common_path.name == ".git" else common_path.name
    folder = cache_root(environ) / f"{name}-{hashlib.sha256(str(common_path).encode()).hexdigest()[:12]}"
    held = None
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for number in range(1, pool + 1):
            if (handle := hold_unless_held(folder / f"cargo-target.{number}.lock")) is not None:
                held = handle, folder / f"cargo-target.{number}"
                break
    except OSError:
        held = None
    if held is None:
        yield None
        return
    handle, target = held
    try:
        report_pruned(target, environ)
        yield str(target)
    finally:
        handle.close()


def report_pruned(target: pathlib.Path, environ: Mapping[str, str]) -> None:
    """Mark `target` used, bound the cache around it, and name each pruned folder on stderr."""
    try:
        os.utime(folder_lock(target))
        bound = cache_bound(environ)
        for folder, size in prune(target.parent.parent, target, bound):
            print(f"sd gate: pruned {folder} ({size / GIB:.1f} GB, least recently used) to keep the gate cache "
                  f"under {bound / GIB:g} GB (sd.gate_cache_gb)", file=sys.stderr)
    except OSError as error:
        print(f"sd gate: cache not pruned: {error}", file=sys.stderr)


@contextlib.contextmanager
def cargo_environment(root: pathlib.Path, tree: pathlib.Path, env: Mapping[str, str]) -> Iterator[dict[str, str]]:
    """`env`, plus `CARGO_TARGET_DIR` naming the folder `cargo_target` holds for the block, when it holds one.

    A cold build of a tree that tracks a `Cargo.toml` gets `WARM_ENVIRONMENT` too: its worktree is as new as a
    warm one's, and on the 20 GiB gate disk its incremental cache hit ENOSPC (sd:11186).
    """
    with cargo_target(root, tree, env) as target:
        if target:
            yield {**env, "CARGO_TARGET_DIR": target, **WARM_ENVIRONMENT}
        else:
            yield {**env, **WARM_ENVIRONMENT} if uses_cargo(tree) else dict(env)
