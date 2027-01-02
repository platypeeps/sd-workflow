"""Build run dispatch: the lane watch, the sweep, the dispatch tick, the spawn, the log archive and
the builder's environment.

Part of `build_run`, split by verb (pack sd:11310); it imports `build_run_judge` only.
"""

from __future__ import annotations

import contextlib
import functools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any, Callable

from . import (
    build,
    contributions,
    draft,
    hub,
    paths,
    reads,
    remote,
    repos,
    runner_journal,
)
from .build import Probe
from .build_run_judge import (
    Unread,
    _read,
    holds_on,
    kept_files,
    put_back,
    remove_unheld,
)
from .database import local_path, transaction
from .errors import SdDbError
from .workflow import WorkflowError
from .writes import add_note, record_state, resolve_state

#: The pack checkout this module runs from: its `dashboard/dashboard.sh` is the health check.
PACK = Path(__file__).resolve().parents[2]
#: The `heartbeat` state row the tick writes first; a satellite's tick writes `<key>@<host>` (pack sd:7933).
HEARTBEAT = build.HEARTBEAT
#: The lane entry states that end an `enqueued` run without a merge: the lane's `BLOCKED` ends, which
#: `lane retry` queues again (`prepared` is a merge the lane refused), and a cancel.
LANE_ENDED = ("failed", "skipped", "prepared", "cancelled")
#: How a supervisor hands its state to the image it execs: the child it keeps, and what the next walk needs.
RESUME_ENV = "SD_BUILD_RESUME"


def resume_state(ident: str) -> dict | None:
    """What an earlier image of this process handed over for run `ident`; None for anything else (pack sd:8182)."""
    raw = os.environ.get(RESUME_ENV)
    try:
        state = json.loads(raw) if raw else None
    except ValueError:
        return None
    if not isinstance(state, dict) or state.get("run") != ident or state.get("pid") != os.getpid():
        return None
    return state


def lane_entry(ship: list[str], cwd: Path | str, items: Collection[int], *, branch: str | None = None,
               env: dict | None = None, branchless: bool = True) -> dict | None:
    """The newest lane entry of any of `items` by enqueue order, from `sd-ship lane list`; None when there is none.

    Any member: the entry's item is the first member the branch delivers. With `branch`, only that branch's
    entries: a rebuild of a lane-failed bundle shares its items, and can share its head, with the failed
    branch's entry (review of build/sd-1808). A row that names no branch, an earlier version's import, counts
    unless `branchless` is False: a rebuild's own entry always names its branch, so a branchless one at its head
    is the failed bundle's, never its own (sd:10960).
    """
    try:
        answer = json.loads(_read([*ship, "-C", str(cwd), "lane", "list"], env=env))
    except ValueError:
        raise Unread("sd-ship lane list answered no JSON") from None
    entries = answer.get("entries") if isinstance(answer, dict) and answer.get("ok") else None
    if not isinstance(entries, list):
        raise Unread("sd-ship lane list gave no entries")
    mine = [row for row in entries if isinstance(row, dict) and row.get("item") in items
            and (branch is None or (branchless and not row.get("branch")) or row.get("branch") == branch)]
    return max(mine, key=lambda row: row.get("enqueue_seq") or 0) if mine else None


def _lead_item(connection, ident: str) -> tuple[int, list[int]]:
    members = build.run(connection, ident)["members"]
    return members[0]["item"], [member["item"] for member in members[1:]]


def watch(connection, *, lane: Callable[[dict, list[int]], dict | None], probe=Probe,
          hosts: Collection[str | None] | None = None, only: Collection[str] | None = None) -> list[dict]:
    """Step 7's start: each open `enqueued` run whose lane entry merged moves to `cleaning`; one whose entry
    failed, was skipped or was cancelled ends `lane_failed`. An unread lane changes nothing this tick.
    One that failed only on prepare's merge of main also goes back to its builder (`build.lane_failed`, sd:6940).

    A merged or failed run moves only once `verdict` reads its last supervisor and child gone, so the fresh
    supervisor or rebuild never shares the worktree. Only the runs of `hosts`
    (`build.lane_hosts` when None) are watched: another host's lane and pids
    are that host's to read (pack sd:7933). `only` narrows it to those run ids (`settle_pressed`).
    """
    moved = []
    for row in build.open_runs(connection, build.lane_hosts(connection) if hosts is None else hosts):
        if row["step"] != "enqueued" or row["outcome"] is not None or (only is not None and row["id"] not in only):
            continue
        url = build.draft_pull(row)
        if url is not None:
            # An unmanaged repository's draft pull request: the owners merge it, and the contribution
            # observation of its url says when (pack sd:7868). The lane holds nothing of it.
            status = pull_state(connection, url)
            if status == "merged" and build.verdict(row, probe=probe)[0] == build.GONE:
                if build.pull_merged(connection, row, url):
                    moved.append({"run": row["id"], "step": "cleaning"})
            elif status == "closed" and build.verdict(row, probe=probe)[0] == build.GONE:
                if build.lane_failed(connection, row, f"{build.DRAFT_PULL}{url} was closed without a merge"):
                    moved.append({"run": row["id"], "outcome": "lane_failed"})
            continue
        delivered = [member["item"] for member in build.run(connection, row["id"])["members"]
                     if member["status"] == "done"]
        try:
            entry = lane(row, delivered)
        except Unread:
            continue
        status = entry.get("status") if entry else None
        # A tripped entry runs only once the lead releases it or splits the item: an end, not a wait, and no
        # rebuild, as its reason names no conflict (pack sd:13602).
        held = reads.breaker_hold(entry)
        if status == "merged" and build.verdict(row, probe=probe)[0] == build.GONE:
            if build.merged(connection, row):
                moved.append({"run": row["id"], "step": build.run(connection, row["id"])["step"]})
        elif (entry is not None and (status in LANE_ENDED or held)
              and build.verdict(row, probe=probe)[0] == build.GONE):  # a rebuild must not share a live worktree
            reason = f"lane entry {entry.get('id')} {held}" if held else build.lane_said(entry)
            if build.lane_failed(connection, row, reason, entry=entry.get("id"), held=bool(held)):
                moved.append({"run": row["id"], "outcome": "lane_failed"})
    return moved


