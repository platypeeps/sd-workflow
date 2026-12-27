"""The Disk and Branches readers behind Health (sd:2202, sd:2204).

Both read this machine at request time and write nothing, as the other
Health readers do. Each runs inside one overall budget: a command that would
end past it is stopped, and the reader raises `reads.OverBudget`, which Health shows as the
area stopped rather than waited on. A partial walk is not the answer.

**Branches** (sd:2204) is the design's "merged but not deleted": the local
branches of each registered repository that `origin/HEAD` already contains,
`git for-each-ref --merged=refs/remotes/origin/HEAD refs/heads/`. The default
branch itself is left out. A merged branch checked out in a worktree is its
own list, because `git branch -d` refuses it. A repository with no
`origin/HEAD`, or one git cannot read, is named rather than read as clean.

**Merged worktrees** (sd:5105) are part of the Branches reading: a registered repository's linked worktree whose
`HEAD` is the head a lane entry merged from that worktree (`head`, or an older entry's `expected_head`). The lane
squash-merges, so `origin/HEAD` does not contain that head, and a fresh worktree at `origin/HEAD` is no evidence
of a merge: only the lane entry ties the tree to a merge. Each tree carries why it stays, or nothing when it can
go: a process with its working folder inside (one `lsof -a -d cwd -Fn`), uncommitted or untracked files, ignored
files other than build output and tool caches, or a branch other than the one the lane merged. A probe that gave
no answer is a reason to stay, never a pass.

**Disk** (sd:2202) is the design's "where the space went", in three parts:

- volume use from `df -kPl`, local file systems only, so a network mount
  that does not answer cannot hold the page: the data volume (`/` where
  there is no `/System/Volumes/Data`) and every volume under `/Volumes`;
- the folder sizes under each `storage|<path>` line of the
  `dashboard.disk_storage` setting row (sd:5109), one `du -k -d 1` per folder
  with what is left of the budget; a folder `du` could not finish is a row
  that says so, not a refusal of the area. A folder on a network mount
  (sd:5726: smbfs, nfs, afp, webdav, by one `mount`) gets no `du`, which
  ran past 120 s on an SMB share: one `df -kP <folder>` gives the share's
  use instead. A local folder's `df -kP` runs before its `du`, and its
  drive's use stands in when `du` does not finish (sd:5879). A folder whose
  `du` ran out at least half a read's time gets no `du` for
  `DU_RETRY_SECONDS`, which spent 6 s of each read, and its row says until
  when (sd:7898); one that could not start or was cut short is tried again
  on the next read. A mount table
  that did not answer measures no folder: none is known to be local;
- registered worktrees whose `HEAD` is in `origin/HEAD` and that still hold
  `target/`, `node_modules/` or `.venv/` (the 2026-09-25 rule: delete build
  output once the PR merges). Each such tree carries its `git status
  --porcelain`: only a clean one is offered for removal;
- the size of each registered worktree's build folder, merged or not
  (sd:16026), from one `du -k -s` per folder, beside the storage folders' reads,
  with what is left of the budget. A folder `du` did not measure is named, and one whose
  `du` ran out is paused as a storage folder is.

**Doctor** (sd:3393) is `machine-setup.sh doctor`, run as a child under the
collectors' `Budget`, which kills its whole process group at the deadline.
Its `ok`, `WARN`, `FAIL` and `--` lines are parsed as they are printed; an
exit or a last line the doctor does not end with is the area's error, so a
run that failed or was stopped never reads as clean.

**Revisions.** Each subject a cleanup acts on has a digest, `revision`, of
what the page showed: a checkout's registrations whose directory is gone,
a repository's merged branches and their tips, and the merged worktrees
with build output, each with its head and status. `health_cleanup` reads
the subject again at the write and refuses a digest that changed.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import shlex
import socket
import sqlite3
import stat
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from sd_db import checkouts, paths, reads, repos
from sd_db.build_run_judge import BUILD_OUTPUT, _declared
from sd_db.config import system_checkout
from sd_db.teammate import CLOSED

from . import documents

__all__ = ["BRANCH_SECONDS", "DISK_SECONDS", "DOCTOR_SECONDS", "DU_RETRY_SECONDS", "STORAGE_KEY", "branch_scan", "disk_scan", "doctor_scan",
           "merged_heads", "merged_tree_kept", "merged_worktrees", "parse_doctor", "parse_storage", "revision",
           "storage_list"]

#: Each reader's overall budget. Branches is two git calls per registered repository; Disk is df, a few git calls per repository and the du walks, which get what is left.
BRANCH_SECONDS = 8.0
DISK_SECONDS = 8.0
#: Threads one Branches walk runs its repositories' git calls on (sd:11201): 329 serial calls over 101 repositories
#: took 7.4 s idle on 2026-11-30, so under build load the serial walk never fit the budget.
WALK_WORKERS = 8
#: One command's own ceiling inside the budget.
COMMAND_SECONDS = 20.0
#: How long a storage folder whose du ran past the Disk budget is read by its drive's use alone (sd:7898). On a 2.1 TB
#: drive du never finished inside the budget, so each Disk read spent about 6 of its 8 seconds on a du it then killed.
DU_RETRY_SECONDS = 600.0
#: Each such folder's path, and the `time.monotonic()` reading when its du last ran past the budget.
_DU_OVERRAN: dict[str, float] = {}
#: The build output folders the 2026-09-25 rule names. Each is build output at a tree's top, or below it beside the
#: manifest that rebuilds it (`_disposable`); at any other place the name is the operator's own (sd:15861).
BUILD_DIRS = ("target", "node_modules", ".venv")
#: Ignored folders a merged worktree may hold at any depth and still be removed: tool caches, and a repository's check
#: virtualenv (sd:14555). Only as a folder: a file of such a name is data.
DISPOSABLE_FOLDERS = ("__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".venv-check")
#: The one file a merged worktree may hold at any depth and still be removed: Finder's own.
DISPOSABLE_FILES = (".DS_Store",)
#: A full object name, SHA-1 or SHA-256.
OBJECT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


class Walk:
    """Commands run inside one overall budget; past it, `reads.OverBudget` names what was stopped.

    Safe to share across threads: it holds no per-call state (sd:11201).
    """

    def __init__(self, within: float, noun: str):
        self.within, self.noun = within, noun
        self.stop = time.monotonic() + within
        self.refusal = f"{noun} ran past its budget of {within:g} seconds"

    def left(self) -> float:
        return self.stop - time.monotonic()

    def run(self, argv: list[str], *, spare: bool = False) -> subprocess.CompletedProcess | None:
        """The command's answer, or None when it could not answer.

        `spare` is for a command whose overrun is its own row: its timeout
        returns None and leaves the walk to say what it did not finish.
        """
        return self.attempt(argv, spare=spare)[0]

    def attempt(self, argv: list[str], *, spare: bool = False) -> tuple[subprocess.CompletedProcess | None, float | None]:
        """`run`'s answer and the timeout it used up, or None when it answered or could not start."""
        timeout = min(COMMAND_SECONDS, self.left())
        if timeout <= 0:
            raise reads.OverBudget(self.refusal)
        try:
            return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False), None
        except subprocess.TimeoutExpired:
            if not spare and self.left() <= 0:
                raise reads.OverBudget(self.refusal) from None
            return None, timeout
        except (OSError, subprocess.SubprocessError):
            return None, None

    def git(self, path: Path, *args: str) -> subprocess.CompletedProcess | None:
        return self.run(["git", "-C", str(path), *args])

    def lookup(self, key: str, read):
        """`read()`, a folder lookup in this process that no command's timeout ends, or None when it failed or gave no
        answer in half of what is left, so a stalled mount is one row and the rest of the walk has its time (sd:16018).

        While it is blocked, a later read of `key` answers None at once and starts no second thread (`_bounded`).
        """
        from .settings_screen import _bounded

        if self.left() <= 0:
            raise reads.OverBudget(self.refusal)
        name = f"{self.noun}: {key}"
        answer = _bounded({name: read}, self.left() / 2)[name]
        return None if isinstance(answer, Exception) else answer