def settle_pressed(connection, items: Collection[int], *, lane: Callable[[dict, list[int]], dict | None],
                   press: Callable[[], Any], probe=Probe) -> tuple[list[dict], Any]:
    """A press's own settle of the unreleased runs that hold `items` (sd:13404), each as the next tick would:

    an `enqueued` run whose lane entry merged or ended moves (`watch`), and a held run whose groups read gone is
    released (`build._release`). A run whose supervisor or builder still lives, an unread lane and another host's
    run stay as they are, and the press's own check then refuses as before. What moved, as `watch` names it, and
    what `press` answered.

    The settle and `press` are one transaction, so a press that refuses undoes the settle with it (sd:14567).
    Each lane is read first, outside it: `sd-ship lane list` is another process, and no write lock waits on one.
    A run whose members moved since that read is unread, as `watch` takes it.
    """
    holding = {row["id"] for item in items for row in connection.execute(build._holding("?"), (item,))}
    if not holding:
        return [], press()
    hosts = build.lane_hosts(connection)
    read: dict[tuple[str, tuple[int, ...]], dict | None] = {}
    for row in build.open_runs(connection, hosts):
        if row["id"] in holding and row["step"] == "enqueued" and row["outcome"] is None:
            delivered = [member["item"] for member in build.run(connection, row["id"])["members"]
                         if member["status"] == "done"]
            with contextlib.suppress(Unread):
                read[(row["id"], tuple(delivered))] = lane(row, delivered)

    def known(row: dict, delivered: list[int]) -> dict | None:
        if (row["id"], tuple(delivered)) not in read:
            raise Unread("the lane was not read for these members")
        return read[(row["id"], tuple(delivered))]
    with transaction(connection):
        moved = watch(connection, lane=known, probe=probe, hosts=hosts, only=holding)
        for row in build.open_runs(connection, hosts):
            if row["id"] in holding and row["outcome"] in build.HELD and build._release(connection, row, probe=probe):
                moved.append({"run": row["id"], "released": True})
        return moved, press()


def pull_state(connection, url: str) -> str | None:
    """The state the contribution observer last read of `url` (`open`, `closed`, `merged`), or None unread."""
    try:
        observation = contributions.snapshot(connection, "github:" + url).get("observation")
    except WorkflowError:
        return None
    return observation.get("state") if isinstance(observation, dict) else None


def sweep(connection, *, git: Collection[str] = ("git",), hosts: Collection[str | None] | None = None) -> list[str]:
    """Remove each build worktree, and its branch, that no run owns any more once every item it names is done.

    A blocked or cancelled run keeps its worktree for Retry, and a later build
    may land the same items; the lane squash-merges, so the branch reads
    unpushed forever (pack sd:6909). Kept: an unreleased run on the path, an
    item of any run on it not done, a dirty or unread worktree, one holding an
    ignored or untracked file outside a `DISPOSABLE` cache, a `BUILD_OUTPUT`
    folder beside its manifest (sd:10830) or a path its repository declares
    generated (sd:10752, `kept_files`), a locked one, a
    live session other than a builder's. The paths removed.

    An item marked done is no proof its commits landed: a squash merge leaves
    no ancestry to check, and an item can be closed by hand. So the branch
    head is first kept at `refs/sd-swept/<branch>`, outside `refs/heads`, and
    a note on the lead item names it; a head that cannot be kept removes
    nothing. `git branch <name> refs/sd-swept/<name>` brings it back.

    Only the worktrees of `hosts`' runs (`build.lane_hosts` when None) are
    swept: a path another host's run names is on that host's disk (pack sd:7933).
    """
    hosts = build.lane_hosts(connection) if hosts is None else hosts
    rows = connection.execute(
        "SELECT runner_run.work_path, runner_run.repo, runner_run.branch, runner_run.session_id, runner_run.owner, "
        "runner_run.released_at, item.status, item.id AS item, "
        "build.id = runner_run.build AS lead FROM runner_run "
        "JOIN build ON build.id = runner_run.build OR build.parent = runner_run.build "
        "JOIN item ON item.id = build.item WHERE build.scope = ? AND runner_run.work_path IS NOT NULL",
        (build.SCOPE,)).fetchall()
    paths_: dict[str, dict] = {}
    for row in rows:
        if not build.mine(row, hosts):
            continue
        entry = paths_.setdefault(row["work_path"], {"repo": row["repo"], "branch": row["branch"], "keep": False,
                                                     "sessions": set(), "lead": row["item"]})
        entry["keep"] |= row["released_at"] is None or row["status"] != "done"
        entry["sessions"].add(row["session_id"])
        if row["lead"]:
            entry["lead"] = row["item"]
    removed = []
    for work, entry in paths_.items():
        # A run row that names no repository (early fleet runs, some plugin builds) cannot be put back or
        # removed through its checkout: leave its tree. paths.expand(None) raised on every tick (health
        # 2026-12-07), and no queued build started.
        if entry["keep"] or not entry["repo"]:
            continue
        repo = str(paths.expand(entry["repo"]))
        try:
            put_back(git, repo, work)  # a sweep that died mid-removal left the tree aside
        except Unread:
            continue
        if not Path(work).is_dir():
            continue
        if holds_on(connection, work, exclude=tuple(filter(None, entry["sessions"]))):
            continue
        generated = repos.generated_paths(connection, repo)
        try:
            if kept_files(git, work, generated=generated, build_output=True):
                continue
        except Unread:
            continue
        kept = f"refs/sd-swept/{entry['branch']}"
        try:
            head = _read([*git, "-C", work, "rev-parse", "--verify", "HEAD"]).strip()
            if head != _read([*git, "-C", repo, "rev-parse", "--verify", f"refs/heads/{entry['branch']}"]).strip():
                continue  # a detached HEAD off its branch: two heads to keep, so the sweep keeps both
            _read([*git, "-C", repo, "update-ref", kept, head])
        except Unread:
            continue
        try:
            if remove_unheld(connection, git, repo, work, exclude=tuple(filter(None, entry["sessions"])),
                             generated=generated, build_output=True):
                continue  # a session or a file came while the checks ran: the tree stays, its head at `kept`
        except Unread:
            continue
        removed.append(work)
        add_note(connection, entry["lead"], "comment",
                 f"Build worktree {work} swept: every item is done; its head {head[:12]} is kept at {kept}")
        try:
            _read([*git, "-C", repo, "branch", "-D", entry["branch"]])
        except Unread:
            pass  # the worktree is gone and the head kept; a branch left over costs nothing
    return removed


def dispatch(connection, *, owner: str, load: float | None, load_cap: float | None, interactive: list[dict] | None,
             spawn: Callable[[str], Any], lane: Callable[[dict, list[int]], dict | None], why: str = "",
             root: Path | None = None, probe=Probe, kill=build.kill_group) -> dict:
    """One tick: heartbeat, reap, watch the lane, sweep, claim, spawn; what each did.

    `load`, `load_cap` and `interactive` are read before the claim, outside
    the database; any unread (None) means no claim this tick, and `why` names
    it, as it names a reason the caller found (such as an unwritable log folder).

    Each step takes only this machine's runs and lanes (`build.lane_hosts`,
    pack sd:7933). Auto-pickup picks this host's lanes (sd:8393); its stop
    on blocks and the drafts run on the hub only.
    """
    hosts = build.lane_hosts(connection)
    hub = None in hosts
    # The beat carries why this tick claims nothing: the hub reads a satellite's beat as one that would claim a
    # press only when `why` is empty (`build.dispatcher_refusal`, review round 4).
    why = why or build.unread(load, load_cap, interactive) or (
        build.RESTORING if build.restoration_pending(connection) else "") or (
        build.rate_hold(connection) or build.limit_said(connection))
    record_state(connection, "heartbeat", key=HEARTBEAT if hub else f"{HEARTBEAT}@{build.this_host()}",
                 body={"pid": os.getpid(), "owner": owner, "why": why, "build": remote.build_digest(),
                       "load": build.over_load(load, load_cap) if not build.unread(load, load_cap, []) else ""})
    build.hold_unstarted(connection, hosts)  # before the reap, which would read a held run as lost (sd:16451)
    reaped = build.reap(connection, probe=probe, kill=kill, hosts=hosts)
    if hub:
        reaped += draft.reap(connection, probe=probe, kill=kill, hosts=hosts)
    moved = watch(connection, lane=lane, probe=probe, hosts=hosts)
    swept = sweep(connection, hosts=hosts)
    stopped = build.stop_on_blocks(connection) if hub else None
    # After the reap, which releases a capped run (sd:15113), and after the stop rule: the split cancels its
    # bundle's blocked rows, which hid a second blocked auto-pickup bundle from it (review of build/sd-4600).
    split = split_capped(connection, hosts)
    # A claim no build holds goes back to ready, for pickup or a press to take again (sd:11251).
    # So does a slice's item its run left blocked, once a hand enqueue merged it (sd:16349).
    released = build.release_stale_claims(connection) + build.ready_slices(connection) if hub else []
    picked: list[int] = []
    if not why:
        picked = build.pickup(connection, build.room(connection, load=load, load_cap=load_cap,
                                                     interactive=interactive, hosts=hosts))
    # One start per tick: the load read before the claim does not see a builder that starts in it, so a quiet
    # load let one tick start a bundle per repository, and the load went to 300 (pack sd:8747). The next tick
    # reads the load again.
    claimed: list[str] = []
    if not why:
        try:
            taken = build.claim(connection, owner=owner, load=load, load_cap=load_cap, interactive=interactive,
                                root=root, hosts=hosts)
        except build.BuildRefused as refusal:
            why, taken = str(refusal), None
        claimed += [taken["id"]] if taken else []
    drafted: list[str] = []
    if not why and hub:
        # A draft or design run takes what machine room the builds leave, and no repository slot, so it claims
        # beside a bundle in the same tick (sd:10096); one runs at a time, so a tick starts at most two.
        available = build.room(connection, load=load, load_cap=load_cap, interactive=interactive, hosts=hosts)
        taken = draft.claim(connection, owner=owner, available=available)
        drafted += [taken["id"]] if taken else []
    spawned, held = [], build.hold_unstarted(connection, hosts)  # the retry the reap opened (sd:16451)
    for row in [*build.open_runs(connection, hosts), *draft.open_runs(connection, hosts)]:
        if row["outcome"] is None and row["supervisor_pid"] is None and row["step"] != "enqueued" \
                and row["id"] not in held:
            spawn(row["id"])
            spawned.append(row["id"])
    return {"reaped": reaped, "split": split, "moved": moved, "swept": swept, "stopped": stopped, "released": released,
            "picked": picked, "claimed": claimed, "drafted": drafted, "spawned": spawned, "why": why}