def revision(subject) -> str:
    """The digest of what a row showed, the one the page sends back with a cleanup."""
    return hashlib.sha256(json.dumps(subject, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def registrations_revision(name: str, trees: list[dict]) -> str:
    """The `gone:<name>` row's subject: the checkout's registrations that are not live (gone or unreadable)."""
    return revision([f"gone:{name}", sorted([tree.get("name") or "", tree.get("path") or "", tree.get("branch") or "",
                                             tree["state"]] for tree in trees if tree["state"] != "live")])


def build_revision(merged: list[dict]) -> str:
    """Merged worktrees with build output: each path, head, status digest and folders."""
    return revision(sorted([tree["path"], tree["head"], hashlib.sha256(tree["status"].encode("utf-8")).hexdigest(),
                            list(tree["dirs"])] for tree in merged))


def _registered(connection: sqlite3.Connection, repo_paths: list[str] | None) -> list[str]:
    """The paths the caller read, or the registry's. Health reads it on its own thread and passes the paths."""
    return list(repo_paths) if repo_paths is not None else [row["path"] for row in repos.registered(connection)]


def _default(walk: Walk, path: Path) -> tuple[str, str | None]:
    """('ok', branch name) for a repository with origin/HEAD; ('no_default', None) or ('unread', None) otherwise."""
    found = walk.git(path, "symbolic-ref", "-q", "--short", "refs/remotes/origin/HEAD")
    if found is None or found.returncode not in (0, 1):
        return "unread", None
    if found.returncode == 1 or not found.stdout.strip():
        return "no_default", None
    return "ok", found.stdout.strip().split("/", 1)[-1]


def merged_branches(walk: Walk, path: Path) -> tuple[str, list[tuple[str, str, str]], list[tuple[str, str]]]:
    """('ok', deletable, checked out) for a repository with origin/HEAD, or ('no_default' | 'unread', [], []).

    A deletable branch is (name, committer date, tip); a checked-out one is (name, worktree path).
    """
    state, default = _default(walk, path)
    if state != "ok":
        return state, [], []
    refs = walk.git(path, "for-each-ref", "--merged=refs/remotes/origin/HEAD",
                    "--format=%(refname)%09%(committerdate:short)%09%(worktreepath)%09%(objectname)", "refs/heads/")
    if refs is None or refs.returncode != 0:
        return "unread", [], []
    deletable, checked_out = [], []
    for line in refs.stdout.splitlines():
        ref, date, tree, tip = (line.split("\t") + ["", "", ""])[:4]
        # The exact branch name: %(refname:short) prints heads/foo or refs/heads/foo when a tag or branch shares it.
        name = ref.removeprefix("refs/heads/")
        if not name or name == default:
            continue
        (checked_out.append((name, tree)) if tree else deletable.append((name, date, tip)))
    return "ok", deletable, checked_out


def branches_revision(key: str, deletable: list) -> str:
    """The `br:<key>` row's subject: the repository's deletable merged branches by name and tip.

    The row id is part of it: two clones with the same branches at the same tips must not share a revision.
    """
    return revision([f"br:{key}", sorted([name, tip] for name, _, tip in deletable)])


def _each(keys: list, read) -> list:
    """`read(key)` for each key on the walk's threads, in key order; a key the budget cut off answers OverBudget."""
    def one(key):
        try:
            return read(key)
        except reads.OverBudget as stopped:
            return stopped
    if not keys:
        return []
    with ThreadPoolExecutor(max_workers=min(WALK_WORKERS, len(keys))) as pool:
        return list(pool.map(one, keys))


def branch_scan(connection: sqlite3.Connection, *, within: float = BRANCH_SECONDS,
                repo_paths: list[str] | None = None, heads: dict | None = None) -> dict:
    """Each registered repository's local branches already in `origin/HEAD`, the repositories not read, and the
    worktrees the lane merged when `heads`, `merged_heads`' answer, is given: Health reads it on its own thread, since
    this walk runs on another and a sqlite connection belongs to the thread that opened it."""
    walk = Walk(within, "the merged-branch walk")
    # A repository registered for another machine has no folder here: nothing to read, not a git error.
    keys = [key for key in _registered(connection, repo_paths) if paths.disk(key).is_dir()]
    scan: dict = {"repos": 0, "merged": [], "no_default": [], "unread": [],
                  "worktrees": None if heads is None else merged_worktrees(walk, keys, heads)}
    # A repository the budget cut off is named in `unread`; the rest of the table shows what was read (sd:11201).
    # When the budget cut off every one, nothing was read: that is the walk's overrun, not a table.
    found = _each(keys, lambda key: merged_branches(walk, paths.disk(key)))
    if found and all(isinstance(read, reads.OverBudget) for read in found):
        raise reads.OverBudget(walk.refusal)
    for key, read in zip(keys, found, strict=True):
        path = paths.disk(key)
        state, deletable, checked_out = ("unread", [], []) if isinstance(read, reads.OverBudget) else read
        if state != "ok":
            scan[state].append(key)
            continue
        scan["repos"] += 1
        if deletable or checked_out:
            scan["merged"].append({"repo": key, "path": str(path), "deletable": [(name, date) for name, date, _ in deletable],
                                   "checked_out": checked_out, "revision": branches_revision(key, deletable)})
    return scan


def merged_heads(connection: sqlite3.Connection, *, exclude: tuple[str, ...] = ()) -> dict[tuple[str, str], dict]:
    """(resolved worktree, merged head) to the lane entry's item and branch, for each entry the lane merged.

    A body that is not a lane entry, or that names no full head, names no merge and is passed over. `held` says
    which live session on this machine holds the tree (pack sd:6683): the removal refuses such a tree, so the read
    keeps it too, on the caller's thread since the walk has no connection. A session in `exclude` holds nothing:
    `sd builds prune` names its own (sd:14659). `generated` is each repository's declared paths, read here for the
    same reason: `merged_worktrees` knows which repository a tree is in (sd:15821).
    """
    from sd_db import sessions
    from sd_db.ship import this_host

    host = this_host()
    generated = {row["path"]: repos.generated_paths(connection, row["path"]) for row in repos.registered(connection)
                 if '"generated"' in (row["declarations"] or "")}
    live = [session for session in sessions.live(connection)
            if session.get("machine") == host and session["session"] not in exclude]
    found = {}
    for _, _, body in reads.lane_entries(connection):
        try:
            entry = json.loads(body)
        except (TypeError, ValueError):
            continue
        if not isinstance(entry, dict) or entry.get("status") != "merged":
            continue
        head, tree, branch = entry.get("head") or entry.get("expected_head"), entry.get("worktree"), entry.get("branch")
        if isinstance(head, str) and OBJECT.fullmatch(head) and isinstance(tree, str) and tree.startswith("/"):
            key = sessions._key(tree)
            held = [session for session in live if any(isinstance(held, dict) and held.get("path") == key
                                                       for held in session.get("worktrees") or [])]
            found[(os.path.realpath(tree), head)] = {"item": entry.get("item"), "held": sessions.describe(held),
                                                     "branch": branch if isinstance(branch, str) else "",
                                                     "generated": generated}
    return found


def _cwds(walk: Walk) -> list[str] | None:
    """Every other process's working folder `lsof` can see, or None when it gave no answer.

    Leaves out this process and the lsof it ran (sd:12907): `sd-ship -C <tree> lane watch` works in the tree it
    reaps, so counting its own folder kept every merged tree it watched.
    """
    done = walk.run(["lsof", "-a", "-d", "cwd", "-FRcn"])
    if done is None or done.returncode not in (0, 1) or not done.stdout.strip():
        return None
    me, found, pid, parent, command = str(os.getpid()), [], "", "", ""
    for line in done.stdout.splitlines():
        field, value = line[:1], line[1:]
        if field == "p":
            pid, parent, command = value, "", ""
        elif field == "R":
            parent = value
        elif field == "c":
            command = value
        elif field == "n" and pid != me and not (parent == me and command == "lsof"):
            found.append(value)
    return found


#: How long the Health read reuses one working-folder listing (sd:11427): each macOS lsof walks every process.
CWDS_SECONDS = 60.0
#: The last answered listing, as [(monotonic time, cwds)]; a failed read is not kept.
_RECENT_CWDS: list[tuple[float, list[str]]] = []


def _recent_cwds(walk: Walk) -> list[str] | None:
    """`_cwds`, reused for `CWDS_SECONDS`. Only the read: Remove re-lists before it deletes."""
    if _RECENT_CWDS and time.monotonic() - _RECENT_CWDS[0][0] < CWDS_SECONDS:
        return _RECENT_CWDS[0][1]
    cwds = _cwds(walk)
    if cwds is not None:
        _RECENT_CWDS[:] = [(time.monotonic(), cwds)]
    return cwds


def _disposable(name: str, work: str | os.PathLike | None = None) -> bool:
    """Whether the ignored path `name`, as `git status` prints it (a folder ends in `/`), is build output or a cache.

    A folder's name answers, never the file's own but `DISPOSABLE_FILES` (sd:15861): `git worktree remove` deletes
    what this calls disposable, and a file named `target` is nobody's build. A cache folder counts at any depth. A
    `BUILD_DIRS` folder counts at the top of the tree, and below it only beside the manifest that rebuilds it
    (`build_run_judge.BUILD_OUTPUT`, read in the tree `work`): `notes/target/plan.md` and `exports/.venv/keys.json`
    are the operator's files.
    """
    parts = name.rstrip("/").split("/")
    folders = parts if name.endswith("/") else parts[:-1]
    if len(folders) < len(parts) and parts[-1] in DISPOSABLE_FILES:
        return True
    return any(part in DISPOSABLE_FOLDERS or part.endswith(".egg-info") or (part in BUILD_DIRS and (
        at == 0 or (work is not None and part in BUILD_OUTPUT and Path(work, *folders[:at], BUILD_OUTPUT[part]).is_file())))
        for at, part in enumerate(folders))


def busy(path: str, cwds: list[str] | None) -> str:
    """'' when no process `lsof` saw works in the tree at `path`; else why it stays. No answer keeps it."""
    if cwds is None:
        return "not known whether a process works in it: lsof gave no answer"
    real = os.path.realpath(path)
    found = next((cwd for cwd in cwds if cwd == real or cwd.startswith(real + os.sep)), None)
    return f"a process works in {found}" if found else ""


def _locked(path: str) -> str:
    """'' when the linked worktree at `path` carries no lock; else why it stays (sd:11318 review).

    Read from its git folder each time, not from the listing: Remove asks again before its first step, so a lock
    added after the read keeps the tree and both its branches, which `git worktree remove` would refuse too late.
    """
    try:
        pointer = Path(path, ".git").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return "its lock was not read: it has no .git file"
    if not pointer.startswith("gitdir: "):
        return "its lock was not read: its .git file names no git folder"
    gitdir = Path(path, pointer[len("gitdir: "):].strip())
    try:
        return "git worktree list shows it locked" if (gitdir / "locked").exists() else ""
    except OSError:
        return "its lock was not read"


def merged_tree_kept(walk: Walk, tree: dict, cwds: list[str] | None) -> str:
    """'' when a merged worktree can go; otherwise why it stays. A probe that gave no answer keeps it."""
    if tree["branch"] not in ("", tree["lane_branch"]):
        return f"it is on {tree['branch']}, not the merged branch {tree['lane_branch'] or '(none)'}"
    if kept := busy(tree["path"], cwds) or _locked(tree["path"]):
        return kept
    status = walk.git(Path(tree["path"]), "status", "--porcelain", "-z", "--ignored")
    if status is None or status.returncode != 0:
        return "its status was not read"
    for entry in filter(None, status.stdout.split("\0")):
        # The first entry that is not ignored answers, before a rename's second path could be read as an entry.
        if not entry.startswith("!! "):
            return "it has uncommitted or untracked files"
        if not (_disposable(entry[3:], tree["path"]) or _declared(entry[3:], tree.get("generated", ()))
                or _in_checkout(tree["path"], tree.get("main"), entry[3:])):
            return f"it holds ignored files that are not build output: {entry[3:]}"
    return ""


#: How many files of one ignored folder `_in_checkout` compares before it keeps the tree.
SAME_FILES = 500


def _same_bytes(left: str, right: str) -> bool:
    """Whether two files hold the same bytes, read now. Not `filecmp.cmp`: it keeps each answer keyed by size and
    mtime, so a file rewritten at one size and time read as the copy it was (sd:11318 review)."""
    with open(left, "rb") as one, open(right, "rb") as other:
        while True:
            a, b = one.read(65536), other.read(65536)
            if a != b:
                return False
            if not a:
                return True


def _in_checkout(work: str, checkout: str | None, name: str) -> bool:
    """Whether the ignored `name` in the worktree `work` is also, byte for byte, in the primary checkout `checkout`,
    another folder than `work` (sd:11318):
    a copy such as a docs/dashboard page the checkout holds the same loses nothing when the tree goes. A folder
    (`name/`) counts only when every file under it does. A symlink, a special file, a name that leaves either
    root, a folder over `SAME_FILES` files or a read that fails keeps the tree."""
    if not checkout or not name or name.startswith('"') or os.path.isabs(name):  # a quoted name is never matched
        return False
    try:
        # Every path is held to its resolved root, on both sides: a symlink at any level (the root, a parent
        # folder, the file) could make the two operands one file, the tree's only copy (sd:11318 review).
        here, there = os.path.realpath(work), os.path.realpath(checkout)
        if here == there:
            return False
        start = os.path.join(here, name.rstrip("/"))
        if os.path.realpath(start) != start:
            return False  # a symlink on the way, or `..`: the file is not where the name says
        if os.path.isdir(start):
            files = []
            for folder, dirs, names in os.walk(start):
                if any(os.path.islink(os.path.join(folder, d)) for d in dirs):
                    return False  # a linked folder is not walked, so what it holds was not compared
                files += [os.path.relpath(os.path.join(folder, n), here) for n in names]
                if len(files) > SAME_FILES:
                    return False
        else:
            files = [name]
        for relative in files:
            mine, theirs = os.path.join(here, relative), os.path.join(there, relative)
            if os.path.realpath(mine) != mine or os.path.realpath(theirs) != theirs:
                return False
            if not (os.path.isfile(mine) and os.path.isfile(theirs)) or os.path.samefile(mine, theirs):
                return False  # a special file, a missing one, or one inode under two names
            if not _same_bytes(mine, theirs):
                return False
    except (OSError, ValueError):
        return False
    return True


def worktrees_revision(trees: list[dict]) -> str:
    """The `wt:merged` row's subject: each merged worktree's path, head, branches and whether it can go."""
    return revision(["wt:merged", sorted([tree["path"], tree["head"], tree["branch"], tree["lane_branch"],
                                          not tree["kept"]] for tree in trees)])


def merged_worktrees(walk: Walk, keys: list[str], heads: dict) -> dict:
    """The registered repositories' linked worktrees at a head the lane merged, each with why it stays ('' to go)."""
    found, unread = [], []
    try:
        cwds = _recent_cwds(walk) if heads else None
    except reads.OverBudget:
        cwds = None
    listed_keys = keys if heads else []
    listings = _each(listed_keys, lambda key: _read_worktrees(walk, paths.disk(key)))
    for key, listed in zip(listed_keys, listings, strict=True):
        if listed is None or isinstance(listed, reads.OverBudget):
            unread.append(key)
            continue
        path = paths.disk(key)
        for tree in listed:
            entry = heads.get((os.path.realpath(tree["path"]), tree["head"]))
            if entry is None or not os.path.isdir(tree["path"]):
                continue
            found.append(({**tree, "repo": key, "repo_path": str(path), "item": entry["item"],
                           "lane_branch": entry["branch"], "generated": entry["generated"].get(key, ())}, entry))

    def kept(pair) -> str:
        tree, entry = pair
        return entry.get("held") or merged_tree_kept(walk, tree, cwds)

    # A tree whose status the budget cut off stays, and says why.
    trees = [{**tree, "kept": "its status was not read: the walk ran past its budget"
              if isinstance(why, reads.OverBudget) else why}
             for (tree, _), why in zip(found, _each(found, kept), strict=True)]
    return {"trees": trees, "unread": unread, "revision": worktrees_revision(trees)}


#: The storage folders' setting row (sd:5109).
STORAGE_KEY = "dashboard.disk_storage"


def storage_list(connection) -> tuple[str | None, str, str]:
    """`setting_rows.text` for the storage folders: their text, its source and why it was not read.

    On the caller's thread: a connection belongs to the thread that opened it, so Health reads this before the walk.
    """
    from . import setting_rows

    return setting_rows.text(connection, STORAGE_KEY)


def parse_storage(text: str) -> tuple[list[Path], list[str]]:
    """The `storage|<path>` folders, and one problem per line that is not one.

    `~` and `$HOME` expand; any other line is named, never guessed at.
    """
    roots, refused = [], []
    for number, line, _ in documents.pipe_lines(text):
        kind, _, value = line.partition("|")
        value = value.strip().replace("$HOME", "~", 1) if value.strip().startswith("$HOME") else value.strip()
        if kind.strip() != "storage" or not value:
            refused.append(f"line {number}: {line}")
            continue
        roots.append(Path(value).expanduser())
    return roots, refused


def _volumes(walk: Walk) -> list[dict]:
    done = walk.run(["df", "-kPl"])
    if done is None or done.returncode not in (0, 1) or not done.stdout.strip():
        raise ValueError("df -kPl gave no volume table")
    rows = []
    for line in done.stdout.splitlines()[1:]:
        fields = line.split()
        # A pseudo file system can print "-" for its sizes or its capacity: it is not a volume.
        if len(fields) < 6 or not all(field.isdigit() for field in (*fields[1:4], fields[4].rstrip("%"))):
            continue
        mount = " ".join(fields[5:])
        rows.append({"filesystem": fields[0], "size_kb": int(fields[1]), "used_kb": int(fields[2]),
                     "avail_kb": int(fields[3]), "capacity": int(fields[4].rstrip("%")), "mount": mount})
    data = any(row["mount"] == "/System/Volumes/Data" for row in rows)
    kept = [row for row in rows if row["mount"] == ("/System/Volumes/Data" if data else "/")
            or row["mount"].startswith("/Volumes/")]
    if not kept:
        raise ValueError("df -kPl listed no data volume")
    return kept


def _read_worktrees(walk: Walk, path: Path) -> list[dict] | None:
    """The repository's linked worktrees (the first entry is the checkout itself) with their HEAD and branch.

    None when git gave no list: that is not a repository with no linked worktrees.
    """
    listed = walk.git(path, "worktree", "list", "--porcelain")
    if listed is None or listed.returncode != 0:
        return None
    trees, current = [], {}
    for line in listed.stdout.splitlines() + [""]:
        if not line:
            if current:
                trees.append(current)
            current = {}
            continue
        key, _, value = line.partition(" ")
        current[key] = value
    # `main`: the primary checkout git lists first, whichever worktree `path` is (sd:11318 review).
    main = trees[0].get("worktree", "") if trees else ""
    return [{"path": tree["worktree"], "head": tree.get("HEAD", ""), "branch": tree.get("branch", "").removeprefix("refs/heads/"),
             "main": main} for tree in trees[1:] if tree.get("worktree")]


def _folder(path) -> bool | None:
    """Whether `path` is a folder here; None when the lookup itself failed (a permission error, a mount that is gone),
    which `is_dir` answers as no folder (sd:15893)."""
    try:
        return stat.S_ISDIR(os.stat(path).st_mode)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return None


def _built(tree: str) -> tuple[list[str], list[str]]:
    """The build folders in `tree`: each one's name, and the path of each that is no symlink. A caller bounds it (`Walk.lookup`)."""
    found = [name for name in BUILD_DIRS if os.path.isdir(os.path.join(tree, name))]
    return found, [folder for name in found if not os.path.islink(folder := os.path.join(tree, name))]


def build_output(walk: Walk, keys: list[str]) -> dict:
    """Registered worktrees merged into origin/HEAD that keep build output, each with its `git status --porcelain`.
    `unread` holds the worktrees whose merge or status git did not tell, `unread_repos` the repositories git or the
    folder lookup did not answer for, so nobody looked at their worktrees (sd:15893). `folders` holds every worktree's
    build folders, merged or not; a symlink is left out, as its space is another folder's.

    Each repository is read on the walk's threads (`_each`), as Branches reads them: in series the 329 git calls of 212
    repositories took 2 to 4.8 s of Disk's 8, which left du under the half of a read it needs to be paused (sd:15865).
    """
    folders: set[str] = set()  # a set: two registered checkouts of one repository list the same trees

    def one(key):
        path = paths.disk(key)
        checked, merged, unread = 0, [], []
        if (here := walk.lookup(str(path), lambda: _folder(path))) is None:
            return checked, merged, unread, [str(path)]
        if not here:
            # A repository registered for another machine has no folder here, as in `branch_scan`: nothing to check,
            # and not unread (closing review, sd:15862: 96 of the hub's 212 rows read as unread).
            return checked, merged, unread, []
        state, _ = _default(walk, path)
        if state != "ok":
            # A repository git did not answer for is not one with nothing to check (outside review, sd:15862): it joins
            # `unread_repos`. One with no origin/HEAD has no merged worktree to name, and stays silent.
            return checked, merged, unread, [str(path)] if state == "unread" else []
        trees = _read_worktrees(walk, path)
        if trees is None:  # git gave no list (closing review, sd:15862): not a repository with no linked worktree
            return checked, merged, unread, [str(path)]
        held = walk.lookup(f"worktrees of {path}", lambda: [
            (tree, *_built(tree["path"])) for tree in trees if os.path.isdir(tree["path"])])
        if held is None:
            return checked, merged, unread, [str(path)]
        for tree, found, own in held:
            checked += 1
            folders.update(own)
            if not found or not tree["head"]:
                continue
            ancestor = walk.git(path, "merge-base", "--is-ancestor", tree["head"], "refs/remotes/origin/HEAD")
            if ancestor is None or ancestor.returncode not in (0, 1):
                unread.append(tree["path"])
            elif ancestor.returncode == 0:
                status = walk.git(Path(tree["path"]), "status", "--porcelain")
                if status is None or status.returncode != 0:
                    unread.append(tree["path"])
                else:
                    merged.append({**tree, "repo": key, "dirs": found, "status": status.stdout})
        return checked, merged, unread, []

    checked = 0
    merged: list = []
    unread: list = []
    unread_repos: list = []
    for found in _each(keys, one):
        if isinstance(found, reads.OverBudget):
            raise found  # as the serial walk raised it: the Disk reading's overrun, not a shorter list
        checked, merged, unread, unread_repos = checked + found[0], merged + found[1], unread + found[2], unread_repos + found[3]
    return {"checked": checked, "merged": merged, "unread": unread, "unread_repos": unread_repos,
            "folders": sorted(folders), "revision": build_revision(merged)}


#: The file system types `mount` names for a network share (sd:5726): macOS's, then Linux's.
NETWORK_TYPES = frozenset({"smbfs", "nfs", "afpfs", "webdav", "cifs", "nfs4"})
#: One `mount` line: macOS's "<device> on <point> (<type>, ...)" or Linux's "<device> on <point> type <type> (...)".
MOUNT_LINE = re.compile(r"^.+? on (.+?) (?:type (\S+) \(|\((\w+)[,)])")


def _mounts(walk: Walk) -> dict[str, str] | None:
    """Each mount point's file system type, or None when `mount` gave no table: then no type is known."""
    done = walk.run(["mount"], spare=True)
    if done is None or done.returncode != 0:
        return None
    found = {}
    for line in done.stdout.splitlines():
        m = MOUNT_LINE.match(line)
        if m:
            # Linux writes a space or a tab in a mount point as an octal escape (\040); macOS writes it as it is.
            found[re.sub(r"\\([0-7]{3})", lambda o: chr(int(o.group(1), 8)), m.group(1))] = m.group(2) or m.group(3)
    return found or None


def _network(mounts: dict[str, str] | None, root: Path) -> tuple[str, str] | None:
    """(mount point, type) of the network mount that holds `root`, by its innermost mount point; None for a local one."""
    path = str(root)
    held = [point for point in (mounts or {}) if path == point or path.startswith(point.rstrip("/") + "/")]
    point = max(held, key=len, default=None)
    return (point, mounts[point]) if point and mounts[point] in NETWORK_TYPES else None


def _df(walk: Walk, root: Path, where: str) -> tuple[dict | None, str]:
    """The use of the file system that holds `root`, from one `df -kP`, or None and why it was not read."""
    done = walk.run(["df", "-kP", str(root)], spare=True)
    if done is None:
        return None, f"df did not finish inside the Disk budget on {where}"
    fields = (done.stdout.strip().splitlines() or [""])[-1].split()
    if done.returncode != 0 or len(fields) < 6 or not all(field.isdigit() for field in fields[1:4]):
        return None, (done.stderr.strip().splitlines() or [f"df exited {done.returncode} on {where}"])[-1]
    return {"mount": " ".join(fields[5:]), "size_kb": int(fields[1]), "used_kb": int(fields[2]),
            "avail_kb": int(fields[3])}, ""


def _share(walk: Walk, root: Path, mount: tuple[str, str]) -> dict:
    """A network folder's entry: the share's use from one `df -kP`, and no folders."""
    use, error = _df(walk, root, f"the {mount[1]} share")
    return {"root": str(root), "folders": [], "error": error, "network": use and {"type": mount[1], **use}}


def _du(walk: Walk, folder: str, *flags: str) -> tuple[subprocess.CompletedProcess | None, str]:
    """`du -k <flags> <folder>`, or None and why; one that ran out its time is paused for `DU_RETRY_SECONDS` (sd:7898)."""
    overran = _DU_OVERRAN.get(folder)
    if overran is not None and time.monotonic() - overran < DU_RETRY_SECONDS:
        until = time.time() + overran + DU_RETRY_SECONDS - time.monotonic()
        return None, f"du paused after an earlier overrun until {datetime.datetime.fromtimestamp(until).astimezone():%H:%M %Z}"
    done, expired = walk.attempt(["du", "-k", *flags, folder], spare=True)
    if done is not None:
        _DU_OVERRAN.pop(folder, None)
        return done, ""
    if expired is None:
        return None, "du could not run"
    # Only a du that had most of a read's time shows the folder is too big; one cut short by a
    # spent walk may finish on the next read (sd:7898 review).
    if expired >= min(COMMAND_SECONDS, walk.within) / 2:
        _DU_OVERRAN[folder] = time.monotonic()
    return None, "du did not finish inside the Disk budget"


def build_sizes(walk: Walk, folders: list[str]) -> dict:
    """Each worktree build folder's size, largest first, and each one not measured with why (sd:16026)."""
    measured, unmeasured = [], []
    for folder, found in zip(folders, _each(folders, lambda path: _du(walk, path, "-s")), strict=True):
        done, why = (None, "the Disk budget was spent before this folder") if isinstance(found, reads.OverBudget) else found
        size = done.stdout.partition("\t")[0] if done else ""
        # A du that exits non-zero still prints the total of what it could read: a part, not the folder's size.
        if done and done.returncode == 0 and size.isdigit():
            measured.append({"path": folder, "kb": int(size)})
        else:
            if done:
                why = (done.stderr.strip().splitlines() or [f"du exited {done.returncode} and gave no whole size"])[-1]
            unmeasured.append({"path": folder, "why": why})
    return {"measured": sorted(measured, key=lambda one: (-one["kb"], one["path"])), "unmeasured": unmeasured}


def _storage(walk: Walk, roots: list[Path]) -> list[dict]:
    """One entry per configured folder: its subfolders by size, its share's use, or the reason they were not measured."""
    out = []
    mounts = _mounts(walk) if roots and walk.left() > 0 else None
    for root in roots:
        entry = {"root": str(root), "folders": [], "error": ""}
        mount = _network(mounts, root)
        # A stat (`_folder`) or du on a share that does not answer is the hang sd:5726 ends, so neither runs on a folder
        # not known to be local; df is bounded, and names a missing folder.
        if walk.left() <= 0:
            entry["error"] = "not measured: the Disk budget was spent before this folder"
        elif mounts is None:
            entry["error"] = "not measured: mount gave no table, so a network folder cannot be told from a local one"
        elif mount:
            entry = _share(walk, root, mount)
        elif (here := walk.lookup(str(root), lambda root=root: _folder(root))) is None:
            entry["error"] = "not measured: the folder lookup failed or did not answer"
        elif not here:
            entry["error"] = "the folder does not exist or is not mounted"
        else:
            # sd:5879: du on a 2.1 TB local drive cannot finish inside the budget, so the drive's use, read first
            # while the budget holds, stands in when it does not.
            drive, _ = _df(walk, root, "the drive")
            done, why = _du(walk, str(root), "-d", "1")
            if done is None:
                entry["error"] = entry["du"] = why
                if drive:
                    entry.update(error="", drive=drive)
            else:
                for line in done.stdout.splitlines():
                    size, _, name = line.partition("\t")
                    if size.isdigit() and name and Path(name) != root:
                        entry["folders"].append({"path": name, "kb": int(size)})
                entry["folders"].sort(key=lambda folder: -folder["kb"])
                if not entry["folders"] and done.returncode != 0:
                    entry["error"] = (done.stderr.strip().splitlines() or [f"du exited {done.returncode}"])[-1]
        out.append(entry)
    return out


def disk_scan(connection: sqlite3.Connection, *, within: float = DISK_SECONDS, listed: tuple | None = None,
              repo_paths: list[str] | None = None) -> dict:
    """Volume use, each configured storage folder's sizes, merged worktrees that keep build output and build folder sizes.

    `listed` is `storage_list`'s answer, which Health reads on its own thread; None reads it here. `problem` says why
    the folders were not read: then they are unknown, not "none configured".
    """
    keys = _registered(connection, repo_paths)
    text, source, problem = listed if listed is not None else storage_list(connection)
    walk = Walk(within, "the Disk reading")
    volumes = _volumes(walk)
    build = build_output(walk, keys)
    roots, refused = parse_storage(text or "")
    # Beside the storage folders, not after them: one storage du can take all that is left of the budget (sd:16026).
    with ThreadPoolExecutor(max_workers=1) as pool:
        sizes = pool.submit(build_sizes, walk, build["folders"])
        storage = _storage(walk, roots)
    build["sizes"] = sizes.result()
    return {"volumes": volumes, "build": build, "storage": storage, "refused": refused,
            "config": source, "problem": problem}


#: The heartbeat each machine's `sd services list --record` writes (sd:9757): its Disk and Services readings, keyed by
#: host, so the hub's Health reads a satellite from the database and never reaches the machine.
MACHINE_PREFIX = checkouts.MACHINE_PREFIX
#: How often the job that records a reading runs, unless it names its own: a reading older than this is stale.
MACHINE_INTERVAL = 3600


def this_host() -> str:
    """This machine's `hostname -s`, lower-cased: the name the cron jobs and the lane hosts use."""
    return socket.gethostname().split(".")[0].lower()


def record_reading(connection: sqlite3.Connection, *, interval: int = MACHINE_INTERVAL, disk=None, services=None) -> dict:
    """This machine's Disk and Services readings and the registered checkouts it holds (sd:13614), stored as its
    `machine-health:<host>` heartbeat.

    Disk is `disk_scan` with no registered worktree: the build-output rule reads the hub's registry, whose paths are
    not this machine's. `disk` and `services` are seams a test fills; unset, they read this machine. The checkouts
    come with the registry they were read against (`checkouts.listing`): a repo registered or re-registered after
    that read is then one the reading does not answer for, whatever either machine's clock says. The stamp is
    taken first, on the database's clock (`checkouts.clock`) that ages it, so the age it gives is never less than
    the reading's, whatever this machine's clock says.
    """
    from sd_db import services as service_store
    from sd_db.writes import record_state

    started = checkouts.clock(connection)
    present, registry = checkouts.listing(connection)
    disk = disk if disk is not None else disk_scan(connection, repo_paths=[])
    found = services if services is not None else service_store.inventory(connection)
    body = {"interval_seconds": int(interval), "disk": disk, "services": found["services"],
            "checkouts": present, "registry": registry}
    record_state(connection, "heartbeat", key=MACHINE_PREFIX + this_host(), body=body, timestamp=started)
    return body


def plural(count: int, one: str, many: str) -> str:
    return one if count == 1 else many


def human_kb(kb: int) -> str:
    """The design's size wording: MiB, GiB or TiB from a count of KiB."""
    if kb >= 1024 ** 3:
        return f"{kb / 1024 ** 3:.2f} TiB"
    return f"{kb / 1024 ** 2:.1f} GiB" if kb >= 1024 ** 2 else f"{round(kb / 1024)} MiB"


def largest_build_rows(sizes: dict) -> list[dict]:
    """The worktree build folders of `build_sizes`, largest first, as one Disk row; none when no worktree holds one."""
    measured, unmeasured = sizes.get("measured") or [], sizes.get("unmeasured") or []
    if not measured and not unmeasured:
        return []
    row = {"id": "build:largest", "type": "check", "kind": "Disk · worktree build output",
           "facts": {"Measured": str(len(measured)), "Not measured": str(len(unmeasured))}, "list_head": "Largest first",
           "list": [*(f"{human_kb(one['kb'])} · {one['path']}" for one in measured),
                    *(f"{one['path']} · not measured: {one['why']}" for one in unmeasured)]}
    if not measured:
        return [{**row, "state": "unknown", "detail": unmeasured[0]["why"],
                 "what": f"{len(unmeasured)} worktree build {plural(len(unmeasured), 'folder', 'folders')}: sizes not read"}]
    path = measured[0]["path"]
    return [{**row, "state": "queued", "what": f"Largest worktree build folder holds {human_kb(measured[0]['kb'])}",
             "detail": f"{path} · largest of {len(measured)} measured"
                       + (f"; {len(unmeasured)} not measured, which may be larger" if unmeasured else ""),
             "cli": f"du -sh {shlex.quote(path)}",
             "problem": [path]}]  # its size drifts with every build (sd:1896)


#: The `who` and `reason` the prune line carries: `sd db repo remove` needs both, in its preview too.
PRUNE_WHO, PRUNE_REASON = "dashboard", "no checkout on any host (Machines > Checkouts)"


def missing_rows(connection: sqlite3.Connection, here: str) -> list[dict]:
    """The registered repositories no host holds a checkout of (sd:13614), each with the prune `sd db repo remove`
    previews, or why none is offered. Only a repository missing on every host is listed; a host the database names
    (`checkouts.known_hosts`) with no reading, or one that lists no checkouts or is older than its interval, makes
    the area unknown rather than guessed. A checkout held nowhere for sure, which a host may hold as its reading did
    not read the current registration, is listed as not confirmed there (sd:15020). The remove refuses an
    open item that names the repo (P3) and a host that holds or may hold it (P8); this row offers it only where
    neither holds. Row ids are `missing:`, apart from Worktrees' `gone:<repo>` rows, so a snooze of one never hides
    the other. A `cli` is the command alone: the page copies it whole, and an interactive zsh passes a `# ...` note
    on as words, so what a line does is said in `detail` and in the page's help (lane review).
    """
    held, unsure, unread, others = checkouts.checkout_hosts(connection, here)
    absent = sorted(key for key, hosts in held.items() if not hosts and str(key).startswith(("~", "/")))
    unconfirmed = {key: unsure[key] for key in absent if unsure[key]}
    gone = [key for key in absent if key not in unconfirmed]
    hosts = [here, *others]
    if unread:
        names = sorted(unread)
        return [{"id": "missing:unread", "state": "unknown", "type": "check",
                 "what": f"{len(names)} {plural(len(names), 'host has', 'hosts have')} no fresh list of checkouts",
                 "detail": ("; ".join(unread[name] for name in names) + ": no checkout counts as missing; "
                            "run the line on each host named"),
                 "kind": "Missing checkouts · not read", "facts": {"Hosts": ", ".join(names)},
                 "list": [unread[name] for name in names],
                 "cli": f"sd services list --record {MACHINE_INTERVAL}"}]
    rows = []
    for key in gone:
        items = checkouts.items_of(connection, key)
        open_ = [row["id"] for row in items if row["status"] not in CLOSED]
        prune = (["sd", "db", "repo", "remove", key] + (["--with-items"] if items else [])
                 + ["--who", PRUNE_WHO, "--reason", PRUNE_REASON])
        row = {"id": f"missing:{key}", "state": "caution", "type": "missing checkout",
               "repo_path": key, "what": f"{repos.short(key)}: no checkout on any host",
               "detail": f"read on {', '.join(hosts)}",
               "kind": "Missing checkouts", "facts": {"Repo": key, "Hosts": ", ".join(hosts),
                                                      "Items": str(len(items)), "Open": str(len(open_))},
               "cli": " ".join(shlex.quote(word) for word in prune)}
        if open_:
            row["disabled"] = (f"open {plural(len(open_), 'item', 'items')} "
                               f"{', '.join(f'#{ident}' for ident in open_)} name it: close or move "
                               f"{plural(len(open_), 'it', 'them')} first")
        rows.append(row)
    if unconfirmed:
        names = sorted({host for found in unconfirmed.values() for host in found})
        each = [f"{repos.short(key)}: not confirmed on {', '.join(found)}" for key, found in unconfirmed.items()]
        rows.append({"id": "missing:unconfirmed", "state": "unknown", "type": "check",
                     "what": f"{len(unconfirmed)} {plural(len(unconfirmed), 'checkout is', 'checkouts are')} not confirmed on any host",
                     "detail": ("; ".join(each) + ": the reading there did not read the repo's current registration; "
                                "run the line on each host named"),
                     "kind": "Missing checkouts · not confirmed", "facts": {"Hosts": ", ".join(names)},
                     "list": each, "cli": f"sd services list --record {MACHINE_INTERVAL}"})
    if not rows:
        rows.append({"id": "missing:ok", "state": "ok", "type": "check", "what": "Every registered checkout is on a host",
                     "detail": f"read on {', '.join(hosts)}", "kind": "Missing checkouts",
                     "facts": {"Repos": str(len(held)), "Hosts": ", ".join(hosts)}, "cli": "sd db repo list"})
    return rows


def read_services(connection: sqlite3.Connection, backend=None):
    """`sd services list`'s inventory in two steps; the seam a test fills, since a real read runs launchctl.

    This call reads the database on the caller's thread; the call it returns runs launchctl and touches no connection,
    so Services is a pooled area whose scan runs on its own thread (pack sd:14502).
    """
    from sd_db import services

    try:
        observe = services.inventory_read(connection, backend=backend)
    except subprocess.SubprocessError as failure:
        raise RuntimeError(f"launchctl gave no answer: {failure}") from failure

    def launchctl() -> dict:
        try:
            return observe()
        except subprocess.SubprocessError as failure:
            raise RuntimeError(f"launchctl gave no answer: {failure}") from failure
    return launchctl


#: The doctor's deadline: it runs `brew doctor`, which takes tens of seconds on a quiet machine.
DOCTOR_SECONDS = 180.0
MACHINE_SETUP = system_checkout() / "local-machine-setup" / "machine-setup.sh"
#: One finding: two or four spaces, a marker, then the text. A line indented past the marker column continues the one
#: before; a heading such as "== doctor" or "  folders without a filled .env" is context, kept with the passing lines.
DOCTOR_LINE = re.compile(r"^ {2,4}(ok|WARN|FAIL|SKIP|--) +(\S.*)$")
DOCTOR_MORE = re.compile(r"^ {6,}(\S.*)$")
DOCTOR_FAILS = re.compile(r"^  (\d+) hard failure\(s\)$")


def parse_doctor(text: str, code: int) -> dict:
    """The doctor's findings, in order, and its count of hard failures.

    The doctor ends with "no hard failures" and exit 0, or "N hard failure(s)" and exit 1. Any other end is a run
    that did not finish, a `die` or a doctor this parser does not know: a `ValueError`, never an empty clean list.
    """
    lines = [line for line in text.splitlines() if line.strip()]
    last = lines[-1] if lines else ""
    counted = DOCTOR_FAILS.match(last)
    if not ((code == 0 and last == "  no hard failures") or (code == 1 and counted)):
        raise ValueError(f"machine-setup.sh doctor exited {code} without its closing line"
                         + (f": {last.strip()}" if last.strip() else ""))
    checks, other = [], []
    for line in lines[:-1]:
        found, more = DOCTOR_LINE.match(line), DOCTOR_MORE.match(line)
        if found:
            checks.append({"mark": found[1], "text": found[2], "more": []})
        elif more and checks:
            checks[-1]["more"].append(more[1])
        elif not line.startswith("== "):
            other.append(line.strip())
    return {"checks": checks, "other": other, "fails": int(counted[1]) if counted else 0}


def doctor_scan(*, script: Path | None = None, within: float = DOCTOR_SECONDS) -> dict:
    """`machine-setup.sh doctor` in a child process group, killed at `within` seconds, and its parsed lines."""
    from . import fleet

    collectors = fleet._collectors()
    gap = collectors.system_gap(script or MACHINE_SETUP)
    if gap:
        return {"checks": [], "other": [], "fails": 0, "not_configured": gap}
    budget = collectors.Budget(within)
    try:
        done = budget.run([str(script or MACHINE_SETUP), "doctor"], label="doctor")
    except collectors.OverBudget as error:
        raise reads.OverBudget(f"machine-setup.sh doctor was stopped: {error}") from None
    except OSError as error:
        raise ValueError(f"machine-setup.sh doctor did not start: {error}") from None
    try:
        return parse_doctor(done.stdout, done.returncode)
    except ValueError as error:
        why = (done.stderr or "").strip().splitlines()
        raise ValueError(f"{error}{f' ({why[-1]})' if why else ''}") from None