def spawn(argv: list[str], *, log: Path) -> int:
    """Start a supervisor in a new session, out of the tick's process group; its pid."""
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "ab") as sink:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT,
                                   start_new_session=True, close_fds=True)
    return process.pid


def log_dir(log_root: Path, repo: str) -> Path:
    """`<root>/<repository>/build/`, the design's log folder, under the local or the bulk root."""
    return log_root / paths.expand(repo).name / "build"


def local_root(environ: dict | None = None) -> Path:
    """Where a live run writes its logs, `$XDG_STATE_HOME/sd/builds` on the system disk: the bulk root
    may be a network volume (pack sd:8246). `archive` moves an ended run's files to the bulk root."""
    env = os.environ if environ is None else environ
    state = env.get("XDG_STATE_HOME") or os.path.join(env.get("HOME") or os.path.expanduser("~"), ".local/state")
    return Path(state) / "sd" / "builds"


def resume_root(ident: str, bulk: Path) -> Path:
    """The log root for run `ident`'s supervisor: the one an earlier image of this process handed over, whose
    kept child still writes there; `bulk` for an image from before pack sd:8246, which named none; else local."""
    state = resume_state(ident)
    if state is None:
        return local_root()
    return Path(state["root"]) if state.get("root") else bulk


#: A file written this recently stays local: the supervisor may still print its last line.
ARCHIVE_SETTLE_SECONDS = 60


#: How long one tick waits on the bulk root's copies: a hung network mount must not hold dispatch.
ARCHIVE_DEADLINE_SECONDS = 20


#: The lock file under the local root that the one archive copier holds.
ARCHIVE_LOCK = ".archive.lock"


def _signature(stat: os.stat_result) -> tuple[int, int, int]:
    """What a local file's rewrite changes: its inode, size and mtime."""
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


def _same_copy(path: Path, target: Path) -> tuple[int, int, int] | None:
    """The signature of `path` when `target` is a finished copy of it, else None: a copy lands only by
    rename, and `copy2` keeps the size and mtime; two seconds of slack for a volume that stores coarse times.

    It stats the bulk root, so only the bounded copier calls it (sd:8826 lane round 1)."""
    try:
        source, copy = path.stat(), target.stat()
    except FileNotFoundError:
        return None
    if copy.st_size == source.st_size and abs(copy.st_mtime - source.st_mtime) <= 2:
        return _signature(source)
    return None


def _released(connection, path: Path) -> bool:
    """Whether every run that owns `path` ended and was released: all of the build's for its
    `sd-N.title`, `.body.md` or `.blockers.json` and for a run's `.review.out` or `.prior.out`, which a later
    run of the build reads back (`Supervisor.review_files`, pack sd:10236); else the run its name starts with."""
    owner = re.fullmatch(r"sd-(\d+)\.(?:title|body\.md|blockers\.json)", path.name)
    ident = path.name.split(".", 1)[0]
    lead = int(owner[1]) if owner else None
    if path.name in (f"{ident}.review.out", f"{ident}.prior.out"):
        row = connection.execute("SELECT build FROM runner_run WHERE id = ?", (ident,)).fetchone()
        lead = row[0] if row else None  # no such run: the query below finds none, and the file stays
    ended = "SELECT outcome IS NOT NULL AND released_at IS NOT NULL FROM runner_run WHERE "
    rows = connection.execute(ended + "build = ?", (lead,)) if lead is not None \
        else connection.execute(ended + "id = ?", (ident,))
    released = [row[0] for row in rows]
    # A usage limit or the stop releases its run and queues the bundle again: the resume reads these files locally
    # (`Supervisor.round_blockers`, the body), so they wait while the last run is that one (review of build/sd-1557).
    if lead is not None and released:
        last = connection.execute("SELECT outcome FROM runner_run WHERE build = ? ORDER BY run DESC LIMIT 1",
                                  (lead,)).fetchone()
        if last is not None and last[0] in build.QUEUED_AGAIN:
            return False
        # A failed or skipped lane entry hands the bundle back: `lane enqueue --build` and Fix read its title and
        # body, so they wait while its lead item is open (sd:12643); the merge or a cancel lets them go.
        if last is not None and last[0] == "lane_failed" and owner and connection.execute(
                "SELECT 1 FROM build JOIN item ON item.id = build.item WHERE build.id = ? "
                "AND item.status != 'done'", (lead,)).fetchone():
            return False
    return bool(released) and all(released)


class _ArchiveLocked(Exception):
    """`runner_journal.lock` refused the archive lock: held by a live copier when its cause is BlockingIOError."""


#: The copier the last `archive` in this process started; `archive_wait` gives it the rest of the tick.
_copier: threading.Thread | None = None


def archive_wait(seconds: float) -> None:
    """Wait up to `seconds` for this process's copier, once the tick closed its connection (sd:8339).

    The tick process kills the daemon copier when it exits, so without this wait a copy longer than
    `ARCHIVE_DEADLINE_SECONDS` never landed. A copy done in the wait is collected by the next tick.
    """
    if _copier is not None and seconds > 0:
        _copier.join(seconds)


def archive(connection, local: Path, bulk: Path, *, settle: float = ARCHIVE_SETTLE_SECONDS,
            deadline: float = ARCHIVE_DEADLINE_SECONDS) -> list[str]:
    """Move each file of an ended run from `local` to the same place under `bulk`; the new paths.

    `sd-<build>.title`, `.body.md` and `.blockers.json` move once every run of that build ended and was
    released and its last did not end at a usage limit or the stop, which resumes on them, as do a run's
    `.review.out` and `.prior.out`, which a resumed run of the build verifies (pack sd:10236); the rest once the
    run their name starts with was: an outcome alone leaves a blocked or abandoned run's
    groups alive until the reap releases it, and they may still write. A file no run owns, one written in the
    last `settle` seconds or one whose copy fails stays for a later tick.

    The copies run on a daemon thread the tick waits on for `deadline` seconds at most (sd:8275): a copy not
    done by then is left for a later tick. The rows then name the copy, in `log_path` and in every note body,
    run detail and build result that named the local file, before the local file goes.

    One copier at a time (sd:8275 lane round 1): the thread holds `ARCHIVE_LOCK` under `local` until it ends,
    and a tick that finds it held copies nothing, as a tick in another process does while an earlier one's
    copy still hangs. A copy goes to a name of its own and is renamed into place, so a late or failed copy
    never opens the archive itself; a copy an earlier tick finished is collected, not made again. A file
    with a killed copier's part file is copied after the others, so one too slow for any tick holds none.
    """
    pending, cutoff = [], time.time() - settle
    for path in sorted(local.glob("*/build/*")):
        if not _released(connection, path):
            continue
        try:
            if path.stat().st_mtime > cutoff:
                continue
        except OSError:
            continue
        pending.append((path, bulk / path.relative_to(local)))
    if not pending:
        return []
    held = contextlib.ExitStack()  # the copier thread closes it: the lock lasts as long as the copier
    try:
        held.enter_context(runner_journal.lock(local / ARCHIVE_LOCK, blocking=False, noun="build archive",
                                               error=_ArchiveLocked))
    except _ArchiveLocked as refused:
        if isinstance(refused.__cause__, BlockingIOError):
            return []  # an earlier copier still runs: it may hold any of these files open
        raise OSError(str(refused)) from refused
    copied: list[tuple[Path, Path, tuple[int, int, int]]] = []

    def copy() -> None:
        try:
            fresh, killed = [], []
            for path, target in pending:
                try:
                    if (signature := _same_copy(path, target)) is not None:
                        copied.append((path, target, signature))
                    elif any(target.parent.glob(f".{target.name}.*.part")):
                        killed.append((path, target))  # outlasted a tick: the others go first (sd:8339)
                    else:
                        fresh.append((path, target))
                except OSError:
                    continue
            for path, target in fresh + killed:
                part = target.with_name(f".{target.name}.{os.getpid()}.part")
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    for stale in target.parent.glob(f".{target.name}.*.part"):
                        stale.unlink(missing_ok=True)  # a killed copier's; the lock says none runs
                    before = _signature(path.stat())
                    shutil.copy2(path, part)
                    os.replace(part, target)
                    # The source's signature as the copy landed: the tick compares it locally (sd:8826).
                    signature = _same_copy(path, target)
                except OSError:
                    with contextlib.suppress(OSError):
                        part.unlink(missing_ok=True)
                    continue
                if signature == before:
                    copied.append((path, target, before))
                else:  # a source rewritten mid-copy: its torn copy goes, so no later `_same_copy` takes it (sd:8989)
                    with contextlib.suppress(OSError):
                        target.unlink(missing_ok=True)
        finally:
            held.close()

    global _copier
    worker = _copier = threading.Thread(target=copy, name="sd-build-archive", daemon=True)
    worker.start()
    worker.join(deadline)
    moved = []
    # A copy still running past the deadline is not in this snapshot; a later tick collects it.
    for path, target, signature in list(copied):
        old, new = str(path), str(target)
        # A retry may have started and rewritten a build's title or body since the scan (sd:8826).
        # The tick reads only the local file: a bulk root stat here ran outside the deadline (lane round 1).
        try:
            current = _signature(path.stat())
        except OSError:
            continue
        if not _released(connection, path) or current != signature:
            continue
        # The local file goes only after the rows name the copy: a failed write leaves it for the next tick.
        with transaction(connection):
            connection.execute("UPDATE runner_run SET log_path = ? WHERE log_path = ?", (new, old))
            for table, column in (("note", "body"), ("runner_run", "detail"), ("build", "result")):
                connection.execute(f"UPDATE {table} SET {column} = replace({column}, ?, ?) "
                                   f"WHERE instr({column}, ?) > 0", (old, new, old))
        try:
            path.unlink()
        except OSError:
            continue  # the rows name the copy; the next tick copies again and removes it
        moved.append(new)
    return moved


def _environ(environ: dict | None, ident: str) -> dict:
    # The supervisor's `git -C` calls and the builder start here: a hook's `GIT_DIR` would point them at its own
    # repository, not the run's worktree (pack sd:9709, round 26).
    env = paths.git_env(os.environ if environ is None else environ)
    # Machine hooks tell a headless builder from a session by this (pack sd:9715).
    env["SD_BUILD_RUN"] = ident
    # The token reaches the child's environment only: no row or log holds it.
    if env.get("CUSTOM_CLAUDE_CODE_OAUTH_TOKEN"):
        env["CLAUDE_CODE_OAUTH_TOKEN"] = env["CUSTOM_CLAUDE_CODE_OAUTH_TOKEN"]
    return env


#: What a builder's child gets beside `sd_registry.BASE_ENV` and the thread caps, each with its reason (sd:15148).
#: A key the dispatcher holds and this does not name stays with the dispatcher.
BUILDER_ENV = {
    "CLAUDE_CODE_OAUTH_TOKEN": "the login `claude` itself runs on",
    "SD_BUILD_RUN": "machine hooks and shell setup tell a builder by it",
    "SHELL": "the shell Claude Code runs a Bash call in",
    "LC_ALL": "the encoding a tool reads and writes text in",
    "LC_CTYPE": "the same, where only the character type is set",
    "SSH_AUTH_SOCK": "`git fetch` over ssh, for a fix that merges the base",
    "GIT_CONFIG_GLOBAL": "the git config that names the commit's author, where it is not the home's",
    "GIT_CONFIG_SYSTEM": "the same, for the system's git config",
    # The hub and the machine's settings: `sd task show` and `sd task note` read them.
    "XDG_CONFIG_HOME": "the folder of the `sd.*` settings",
    "XDG_STATE_HOME": "the folder of the receipts and the gate slots",
    "XDG_CACHE_HOME": "the folder of the gate cache",
    "SYSTEM_TOOLS_CONFIG": "the machine's private config folder, the leak guard's patterns in it",
    "SYSTEM_TOOLS_ROOT": "the system checkout",
    "SD_REPO_ROOT": "the folder of the checkouts",
    "ALL_PROXY": "a satellite's SOCKS way to the hub (`remote`)",
    "all_proxy": "the same, as the lower-case spelling",
    "NO_PROXY": "the hosts that way leaves out",
    "no_proxy": "the same, as the lower-case spelling",
    # A builder's own test run waits for a gate slot: it counts the slots every other run counts.
    "SD_GATE_SLOTS": "how many gates run at once",
    "SD_GATE_SLOTS_DIR": "where their locks are",
    "SD_GATE_LOAD_MAX": "the load that holds a start",
    "SD_GATE_SETTLE_SECONDS": "the time between two starts",
    # Claude Code's own telemetry (sd:6943). OTEL_EXPORTER_OTLP_HEADERS stays out: it carries a key.
    "CLAUDE_CODE_ENABLE_TELEMETRY": "the switch",
    "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA": "the switch for traces",
    "OTEL_RESOURCE_ATTRIBUTES": "the run and its items",
    "OTEL_EXPORTER_OTLP_ENDPOINT": "where it sends",
    "OTEL_EXPORTER_OTLP_PROTOCOL": "how it sends",
    "OTEL_LOGS_EXPORTER": "whether logs go",
    "OTEL_METRICS_EXPORTER": "whether metrics go",
    "OTEL_TRACES_EXPORTER": "whether traces go",
    "OTEL_LOG_USER_PROMPTS": "whether a log holds the prompt",
    "OTEL_LOG_TOOL_DETAILS": "whether a log holds a call's arguments",
    "OTEL_LOG_TOOL_CONTENT": "whether a trace holds a call's output",
    # Tools a repository's checks run.
    "UV_CACHE_DIR": "uv's cache, where it is not the default",
    "COREPACK_ENABLE_AUTO_PIN": "keeps corepack from writing a pin into package.json",
}


#: The test thread counts a builder's child gets at its cap (sd:10393): the gate's own (`CPU_VARIABLES`), pytest-xdist's
#: `-n auto`, and the pack's `run-tests.py` workers. Unity reads none, so the brief names its flag.
THREAD_VARIABLES = ("PYTEST_XDIST_AUTO_NUM_WORKERS", "TEST_WORKERS")


@functools.cache
def _gate_slots():
    """`lib/sd_pack/sd_gate_slots.py`, stdlib only, as the gate itself reads its thread caps."""
    import importlib.util  # noqa: PLC0415 - only a builder's spawn needs it
    spec = importlib.util.spec_from_file_location("sd_gate_slots", PACK / "lib" / "sd_pack" / "sd_gate_slots.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@functools.cache
def _pack_module(name: str):
    """A `lib/sd_pack/` module by its bare name; it imports its `bin/` siblings."""
    import importlib  # noqa: PLC0415 - only a spawn or a delivery needs one
    # `bin/` and `lib/sd_pack/`, where the helper modules moved (sd:11310).
    for folder in (str(PACK / "bin"), str(PACK / "lib" / "sd_pack")):
        if folder not in sys.path:
            sys.path.append(folder)
    return importlib.import_module(name)


def _ship_body():
    """The lane's own reader of a body's `Refs:` lines."""
    return _pack_module("sd_ship_body")


def builder_environment(env: dict) -> dict[str, str]:
    """`env` cut to what a builder's child needs, by the filter each reviewer's child passes through (sd:15148)."""
    registry = _pack_module("sd_registry")
    return registry.provider_environment(registry.Provider("claude", "", "", env=tuple(BUILDER_ENV)), env)


#: What a sandboxed builder reads beside its brief, so its report, a note on the item, names what was blocked.
SANDBOX_BRIEF = ("Your Bash commands run in a sandbox. A command it blocked says `Operation not permitted`, or "
                 "`deny network-outbound` and the host. In your report, list each command the sandbox blocked and the "
                 "file, host or program it needed, or say that it blocked none.")
#: How Claude Code says, before its first stream line, that `failIfUnavailable` stopped it.
SANDBOX_DOWN = "sandbox required but unavailable"


class SandboxUnread(Exception):
    """A setting the builder's sandbox needs did not read: unknown, never off."""


def builder_caches(env: dict) -> Path:
    """The folder of a sandboxed builder's pip and uv caches (sd:16880): the run's own, as one that could write the
    real caches could change what a session outside the sandbox installs. By its real path, as the sandbox judges it."""
    return Path(os.path.realpath(env.get("TMPDIR") or tempfile.gettempdir())) / f"sd-build-{env['SD_BUILD_RUN']}"


def sandbox_argv(env: dict, repo: str) -> list[str]:
    """The `claude` flags that sandbox a builder's shell commands while `sd.builder_sandbox` is on, else none (sd:15156).
    None for a `repo` that `sd.builder_sandbox_exempt` names (sd:16741): a key of `config.json`, as a sandboxed command
    can write the workflow database and would exempt itself there.

    Past the worktree and the temp folder, a command writes only what the builder's own steps need: the workflow
    database (`sd task note`), the gate's slot locks, without which its test runs ignore the machine's cap, and the
    RAM disk tests use. A satellite reaches its hub. The `standard` preset hides the SSH and AWS keys. Tests start
    servers on 127.0.0.1; Claude Code's one switch for that opens every local port, on macOS alone (sd:16661).

    pip and uv ask macOS to check a certificate, which the sandbox refuses (`OSStatus -26276`): each checks against
    its own bundled roots instead. Their `env` is here, not in the child's environment, which loses to `env` in
    `~/.claude/settings.json` (sd:16880).
    """
    lib = _pack_module("sd_lib")
    try:
        if lib.core_setting("builder_sandbox", env) != "on":
            return []
        if any(paths.same(repo, path) for path in (lib.core_setting("builder_sandbox_exempt", env) or "").split(",")):
            return []
        secrets, ram = lib.core_setting("secrets_file", env), lib.core_setting("tmp_disk", env)
        named = hub.read(env.get("HOME"))
        caches = builder_caches(env)
        caches.mkdir(mode=0o700, exist_ok=True)  # on Linux the sandbox opens only a path that exists
    except (lib.ConfigError, SdDbError, OSError) as error:
        raise SandboxUnread(f"the builder sandbox setting: {error}") from error
    store = str(local_path(env.get("HOME")))
    writes = [store, f"{store}-wal", f"{store}-shm", str(_gate_slots().directory(env)), str(caches),
              *([ram] if ram else [])]
    # A link's target: the sandbox judges a file by its real path.
    hidden = [{"path": os.path.realpath(os.path.expanduser(secrets)), "mode": "deny"}] if secrets else []
    box = {"enabled": True, "failIfUnavailable": True, "allowUnsandboxedCommands": False,
           "filesystem": {"allowWrite": writes},
           "credentials": {"preset": "standard", "files": hidden},
           "network": {"allowedDomains": [host for host in (named.host, named.address) if host] if named else [],
                       "allowLocalBinding": True}}
    installs = {"PIP_USE_DEPRECATED": "legacy-certs", "UV_SYSTEM_CERTS": "false",
                "PIP_CACHE_DIR": str(caches / "pip"), "UV_CACHE_DIR": str(caches / "uv")}
    return ["--settings", json.dumps({"sandbox": box, "env": installs}), "--append-system-prompt", SANDBOX_BRIEF]


def sandbox_down(errors: Path) -> str:
    """Claude Code's own line in a builder's stderr file saying its sandbox could not start, and the way on; else ""."""
    try:
        said = errors.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    at = said.find(SANDBOX_DOWN)
    return "" if at < 0 else (f": {said[at:].splitlines()[0][:300]}; repair it, or run "
                              "`sd config set sd.builder_sandbox off`")


#: The checkpoint key prefix of a round-cap split a run left for the dispatch tick, by run (sd:15113): its body
#: names the run's round-cap question and the members the cap does not name.
CAP_SPLIT = "build-cap-split:"


def split_capped(connection, hosts: Collection[str | None]) -> list[str]:
    """Each round-cap split a released run of this machine left (`FixSteps.capped_end`, sd:15113): the members
    the cap does not name leave the bundle in one drop and each builds alone, the capped ones on a new lead. The
    run's lease holds until the reap reads its supervisor gone, and a drop refuses a held run, so the tick runs it
    after the reap. Or the members whose rounds all met one file (`FixSteps.repeats`, sd:16342): the record's
    `design` holds the question each leaves on. Its record is resolved before the drop, so a stop or a second tick drops nothing twice; a
    refused drop leaves the question for the whole bundle, as before, and says why on the lead. The runs split."""
    split = []
    for row in connection.execute("SELECT id, key, body FROM state WHERE kind = 'checkpoint' AND resolved_at IS NULL "
                                  "AND substr(key, 1, ?) = ? ORDER BY id", (len(CAP_SPLIT), CAP_SPLIT)).fetchall():
        ident = row["key"][len(CAP_SPLIT):]
        ran = connection.execute("SELECT owner, outcome, released_at FROM runner_run WHERE id = ?",
                                 (ident,)).fetchone()
        if ran is not None and not build.mine(ran, hosts):
            continue  # its own host's tick drops it, where its worktree is
        if ran is not None and (ran["outcome"] is None or (ran["outcome"] == "blocked" and ran["released_at"] is None)):
            continue  # live, or held: `capped_end` records it before `finish` ends the run (sd:15193)
        try:
            body = json.loads(row["body"])
        except (TypeError, ValueError):
            body = None
        body = body if isinstance(body, dict) else {}
        question, items, design = body.get("question"), body.get("items"), body.get("design") or {}
        resolve_state(connection, row["id"])
        if ran is None or ran["outcome"] != "blocked" or not isinstance(question, int) \
                or not isinstance(items, list) or not items \
                or not all(isinstance(item, int) and not isinstance(item, bool) for item in items) \
                or not isinstance(design, dict) or not all(isinstance(text, str) for text in design.values()):
            continue
        # A member whose own question waits on the operator builds no fresh build: the queue refuses it, which
        # refused the whole split (lane review of build/sd-4589). The split's own question passes: the drop
        # resolves it. `drop_plan` sets aside one asked since the run's claim.
        held = build.own_asked(connection, items, "", question)
        items = [item for item in items if item not in held]
        if not items:
            continue
        on = connection.execute("SELECT item FROM note WHERE id = ?", (question,)).fetchone()
        drop = bundle_drop()
        try:
            drop.drop_item(connection, build, items[0], also=tuple(items[1:]), asked=question,
                           who=f"build run {ident}", design=design)
        except (drop.DropRefused, build.BuildRefused) as refused:
            if on is not None:
                names = ", ".join(f"sd:{item}" for item in items)
                # An answer given before the tick refuses the split too: then its ruling, not the question, holds.
                holds = ("holds the whole bundle" if build.cap_question(connection, question, on["item"], ident)
                         else "is answered: its ruling covers the whole bundle")
                add_note(connection, on["item"], "comment",
                         f"Build run {ident}: the round-cap split of {names} refused: {refused}. Question note "
                         f"#{question} {holds}"[:build.FINDING_MAX])
            continue
        split.append(ident)
    return split


@functools.cache
def bundle_drop():
    """`lib/sd_pack/sd_bundle_drop.py`, the bundle drop a round-cap split runs (sd:15113); beside `sd_ship_body`."""
    import importlib  # noqa: PLC0415 - only a round-cap split needs it
    _ship_body()  # puts `bin/` and `lib/sd_pack/` on the path
    return importlib.import_module("sd_bundle_drop")


def with_refs(body: str, items: Collection[int]) -> str | None:
    """`body` with `Refs:` lines for each of `items` no live one names yet, or None when an added line would
    name nothing (an unclosed fence or comment). Only a live line counts (ruling on sd:10379), and each added
    line keeps to the lane's line limit, or enqueue refuses the body (review of build/sd-1808)."""
    ship = _ship_body()
    missing = [item for item in dict.fromkeys(items) if item not in ship.referenced_ids(body)]
    if not missing:
        return body
    lines = ["Refs:"]
    for item in missing:
        if len(f"{lines[-1]} sd:{item}") > ship.LINE_LIMIT:
            lines.append("Refs:")
        lines[-1] += f" sd:{item}"
    body = body.rstrip("\n") + "\n\n" + "\n".join(lines) + "\n"
    return body if set(missing) <= ship.referenced_ids(body) else None


def thread_cap(env: dict, *, load: float | None, cores: int | None = None) -> int:
    """How many test threads one builder's child may start (sd:10393): no more than a gate holder's share of the
    cores, nor than the cores the five-minute `load` leaves idle, and at least one. On 2026-11-24 builders' own
    `cargo`, Unity and pytest runs, each on every core, drove the load to 104 on 16 cores while the gates kept to
    their caps. An unread `load` caps at the share alone."""
    gate = _gate_slots()
    cores = cores or os.cpu_count() or 1
    try:
        slots = gate.configured(env, gate.machine_settings(env)["gate_slots"])[0]
    except ValueError:  # a bad count caps no gate either
        slots = 0
    share = gate.cpu_share(slots, cores) if slots > 0 else cores
    idle = cores if load is None or not math.isfinite(load) else int(cores - load)
    return max(1, min(share, idle))


def _checks_environ(env: dict) -> dict:
    """A repo's own checks may fetch private release assets with GITHUB_TOKEN (sd:8506). Only they get it
    from the PAT: elsewhere gh and its credential helper would act as the PAT, not the gh login (sd:8515)."""
    if env.get("GITHUB_TOKEN") or not env.get("GITHUB_PERSONAL_ACCESS_TOKEN"):
        return env
    return {**env, "GITHUB_TOKEN": env["GITHUB_PERSONAL_ACCESS_TOKEN"]}


def target_kib(target: Path) -> int:
    """`du -sk` of `target`, bounded: the supervisor beats no heartbeat while it runs."""
    out = subprocess.run(["du", "-sk", str(target)], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                         timeout=build.STALE_SECONDS // 2, check=True).stdout
    return int(out.split()[0])
