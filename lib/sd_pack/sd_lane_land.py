"""Lane landing: clean-up, reap, land, post-merge and release, hub stops, claim and advance.

Part of `sd_lane`, split by verb (pack sd:11310); it imports lower lane siblings only.
It also holds the branch pruning that landing runs.
"""

from __future__ import annotations

import contextlib
import fcntl
import importlib
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Iterator

import sd_lib
import sd_release
from sd_lane_base import (
    BIN,
    BLOCKED,
    BUILDS_STOPPED,
    BUSY_REFUSAL,
    DEFERRED_REFRESH,
    HUB_RETRIES,
    HUB_STOP_PREFIX,
    HUB_UNAVAILABLE,
    LANDING_SECONDS,
    LANE_ELSEWHERE,
    LEASE_SLACK_SECONDS,
    MERGE_SECONDS,
    NOT_STARTED,
    POST_MERGE_OWED,
    POST_MERGE_RULE,
    POST_MERGE_SECONDS,
    PREPARE_SECONDS,
    PUBLISH_UNKNOWN,
    REASON_CHARS,
    RELEASE_OWED,
    TRAIN_SENT,
    LaneError,
    Note,
    Queue,
    Stop,
    _members,
    declared_base,
    hub_database,
    lane_base,
    lane_git,
    lane_note,
    lane_root,
    lease_passed,
    on_hub,
    publish_git,
    repository_of,
    runnable,
    runner_write,
    stamp_at,
    stamp_now,
    store,
    stored,
    this_host,
    update,
)
from sd_lane_git import advertised_default, origin_default, pushed_catch_up, read_git
from sd_lane_process import origin_tip
from sd_lane_queue import GATE_PASSED, default_note, reclaim, runner_alive
from sd_lane_train import (
    TRAIN_LEFT,
    TRAIN_PLACED,
    TRAIN_PREPARING,
    held,
    hub_fault_of,
    prepared_head,
)


def clean_up(entry: dict[str, Any], head: str | None, main: pathlib.Path, branch: str,
             tip: str | None) -> tuple[str, str | None]:
    """Delete the merged remote branch; what happened, and the command that removes the worktree and its branch.

    The runner never removes a worktree itself: no lock excludes its builder,
    and a write through a file handle opened before removal reaches an unlinked
    file and is lost. Whoever stops the builder runs the command;
    `git worktree remove` refuses uncommitted or untracked files on its own,
    and `update-ref -d` refuses a branch that moved past the merged head.
    """
    worktree = pathlib.Path(entry["worktree"]).resolve()
    if worktree == main:
        return f"Cleanup skipped: {worktree} is the main checkout", None
    if not branch:
        return "Cleanup skipped: the worktree has no branch checked out", None
    if not tip or tip != head:
        return f"Cleanup skipped: the worktree's tip {tip} is not the merged head {head}", None
    listed = lane_git(main, "ls-remote", "origin", f"refs/heads/{branch}")
    remote = listed.split()[0] if listed else None
    done = []
    if remote == tip:
        deleted = lane_git(main, "push", "-q", f"--force-with-lease=refs/heads/{branch}:{tip}", "origin", "--delete", branch)
        done.append(f"removed origin/{branch}" if deleted is not None else f"origin/{branch} kept: the delete failed")
    elif remote:
        done.append(f"origin/{branch} kept: it is at {remote}, not the merged head")
    if entry.get("lane_worktree"):
        done.append(f"the lane worktree {worktree} is removed with its entry")
        return "Cleanup: " + ", ".join(done), None
    remove = f"git -C {main} worktree remove {worktree} && git -C {main} update-ref -d refs/heads/{branch} {tip}"
    done.append(f"worktree {worktree} and branch {branch} kept on {this_host()} for removal once the builder stops")
    return "Cleanup: " + ", ".join(done), remove


def builder_busy(connection: Any, tree: pathlib.Path, item: int) -> str:
    """'' when the builder of `item` stopped and no live session here holds `tree`; else why it stays (sd:6727).

    The Health page's Remove merged check (`health_cleanup._held`), and the
    build dispatcher's: a build still active, or a run not released.
    """
    sd_lib.import_sd_db()
    from sd_db import build, sessions  # noqa: PLC0415 - on_hub required sd_db
    held = sessions.describe(sessions.holders(connection, str(tree), machine=this_host()))
    # Filtered here, not in SQL: bin/'s bandit audit refuses an interpolated query.
    active = next((row for row in connection.execute("SELECT id, status FROM build WHERE item = ?", (item,))
                   if row["status"] in build.OWNING), None)
    return held or (f"build {active['id']} of item {item} is active" if active else "") or (
        build._held(connection, item) or "")


def local_data(tree: pathlib.Path, generated: tuple[str, ...] = ()) -> str:
    """'' when no process works in `tree` and it holds only committed files, build output and the files the
    repository declares `generated` (sd:15670); else why it stays.

    `git worktree remove` deletes ignored files without --force, so an
    ignored `.env` or run output keeps the tree. `--untracked-files=all`
    overrides `status.showUntrackedFiles=no`, which hides ignored files too. Build output is the Machines
    page's Remove merged rule (`health_collectors._disposable`), read by name
    as `sd_operations` reads the dashboard: it is not on bin/'s lint path.
    """
    status = lane_git(tree, "status", "--porcelain", "-z", "--ignored", "--untracked-files=all")
    if status is None:
        return "its status was not read"
    try:
        sd_lib.import_sd_db()
        from sd_db import build_run_judge  # noqa: PLC0415 - after the helper
        if str(BIN.parent / "dashboard") not in sys.path:
            sys.path.insert(0, str(BIN.parent / "dashboard"))
        collectors = importlib.import_module("sd_dashboard.health_collectors")
        disposable = collectors._disposable
        # A build, server or agent no registry names may still work there; git removes it under them all.
        cwds = collectors._cwds(collectors.Walk(30, "the process read"))
    except Exception as error:  # noqa: BLE001 - not knowing what is disposable or who works there keeps the tree
        return f"the build output rule or the process list was not read: {error}"
    if cwds is None:
        return "not known whether a process works in it: lsof gave no answer"
    real = os.path.realpath(tree)
    if busy := next((cwd for cwd in cwds if cwd == real or cwd.startswith(real + os.sep)), None):
        return f"a process works in {busy}"
    for entry in filter(None, status.split("\0")):
        if not entry.startswith("!! "):  # the first entry that is not ignored answers, before a rename's second path
            return "it has uncommitted changes"
        name = entry[3:]
        if not disposable(name, tree) and not build_run_judge._declared(name, generated):
            return f"it holds ignored files that are not build output: {name}"
    return ""


#: How `reap` starts its line for a worktree a dry run would remove (sd:16174).
WOULD_REMOVE = "Would remove: "


def reap_refusal(queue: Queue, entry: dict[str, Any], tree: pathlib.Path, main: pathlib.Path, branch: str) -> str:
    """'' when `reap` may remove the merged `tree`; else why it stays."""
    head = str(entry.get("head") or "")
    default = (lane_git(main, "symbolic-ref", "--short", "refs/remotes/origin/HEAD") or "").removeprefix("origin/")
    try:
        base = lane_base(main)
    except LaneError as error:
        return str(error)
    if tree.resolve() == main or not branch or branch in {default, base, "main", "master"}:
        return "it is the main checkout or on the default branch"
    # A new task branch started at the merged head shares the tip, not the merge: removal would delete it.
    if branch != (merged := str(entry.get("branch") or "")):
        return f"it is on {branch}, not the merged branch {merged}"
    if not head or lane_git(tree, "rev-parse", "HEAD") != head:
        return f"its tip is not the merged head {head[:12]}"
    if (tree / (lane_git(tree, "rev-parse", "--git-path", "locked") or "")).exists():  # an unread path keeps it too
        return "it is locked"
    sd_lib.import_sd_db()
    from sd_db import repos  # noqa: PLC0415 - after the helper
    try:
        if kept := local_data(tree, on_hub(queue, lambda connection: repos.generated_paths(connection, main), write=False)):
            return kept
        return on_hub(queue, lambda connection: builder_busy(connection, tree, int(entry["item"])), write=False)
    except LaneError as error:
        return f"the hub was not read: {error}"


def origin_at(main: pathlib.Path, branch: str, head: str) -> bool:
    """Whether `origin` answers that its `branch` is at `head`."""
    listed = lane_git(main, "ls-remote", "origin", f"refs/heads/{branch}")
    return listed is not None and listed.split()[:1] == [head]


def reap(queue: Queue, entry: dict[str, Any], note: Note | None = None, *, dry_run: bool = False) -> str:
    """Remove a merged entry's kept worktree and its branch once its builder stopped (sd:6727); '' for nothing to do.

    Only the worktree the landing kept (`remove`), never the main checkout,
    the default branch or a lane worktree. A dirty, moved, held or running
    one stays with the landing's note, and the next watch or prune tries
    again. `git worktree remove` without --force refuses a dirty tree and
    `update-ref -d` a moved branch on their own; the remote branch goes only
    at the merged head, with a lease. `dry_run` makes the same checks and
    says `Would remove: ...` (sd:16174).
    """
    if entry.get("status") != "merged" or not entry.get("remove") or entry.get("lane_worktree"):
        return ""
    tree, head = pathlib.Path(str(entry["worktree"])), str(entry.get("head") or "")
    if not tree.is_dir():
        return ""
    if entry.get("delivery_pending"):  # sd:9923: `sd-ship reconcile` runs in it
        return f"kept {tree}: delivery pending; `sd-ship reconcile` runs there"
    main = sd_lib.main_worktree_root(tree).resolve()
    branch = lane_git(tree, "branch", "--show-current") or ""
    if kept := reap_refusal(queue, entry, tree, main, branch):
        return f"kept {tree}: {kept}"
    if dry_run:  # shortcut: git also refuses a tree with submodules; check it when a lane repository has one
        remote = f", origin/{branch}" if origin_at(main, branch, head) else ""
        return (f"{WOULD_REMOVE}worktree {tree}, branch {branch}{remote} "
                f"(merged head {head[:12]})")
    # Ask `origin` only after this: an ignored file written while it answers would go with the tree.
    if refused := sd_lib.remove_worktree(main, tree):
        return f"kept {tree}: {refused}"
    gone = [f"worktree {tree}"]
    if lane_git(main, "update-ref", "-d", f"refs/heads/{branch}", head) is not None:
        gone.append(f"branch {branch}")
    if origin_at(main, branch, head) and lane_git(
            main, "push", "-q", f"--force-with-lease=refs/heads/{branch}:{head}", "origin", "--delete", branch) is not None:
        gone.append(f"origin/{branch}")
    said = f"Removed: {', '.join(gone)} (merged head {head[:12]}); the builder had stopped."
    try:
        (note or default_note)(int(entry["item"]), said, main)
    except Exception:  # noqa: BLE001 - the removal stands; the watch prints it
        pass
    return said


@contextlib.contextmanager
def lane_root_lock(lanes: pathlib.Path, mode: int) -> Iterator[None]:
    """`flock` the lane root folder itself, made first, so no lane can start outside the lock (sd:3273)."""
    lanes.mkdir(parents=True, exist_ok=True)
    handle = os.open(lanes, os.O_RDONLY)
    try:
        fcntl.flock(handle, mode)
        yield
    finally:
        os.close(handle)


@contextlib.contextmanager
def other_lanes_idle(lanes: pathlib.Path, own: pathlib.Path | None = None) -> Iterator[str | None]:
    """Hold every other lane's runner lock for one step, trying each once; yields the busy lane, or None.

    `own` is the caller's lock, or None for a caller that is no lane: the
    installer's move of the serving tree (sd:3273). The scan finds only the
    runner locks that exist, so it holds the lane root too: a runner checks
    that root once it holds its own lock (`run_lane`), so a lane that starts
    after the scan runs nothing. A runner holds the root only for that check
    and waits on nothing meanwhile, so the wait here is at most that check.
    """
    with contextlib.ExitStack() as held:
        held.enter_context(lane_root_lock(lanes, fcntl.LOCK_EX))
        for lock in sorted(lanes.glob("*/lane/queue/runner.lock")):
            if own is not None and lock.resolve() == own.resolve():
                continue
            handle = held.enter_context(open(lock, "a", encoding="utf-8"))
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield lock.parent.parent.parent.name
                return
        yield None


def fast_forward(main: pathlib.Path, environ: dict[str, str], own_lock: pathlib.Path, log: pathlib.Path) -> str:
    """Bring the main checkout to its merged base, never waiting on another lane.

    What git and the checkout's post-merge hook say on stderr goes to `log`, a file of this host, and the answer
    names it (sd:15670). The answer is stored in the hub database, and a hook can print a secret of any shape."""
    branch = lane_git(main, "branch", "--show-current")
    try:
        default = lane_base(main)
    except LaneError as error:
        return f"fast-forward skipped: {error}"
    if not branch or branch != (default or branch) or (not default and branch not in ("main", "master")):
        return f"fast-forward skipped: the main checkout is on {branch or 'a detached HEAD'}, not the default branch"
    # Its `make post-merge` refuses a branch checkout, so moving the code here would leave it on the
    # old dependencies (sd:3647); refuse before the move instead.
    try:
        deploys = bool(POST_MERGE_RULE.search((main / "Makefile").read_text(encoding="utf-8", errors="replace")))
    except OSError:
        deploys = False
    if deploys:
        return (f"fast-forward skipped: {main} deploys through make post-merge, which needs a pinned checkout; "
                f"pin it: git -C {main} switch --detach && make -C {main} post-merge")
    lane_git(main, "fetch", "-q", "origin")
    # Every lane runs the tools from wherever `sd-ship` resolves; moving that
    # checkout under another lane's running prepare changes its code mid-step.
    guarded = BIN.is_relative_to(main)
    with other_lanes_idle(lane_root(environ), own_lock) if guarded else contextlib.nullcontext() as busy:
        if busy:
            return f"fast-forward skipped: the {busy} lane is running from this checkout; the next landing retries"
        try:
            done = subprocess.run(["git", "merge", "-q", "--ff-only", f"origin/{branch}"], cwd=main, check=False,
                                  capture_output=True, timeout=sd_lib.GIT_TIMEOUT_SECONDS,
                                  env={**sd_lib.without_fsmonitor(os.environ), "GIT_TERMINAL_PROMPT": "0"})
            moved, said = done.returncode == 0, done.stderr
        except (OSError, subprocess.SubprocessError) as error:
            moved, said = False, getattr(error, "stderr", None) or b""
    words = ""
    if said:
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(os.open(log, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
                file.write(said)
            words = f"; git's messages: {log}"
        except OSError as error:  # the merge stands, and so does its cleanup
            words = f"; git's messages were not kept: {type(error).__name__}"
    return (f"fast-forwarded {main} to {lane_git(main, 'rev-parse', '--short', 'HEAD')}" if moved
            else f"fast-forward skipped: git merge --ff-only origin/{branch} failed") + words


def land(entry: dict[str, Any], outcome: dict[str, Any], environ: dict[str, str], note: Note,
         own_lock: pathlib.Path, root: pathlib.Path) -> dict[str, Any]:
    """After a merge: delete the remote branch and the landed local ones, note the item with the removal and
    recover commands, fast-forward.

    `root` is the repository the lane runs for. `sd-ship merge` keeps the
    worktree it runs in (sd:3477), but an older one removed it (sd:3006), and
    git cannot name the main checkout from a directory that is gone, so the
    lane's own root answers (sd:3096).
    """
    worktree = pathlib.Path(entry["worktree"])
    gone = not worktree.is_dir()
    main = sd_lib.main_worktree_root(root if gone else worktree).resolve()
    head, merged = outcome.get("head"), str(outcome.get("merge_commit") or "")
    held = outcome.get("delivery_pending")  # sd:9923: merged, and nothing closed yet
    if not held:
        note_cited(entry, merged, main, note)
    merged_at = f"Landed: merged at {merged[:12]}{', delivery pending' if held else ''}"
    pruned = prune_after_merge(main, [str(head or entry.get("expected_head") or "")])  # the head that merged
    if gone:  # the merge removed the worktree with its branches; nothing is left to clean
        branch, tip = "", None
        cleanup, remove = f"Cleanup: worktree {worktree} was already removed by the merge{pruned}", None
        fields: dict[str, Any] = {"cleanup": cleanup, "remove": remove}
        body = f"{merged_at} (head {str(head)[:12]}). {cleanup}."
        return land_note(fields, body, entry, environ, note, own_lock, main)
    branch, tip = lane_git(worktree, "branch", "--show-current") or "", lane_git(worktree, "rev-parse", "HEAD")
    if held:  # sd:9923: `sd-ship reconcile` runs here; the reap removes it once the delivery is settled
        cleanup = f"Cleanup held: delivery pending; `sd-ship reconcile` runs in {worktree}{pruned}"
        remove = None if entry.get("lane_worktree") or not branch else (
            f"git -C {main} worktree remove {worktree} && git -C {main} update-ref -d refs/heads/{branch} {tip}")
        return land_note({"cleanup": cleanup, "remove": remove}, f"{merged_at} (head {str(head)[:12]}). {cleanup}.",
                         entry, environ, note, own_lock, main)
    cleanup, remove = clean_up(entry, head, main, branch, tip)
    kept, where = entry.get("builder_worktree"), f" on {entry.get('builder_host')}"
    if entry.get("lane_worktree") and kept:  # the builder's own worktree, on the host that enqueued it (sd:3283)
        cleanup, remove = f"{cleanup}; the builder worktree {kept} stays{where}", f"git -C {kept} worktree remove {kept}"
    cleanup += pruned
    fields = {"cleanup": cleanup, "remove": remove}
    body = f"{merged_at} (head {str(head)[:12]}). {cleanup}."
    if branch and tip:
        body += f" Recover: git branch {branch} {tip}."
    if remove:
        body += f" Remove{where if entry.get('lane_worktree') else ''}: {remove}"  # last and bare, so it copies whole
    return land_note(fields, body, entry, environ, note, own_lock, main)


def note_cited(entry: dict[str, Any], merged: str, main: pathlib.Path, note: Note) -> None:
    """Note each item the merge closed by citation (`cited_closes`, sd:5999), so a wrong close is one reopen.

    A note that fails is skipped: the merge stands, and the body lists the item too.
    """
    for row in entry.get("cited") or ():
        number = row.get("item")
        try:
            note(number, f"Closed by citation at merge {merged[:12]}: the {row.get('source')} cites it (sd:5999), "
                         f"not an --item. If the work is not whole, reopen it: sd task status {number} in_progress.",
                 main)
        except Exception:  # noqa: BLE001 - the merge stands; the body names the item
            continue


def prune_after_merge(main: pathlib.Path, heads: list[str]) -> str:
    """`prune_landed` against the merged head (sd:5700): `; deleted ...` for the branches that went, else ''.

    A read that fails deletes nothing and says so; the merge stands either way.
    """
    try:
        pruned = prune_landed(main, heads)
    except LaneError as error:
        return f"; local branches kept: {error}"[:600]
    gone = [f"{row['branch']} at {row['tip']}" for row in pruned["deleted"]]
    return f"; deleted the landed local branches {', '.join(gone)}" if gone else ""


def land_note(fields: dict[str, Any], body: str, entry: dict[str, Any], environ: dict[str, str], note: Note,
              own_lock: pathlib.Path, main: pathlib.Path) -> dict[str, Any]:
    """Note the item from the main checkout, then fast-forward it; both land on `fields`."""
    try:
        fields["note"] = note(entry["item"], body, main)
    except Exception as error:  # the merge stands; the record says the note did not land
        fields["note"] = f"failed: {type(error).__name__}: {error}"[:400]
    fields["fast_forward"] = fast_forward(
        main, environ, own_lock, own_lock.parent.parent / "logs" /
        f"fast-forward-{entry['item']}-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}.log")
    return fields


def post_merge(root: pathlib.Path, queue: Queue, environ: dict[str, str], answer: dict[str, Any]) -> dict[str, Any]:
    """`answer` with `post_merge`: the target, once a run released its runner lock (sd:3566), for each owed entry.

    Not between entries: the system repository's target runs `repo-sync.sh
    refresh`, which waits for every lane's runner lock, so under this lane's
    own it waited out its bound. It runs once for every entry whose
    `post_merge` is owed, this run's merges and those a killed run left
    (sd:4630): one write claims them all (`take_owed`), the target runs, a
    second write records its result, then each item gets a note, a comment
    when the target passed, else a followup; it never fails a merged entry.
    A claim write that fails runs nothing: the marks stay for the next run.
    A target that did not start (`NOT_STARTED`), a refresh a busy lane
    refused with nothing moved among them (sd:11538), stays owed, and only
    its first try, in the run that merged, notes the item.
    A result write that fails leaves the claim, which a later run takes
    again once this process is gone, so the target may run twice, never
    zero times. Nothing owed, or a Makefile without the rule, adds nothing.
    """
    token, landed = secrets.token_hex(16), [row for row in answer.get("ran", []) if row.get("status") == "merged"]
    try:
        taken, unsettled = update(queue, lambda entries: (take_owed(entries, token), owes_settle(entries)))
    except LaneError as error:  # unknown: a claim may have landed, which the next run takes once this pid is gone
        if not landed:
            return answer
        return {**answer, "post_merge": (f"make post-merge not run: the owed entries could not be claimed ({error}); "
                                         "the next run runs it")[:1200]}
    main = sd_lib.main_worktree_root(root).resolve()
    if not taken:
        # A pass whose settle did not land, or a run that died before it: settled now, the target not run again.
        settled = settle_post_merge(queue, main, None) if unsettled else None
        return {**answer, "post_merge": settled} if settled else answer
    # This run's last landing, else the newest owed entry's, says whether a branch checkout moved.
    last = (landed or sorted(taken, key=lambda row: str(row.get("finished_at") or "")))[-1]
    ran, passed_at = run_post_merge(main, environ, str(last.get("fast_forward") or ""))
    retry = (ran or "").startswith(NOT_STARTED)
    try:
        update(queue, lambda entries: record_post_merge(entries, token, ran, retry, passed_at))
    except LaneError as error:
        if ran is not None:
            ran = (f"{ran}; its result could not be recorded ({error}), so a later run may run the target "
                   "again")[:1200]
    if ran is None:
        return answer
    # Its first try noted a target that did not start; a retry notes only a run.
    noted = [row for row in taken if not retry or row["item"] in {merged.get("item") for merged in landed}]
    ran = note_post_merge(noted, ran, main)
    return {**answer, "post_merge": settle_post_merge(queue, main, ran) or ran}


def head_commit(main: pathlib.Path) -> str | None:
    """The whole commit id `main` has checked out, or None when git cannot say."""
    done = publish_git(main, "rev-parse", "--verify", "HEAD")
    head = done.stdout.strip() if done is not None and done.returncode == 0 else ""
    return head if FULL_COMMIT.fullmatch(head) else None


def run_post_merge(main: pathlib.Path, environ: dict[str, str], moved: str) -> tuple[str | None, str | None]:
    """`(ran, commit)`: what `make_post_merge` answered, and the commit a pass ran at, else None.

    That commit is recorded with the result, and the followups the pass answers are settled against
    it, by this run or, if that write is lost, by the next (sd:10407). HEAD is read before the
    target: one git cannot read does not start it, so a pass always has a commit, and no rerun is
    owed that could fail and drop what the pass answered (sd:10529). After a pass, HEAD again,
    or the start when git cannot say: the target moves `main` only forward."""
    start = head_commit(main)
    if start is None:
        return f"{NOT_STARTED[1]} in {main}: its commit could not be read", None
    ran = make_post_merge(main, environ, moved)
    if ran is None or not ran.startswith(POST_MERGE_PASSED):
        return ran, None
    return ran, head_commit(main) or start


#: A whole commit id, as a settle mark and a followup's stamp hold it.
FULL_COMMIT = re.compile(r"[0-9a-f]{40,64}")


def unsettled(row: dict[str, Any]) -> str | None:
    """The commit a recorded pass on `row` ran at whose followups are not settled yet, or None.

    Stored data: a mark that is no whole commit id settles nothing and is left alone."""
    mark = row.get("post_merge")
    if not isinstance(mark, dict) or not isinstance(mark.get("settle"), str):
        return None
    return mark["settle"] if FULL_COMMIT.fullmatch(mark["settle"]) else None


def owes_settle(entries: list[dict[str, Any]]) -> bool:
    return any(unsettled(row) for row in entries)


def settle_post_merge(queue: Queue, main: pathlib.Path, ran: str | None) -> str | None:
    """`ran`, after each recorded pass resolved the open `Post-merge:` followups it covers (sd:10407).

    Each entry a pass settled carries the commit it ran at (`unsettled`). Three steps: a read
    of the marks and the followups they owe, git with no hub lock held (sd:10529 review: a slow
    git under `BEGIN IMMEDIATE` held every hub writer), then one hub transaction that resolves
    the followups whose merge that commit holds and clears each mark still as it was read. A
    mark set meanwhile is a newer pass, left for its own settle; a followup filed meanwhile is
    not one git answered, so it stays open and its pass keeps its mark: the next run asks git
    and settles it. A failed write leaves the marks for the next run,
    which settles without running the target again. A pass at an older pin answers no newer
    failure. A git that cannot answer is unknown, not a no: nothing resolves and no mark is
    cleared on a guess. None when there was nothing to say; the merge stands either way.
    """
    def pass_holds(commit: str, head: str) -> bool:
        # No such object here is a known no: it is in no commit's history. Any other git failure is
        # unknown, and `read_git` raises it, so nothing resolves and the marks stay (sd:10407).
        if read_git(main, "cat-file", "-e", commit, ok=(0, 1)).returncode:
            return False
        return read_git(main, "merge-base", "--is-ancestor", commit, head, ok=(0, 1)).returncode == 0

    def heads_of(connection: Any) -> dict[str, list[int]]:
        heads: dict[str, list[int]] = {}
        for row in stored(connection, queue.repository):
            if head := unsettled(row):
                heads.setdefault(head, []).append(row["item"])
        return heads

    def read_owed(connection: Any) -> tuple[dict[Any, str], dict[str, list[int]], dict[str, set[str]]]:
        sd_lib.import_sd_db()  # every caller holds an sd_db connection, so this finds it
        from sd_db import workflow  # noqa: PLC0415
        marks = {row["id"]: head for row in stored(connection, queue.repository) if (head := unsettled(row))}
        heads = heads_of(connection)
        return marks, heads, {head: {commit for _, commit in workflow.post_merge_owed(connection, items)}
                              for head, items in heads.items()}

    def resolve_covered(connection: Any, marks: dict[Any, str], heads: dict[str, list[int]],
                        held: dict[tuple[str, str], bool]) -> list[int]:
        sd_lib.import_sd_db()
        from sd_db import workflow  # noqa: PLC0415
        resolved: list[int] = []
        unchecked = set()  # a followup filed while git ran has no answer: its pass keeps its mark for the next run
        for head, items in sorted(heads.items()):  # the passes as read: a mark set meanwhile awaits its own
            if any((commit, head) not in held for _, commit in workflow.post_merge_owed(connection, items)):
                unchecked.add(head)
            resolved += workflow.resolve_post_merge(connection, items,
                                                    lambda commit, head=head: held.get((commit, head), False))
        for row in stored(connection, queue.repository):
            if row["id"] in marks and unsettled(row) == marks[row["id"]] and marks[row["id"]] not in unchecked:
                row["post_merge"] = {key: value for key, value in row["post_merge"].items() if key != "settle"}
                store(connection, queue.repository, row)
        return resolved

    try:
        marks, heads, owed = on_hub(queue, read_owed, write=False)
        if not marks:
            return ran
        held = {(commit, head): pass_holds(commit, head) for head, commits in owed.items() for commit in sorted(commits)}
        resolved = on_hub(queue, lambda connection: resolve_covered(connection, marks, heads, held))
    except LaneError as error:
        said = f"earlier post-merge followups stay open: {error}"
    else:
        if not resolved:
            return ran
        said = f"resolved earlier post-merge followups {', '.join(f'#{note}' for note in resolved)}"
    return (f"{ran}; {said}" if ran else said)[:1200]


def release_chain(root: pathlib.Path, queue: Queue, environ: dict[str, str], answer: dict[str, Any]) -> dict[str, Any]:
    """`answer` with `release`: the chain this run's merges owe, run under the runner lock (`sd_release`, sd:6881).

    Only a repository whose policy declares `release` has one. Each merge is
    marked `release: owed` in the write that records it (`RELEASE_OWED`), so
    a run that stops before this, or cannot read the policy, loses nothing:
    a later run turns each owed mark into `{"step": "version"}`; the oldest
    entry with an unfinished chain runs as far as it goes now, and stores its
    step, so a later run resumes there, with no merge of its own. Its version
    step folds the other marked entries into it: the tag covers every commit
    since the last one, so a mark a killed run lost costs nothing. A new
    reason notes the item, a followup when it is a failure. The chain never
    fails the run: an error is the answer's `release` line.
    """
    landed = any(row.get("status") == "merged" for row in answer.get("ran", []))
    try:
        policy = sd_lib.repo_declaration(root, "policy", environ)
    except Exception as error:  # noqa: BLE001 -- unknown, not "no release": say so when it matters
        return {**answer, "release": f"not run: the policy was not read: {error}"[:600]} if landed else answer
    release = (policy or {}).get("release")
    if not isinstance(release, dict):
        return answer
    sd_repo_policy = sd_lib.sibling("sd_repo_policy", "sd_repo_policy.py")
    refused = sd_repo_policy.problems({"release": release})  # one stored before the reader checked `release`
    if refused:
        return {**answer, "release": f"not run: {'; '.join(refused)}"[:600]} if landed else answer
    deploy = sd_lib.repo_disk(release["deploy_repo"]) if release.get("deploy_repo") else None
    try:  # the deploy repository's own policy holds the bump and its merge, as `sd-ship merge` would
        deploy_acts = sd_repo_policy.effective(sd_lib.repo_declaration(deploy, "policy", environ)) if deploy else None
    except Exception as error:  # noqa: BLE001 -- unknown, not the defaults
        return ({**answer, "release": f"not run: the policy of {deploy} was not read: {error}"[:600]} if landed
                else answer)
    try:
        reason = run_release(root, queue, environ, sd_repo_policy.effective(policy), release, deploy, deploy_acts)
    except Exception as error:  # noqa: BLE001 -- the merges stand; the next run resumes the chain
        return {**answer, "release": f"failed: {type(error).__name__}: {error}"[:600]}
    return answer if reason is None else {**answer, "release": reason}


def run_release(root: pathlib.Path, queue: Queue, environ: dict[str, str], acts: dict[str, Any],
                release: dict[str, Any], deploy: pathlib.Path | None = None,
                deploy_acts: dict[str, Any] | None = None) -> str | None:
    """Start each owed mark, advance the oldest unfinished chain, store and note it; its reason, or None for no chain.

    `deploy` is the deploy repository's checkout and `deploy_acts` its effective policy; None for a tag-only release.
    """
    def take_release(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
        for row in entries:
            if row.get("status") == "merged" and row.get("release") == RELEASE_OWED:
                row["release"] = {"step": "version"}
        owed = sorted((row for row in entries if isinstance(row.get("release"), dict)
                       and row["release"].get("step") not in sd_release.FINAL),
                      key=lambda row: str(row.get("finished_at") or ""))
        if not owed:
            return None
        if owed[0]["release"]["step"] == "version":
            for row in owed[1:]:
                if row["release"].get("step") == "version":
                    row["release"] = {"step": "done", "reason": f"released with sd:{owed[0].get('item')}"}
        return dict(owed[0])
    chain = update(queue, take_release)
    if chain is None:
        return None
    main = sd_lib.main_worktree_root(root).resolve()
    world = ReleaseWorld(main, environ, release_frozen(queue, deploy), release_ruling(queue, chain["item"], main),
                         deploy=deploy, file=str(release.get("file") or ""),
                         merge_method=(deploy_acts or {}).get("merge_method", "squash"))
    before = dict(chain["release"])
    convention = acts["commit_convention"]  # an empty list releases nothing; only an absent key takes the default
    types = convention["release_types"] if "release_types" in convention else sd_release.DEFAULT_TYPES

    def save_release(state: dict[str, Any]) -> None:
        """Store `state` on the chain's entry; the chain calls it at each step, before the next external act."""
        def store_release(entries: list[dict[str, Any]]) -> None:
            for row in entries:
                if row["id"] == chain["id"]:
                    row["release"] = {**state, "at": stamp_now()}
        update(queue, store_release)
    state = sd_release.advance_release(dict(before), release, acts, world, types, save=save_release,
                                       deploy_acts=deploy_acts)
    save_release(state)
    reason = str(state.get("reason") or "")
    if reason and reason != before.get("reason"):
        default_note(chain["item"], f"Release: {reason}", main, "action" if state.get("failed") else "comment")
    return reason


#: The chain's world on disk; a suite replaces it.
ReleaseWorld = sd_release.Repositories


def release_frozen(queue: Queue, deploy: pathlib.Path | None = None) -> Callable[[bool], str | None]:
    """The freeze window over the repository, or with `True` the deploy one, as one line; None when open."""
    sd_lib.import_sd_db()
    from sd_db.writes import freeze_window  # noqa: PLC0415 - after the helper

    def frozen(on_deploy: bool) -> str | None:
        target = repository_of(deploy) if on_deploy and deploy is not None else queue.repository
        if target is None:  # unknown, not open
            return f"the deploy repository {deploy} names no GitHub repository, so its freeze is unknown"
        window = on_hub(queue, lambda connection: freeze_window(connection, target), write=False)
        return None if window is None else f"{target} is frozen until {window['until']}: {window['reason']}"
    return frozen


def release_ruling(queue: Queue, item: int, main: pathlib.Path) -> Callable[[str, str, str], str | None]:
    """The operator's ruling on the chain's question for one step, asked once on `item`; None while unanswered."""
    def ruling(tag: str, step: str, question: str) -> str | None:
        head = f"Release {tag}, {step}: "

        def read_ruling(connection: Any) -> tuple[bool, str | None]:
            asked = connection.execute("SELECT id FROM note WHERE item = ? AND kind = 'question' AND body LIKE ? "
                                       "ORDER BY id DESC LIMIT 1", (item, head + "%")).fetchone()
            if asked is None:
                return False, None
            ruled = connection.execute("SELECT body FROM note WHERE item = ? AND kind = 'decision' AND body LIKE ? "
                                       "ORDER BY id DESC LIMIT 1", (item, f"Ruling on note #{asked['id']}:%")).fetchone()
            return True, None if ruled is None else ruled["body"].split(":", 1)[1].strip()
        asked, ruled = on_hub(queue, read_ruling, write=False)
        if not asked:
            default_note(item, f"{head}{question} Rule it with `sd task note {item} go --kind decision "
                               "--answers <this note>`; any other ruling stops the chain.", main, "question")
        return ruled
    return ruling


#: How `make_post_merge` answers a target that passed.
POST_MERGE_PASSED = "make post-merge passed"


def post_merge_stamp(row: dict[str, Any]) -> str:
    """The followup's last line naming the merge it reports, which `sd_db.workflow.stamped_merge` reads.

    Only a pass that holds that commit answers it (sd:10407). A row without a full commit says so:
    its merge is unknown, so no pass resolves it, and the last line stays the lane's own, never the
    tail of the target's output."""
    merged = row.get("merge_commit")
    if isinstance(merged, str) and FULL_COMMIT.fullmatch(merged):
        return f"\nMerged at {merged}"
    return "\nMerge commit not recorded: no pass resolves this, resolve it by hand"


def note_post_merge(rows: list[dict[str, Any]], ran: str, main: pathlib.Path) -> str:
    """Note each row's item with `ran`, a comment when the target passed, else a followup naming its merge;
    `ran` with any failure."""
    kind = "comment" if ran.startswith(POST_MERGE_PASSED) else "action"
    for row in rows:
        try:
            stamp = post_merge_stamp(row) if kind == "action" else ""
            written = default_note(row["item"], f"Post-merge: {ran}{stamp}", main, kind)
        except Exception as error:  # noqa: BLE001 -- the merge stands; the answer keeps what the note could not
            written = f"failed: {type(error).__name__}: {error}"
        if written != "written":
            ran = f"{ran}; the note on sd:{row['item']} {written}"[:1200]
    return ran


def owes_post_merge(row: dict[str, Any]) -> bool:
    """Whether a settled entry's target is still owed: marked so, or claimed by a run on this host that died."""
    mark = row.get("post_merge")
    if row.get("status") == "running" or mark is None:
        return False
    if mark == POST_MERGE_OWED:
        return True
    return (isinstance(mark, dict) and "token" in mark and mark.get("host") == this_host()
            and not runner_alive(mark.get("pid")))


def take_owed(entries: list[dict[str, Any]], token: str) -> list[dict[str, Any]]:
    """Claim every owed target for this run under `token`; copies of the entries claimed."""
    taken = []
    for row in entries:
        if owes_post_merge(row):
            row["post_merge"] = {"host": this_host(), "pid": os.getpid(), "token": token, "at": stamp_now()}
            taken.append(dict(row))
    return taken


def record_post_merge(entries: list[dict[str, Any]], token: str, ran: str | None, retry: bool,
                      passed_at: str | None = None) -> None:
    """Settle each target `token` claimed with what `make_post_merge` answered; None is a Makefile without the rule.

    A target that did not start (`retry`) is owed again: an unread Makefile is unknown, not "ran".
    A pass records `passed_at`, the commit it ran at, as the followups `settle_post_merge` still owes.
    """
    for row in entries:
        mark = row.get("post_merge")
        if isinstance(mark, dict) and mark.get("token") == token:
            row["post_merge"] = POST_MERGE_OWED if retry else {"ran": ran or "no post-merge rule", "at": stamp_now(),
                                                              **({"settle": passed_at} if passed_at else {})}


def origin_makefile(main: pathlib.Path) -> tuple[str, str | None]:
    """`(text, reason)`: origin's default-branch Makefile for a pinned checkout, read without touching HEAD.

    The text is empty when origin has none; `reason` is why it could not be
    read, as the `make post-merge unknown` line. A failed fetch or read is an
    unknown answer, never "no target" (sd:3647).
    """
    where = f"the pinned checkout {main}"
    if lane_git(main, "fetch", "-q", "origin") is None:
        return "", f"make post-merge unknown: git fetch failed in {where}"
    tip = origin_tip(main)
    if tip is None:
        return "", f"make post-merge unknown: no origin/HEAD, origin/main or origin/master in {where}"
    listed = lane_git(main, "ls-tree", tip, "--", "Makefile")
    shown = lane_git(main, "show", f"{tip}:Makefile") if listed else ""
    if listed is None or shown is None:
        return "", f"make post-merge unknown: origin's Makefile could not be read in {where}"
    return shown, None


def make_post_merge(main: pathlib.Path, environ: dict[str, str], moved: str) -> str | None:
    """`make post-merge` in the main checkout the last landing fast-forwarded, when its Makefile has that rule.

    None without the rule. A branch checkout that did not fast-forward holds the
    old code, so the target is skipped and the reason given. A pinned (detached)
    checkout is never fast-forwarded: the target's `repo-sync.sh refresh` moves
    it. One whose Makefile predates the rule cannot name that target, so origin's
    Makefile runs with the pin still checked out, and the recipe owns the move
    and its rollback record (sd:3647). A failure or the `POST_MERGE_SECONDS`
    bound is reported; the run group ends the target's children at the bound.
    A refresh that refused on a busy lane (`BUSY_REFUSAL`) moved nothing, so
    it answers `NOT_STARTED` and the next run tries again (sd:11538). So does one
    left to the hub's follow job (`DEFERRED_REFRESH`): the lane still owes it, and
    the try after that job ran passes and settles the followups (sd:16292).
    """
    pinned = not lane_git(main, "branch", "--show-current") and lane_git(main, "rev-parse", "--verify", "HEAD")
    makefile = main / "Makefile"
    try:
        has_rule = bool(POST_MERGE_RULE.search(makefile.read_text(encoding="utf-8", errors="replace")))
    except FileNotFoundError:
        has_rule = False
    except OSError as error:  # unknown, not "no rule": say so
        return f"make post-merge unknown: {makefile} could not be read: {error}"
    with tempfile.TemporaryDirectory(prefix="sd-lane-post-merge-") as scratch:
        command = ["make", "post-merge"]
        if pinned and not has_rule:
            text, reason = origin_makefile(main)
            if reason is not None:
                return reason
            if not POST_MERGE_RULE.search(text):
                return None
            origin_copy = pathlib.Path(scratch) / "Makefile"
            origin_copy.write_text(text, encoding="utf-8")
            command, has_rule = ["make", "-f", str(origin_copy), "post-merge"], True
        if not has_rule:
            return None
        if not (moved.startswith("fast-forwarded") or pinned):
            return f"make post-merge skipped: the main checkout did not fast-forward ({moved})"
        try:
            # `environ` whole, never over `os.environ`: that put back what the caller dropped, such as GIT_DIR
            done = sd_lib.run_group(command, cwd=main, env=dict(environ), timeout=POST_MERGE_SECONDS)
        except sd_lib.GroupTimeout:
            return f"make post-merge timed out after {POST_MERGE_SECONDS}s in {main}"
        except OSError as error:
            return f"make post-merge did not start in {main}: {error}"
    # Before the exit code: the target's health check runs after a deferral too, and its failure is not this merge's.
    deferred = DEFERRED_REFRESH.search(done.stdout or "")
    if deferred:
        return f"{NOT_STARTED[2]} in {main}: {deferred.group(0)[:600]}"
    if done.returncode:
        return post_merge_failed(main, done)
    return f"{POST_MERGE_PASSED} in {main}"


def post_merge_failed(main: pathlib.Path, done: subprocess.CompletedProcess) -> str:
    """What a target that exited non-zero answers: a busy lane's refusal (`BUSY_REFUSAL`) is `NOT_STARTED`."""
    busy = BUSY_REFUSAL.search(done.stderr or "")
    if busy:
        return f"{NOT_STARTED[2]} in {main}: {busy.group(0)[:600]}; the next run tries again"
    # Both tails, labelled: a `[step]` line always fills stderr, so a refusal on stdout was dropped (sd:4047).
    streams = (("stderr", done.stderr or ""), ("stdout", done.stdout or ""))
    tails = "; ".join(f"{name}: {text.strip()[-300:]}" for name, text in streams if text.strip())
    return f"make post-merge failed (exit {done.returncode}) in {main}: {tails or 'no output'}"


def settle(entry: dict[str, Any], outcome: dict[str, Any], environ: dict[str, str], note: Note,
           own_lock: pathlib.Path, root: pathlib.Path) -> dict[str, Any]:
    """What follows an entry's outcome: the landing of a merge."""
    fields: dict[str, Any] = {}
    if outcome.get("status") == "merged":
        try:
            fields.update(land(entry, outcome, environ, note, own_lock, root))
        except Exception as error:  # the merge stands; the entry says what did not follow it
            fields["cleanup"] = f"failed: {type(error).__name__}: {error}"[:600]
    return fields


def resolve_ended(row: dict[str, Any], queue: Queue) -> dict[str, str]:
    """Resolve the open lane followups on each item a passing entry carries (sd:7357).

    A passing entry is `merged` or `prepared` (`GATE_PASSED`); a lane
    followup is an open `followup` whose body starts as `note_ended`'s does
    (`lane_note`: `LANE_SESSION` wrote it). Other followups stay open. The answer is
    `{"sd:N": "resolved #id, ..." or "failed: ..."}` for each item that had
    one or whose read failed; a failure leaves the followup open on every
    machine and changes no outcome.
    """
    if row.get("status") not in GATE_PASSED or row.get("delivery_pending") or sd_lib.import_sd_db().module is None:
        return {}
    from sd_db import writes  # noqa: PLC0415
    from sd_db.database import connect  # noqa: PLC0415

    items = sorted(_members(row), key=lambda each: each != row.get("item"))  # its own item first
    try:
        connection = connect(hub_database(queue.environ), write=True)
    except Exception as error:  # noqa: BLE001 -- the entry passed; its followups stay open
        return {f"sd:{item}": f"failed: {type(error).__name__}: {error}"[:400] for item in items}
    resolved: dict[str, str] = {}
    try:
        for item in items:
            try:
                open_ids = [found["id"] for found in connection.execute(
                    "SELECT id, session, body FROM note WHERE item = ? AND kind = 'action' AND resolved_at IS NULL"
                    " ORDER BY id", (item,)) if lane_note(found["session"], found["body"])]
                for number in open_ids:
                    writes.resolve_note(connection, number)
                if open_ids:
                    resolved[f"sd:{item}"] = "resolved " + ", ".join(f"#{number}" for number in open_ids)
            except Exception as error:  # noqa: BLE001 -- what is not resolved stays open
                resolved[f"sd:{item}"] = f"failed: {type(error).__name__}: {error}"[:400]
    finally:
        connection.close()
    return resolved


def lane_host_reason(root: pathlib.Path, environ: dict[str, str] | None = None) -> str | None:
    """Why this machine does not run `root`'s lane, or None on its lane host (sd:3003).

    `sd_lib.lane_elsewhere` reads `repo.lane_host` on a connection opened for
    this read. Without `sd_db` there is no database and no other host. A
    checkout whose origin names no GitHub repository matches no row, so only
    the hub hosts it. A database that does not open refuses `hub_unavailable`
    (sd:3282); rows that disagree, or a read fault, refuse `lane_unknown`:
    uncertain ownership never reads as the hub's.
    """
    if sd_lib.import_sd_db().module is None:
        return None
    import sd_gate_receipts  # noqa: PLC0415
    from sd_db.database import connect  # noqa: PLC0415
    from sd_db.protection import github_slug  # noqa: PLC0415

    try:
        database = hub_database(environ if environ is not None else dict(os.environ))
        found = github_slug(lane_git(sd_lib.main_worktree_root(root), "config", "--get", "remote.origin.url"))
        if found is None:
            served = sd_gate_receipts.served_hub(database)
            return None if served is None else f"The lane for {root.name} runs on the hub {served}, not on this machine."
    except Exception as error:  # noqa: BLE001 -- every fault is "cannot tell", which refuses
        raise LaneError(f"Cannot read the lane host for {root}: {error}. Nothing was changed; "
                        "retry when the database answers.", code="lane_unknown") from None
    try:
        connection = connect(database, write=False, check_build=True)
    except Exception as error:  # noqa: BLE001 -- the hub is down: every lane verb refuses the same way
        raise LaneError(f"The hub database did not answer: {type(error).__name__}: {error}. Nothing was changed; "
                        "retry when the hub answers.", code=HUB_UNAVAILABLE) from None
    try:
        return sd_lib.lane_elsewhere(connection, database, "/".join(found))
    except Exception as error:  # noqa: BLE001 -- `LaneUnknown`, or a read fault it did not wrap
        raise LaneError(str(error), code=getattr(error, "code", None) or "lane_unknown") from None
    finally:
        connection.close()


def refuse_elsewhere(root: pathlib.Path, environ: dict[str, str] | None = None) -> None:
    """Refuse `lane run` off `root`'s lane host, before it reads or writes the queue (sd:3003).

    Only `run` is host-bound: the other verbs edit the shared queue from any host (sd:3283).
    """
    elsewhere = lane_host_reason(root, environ)
    if elsewhere is not None:
        raise LaneError(elsewhere, code=LANE_ELSEWHERE)


def host_check(queue: Queue) -> Callable[[Any], None]:
    """A `check` for `update` that refuses unless this machine runs the lane, read in the write's transaction."""
    def on_lane_host(connection: Any) -> None:
        try:
            elsewhere = sd_lib.lane_elsewhere(connection, hub_database(queue.environ), queue.repository)
        except Exception as error:  # noqa: BLE001 -- `LaneUnknown`, or a read fault it did not wrap
            fault = hub_fault_of(error)
            if fault is not None:  # a retried claim that landed unseen must stop as a hub fault (sd:4184)
                raise fault from None
            raise LaneError(str(error), code=getattr(error, "code", None) or "lane_unknown") from None
        if elsewhere is not None:
            raise LaneError(elsewhere, code=LANE_ELSEWHERE)
    return on_lane_host


def dead_here(row: dict[str, Any], host: str) -> bool:
    """Whether the `running` `row`'s holder is on `host` and its pid is gone: the entry `reclaim_dead` settles.

    Any other running entry stays, and `claim_entry` refuses beside it (`older_waiting`, sd:14109). A holder
    that is no mapping is a doubt, as a pid that cannot be read is (`runner_alive`).
    """
    holder = row.get("holder")
    return isinstance(holder, dict) and holder.get("host") == host and not runner_alive(holder.get("pid"))


def reclaim_dead(entries: list[dict[str, Any]], stops: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Settle each `running` entry whose holder on this machine died (sd:2821, sd:3282), by `reclaim`.

    Called with this machine's runner lock held, so no runner here is live;
    the holder's pid must also be gone, which a reused pid only makes wait.
    A pid that cannot be read keeps the entry `running`. A holder on another
    machine is left to its own host, or to the operator's release: a lease
    that passed is no proof that it stopped (sd:4660). A holder whose token has a record in
    `stops` (`hub_stops`) stopped on a hub fault, and `resume_stopped`
    settles it instead; a record that did not parse is None, and reclaims.
    """
    host, stops = this_host(), stops or {}

    def settled(row: dict[str, Any]) -> dict[str, Any]:
        record = stops.get(str(row["holder"].get("token")))
        return resume_stopped(row, record) if record is not None else reclaim(row)
    return [settled(row) for row in entries if row.get("status") == "running" and dead_here(row, host)]


def settled_outcome(row: dict[str, Any], outcome: dict[str, Any]) -> dict[str, Any]:
    """`outcome` without its pending delivery when `sd-ship reconcile` already delivered that merge (sd:9923).

    `delivery_settled` marked the running row with each delivered commit
    before this outcome, an answer from before the reconcile, was written.
    """
    settled = row.get("delivery_settled") or []
    settled = [settled] if isinstance(settled, str) else settled  # a mark an older version wrote
    if not (outcome.get("delivery_pending") and outcome.get("merge_commit") in settled):
        return outcome
    kept = {key: value for key, value in outcome.items() if key not in ("delivery_pending", "code")}
    return {**kept, "reason": "merged; delivered by sd-ship reconcile"}


def resume_stopped(row: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    """Settle a running entry whose runner stopped on a hub fault, by its `record`; never as a death (sd:4184).

    A recorded `outcome` is the end the runner reached and could not write,
    a merge included, and lands as `finish_entry` writes it; a merge's
    target is owed, as an older version's record does not say (sd:4630).
    Otherwise the entry goes back to pending at its place, as `requeue` puts
    it back after a hub fault: `hub_retries` plus one, held once they pass
    `HUB_RETRIES`.
    """
    holder, step, outcome = row.get("holder") or {}, row.get("step"), record.get("outcome")
    if isinstance(outcome, dict) and outcome.get("status") in ("merged", *BLOCKED):
        row.update(settled_outcome(row, outcome), finished_at=str(record.get("at") or stamp_now()))
        row.pop("lease_until", None)
        if row["status"] == "merged":  # an older version's record has no mark; the target is owed all the same
            row.setdefault("post_merge", POST_MERGE_OWED)
            row.setdefault("release", RELEASE_OWED)
    else:
        fault = {"step": step, "reason": str(record.get("reason") or "")[:REASON_CHARS], "at": record.get("at")}
        back_to_pending(row, str(record.get("expected_head") or row["expected_head"]), last_holder=holder,
                        **hub_fields(int(row.get("hub_retries") or 0), fault))
    return {"item": row.get("item"), "runner_pid": holder.get("pid"), "step": step, "status": row["status"],
            "hub_stop": True}


def hub_fields(retries: int, fault: dict[str, Any]) -> dict[str, Any]:
    """The fields of an entry put back after its `retries + 1`th hub fault; held past `HUB_RETRIES` (sd:4184)."""
    fields: dict[str, Any] = {"hub_retries": retries + 1, "hub_fault": {**fault, "at": fault.get("at") or stamp_now()}}
    if retries >= HUB_RETRIES:
        fields.update(held=True, held_at=stamp_now())
        fields["hub_fault"]["held"] = (f"held after {retries + 1} hub faults; `sd-ship lane release` runs it again "
                                       "once the hub accepts this machine's build")
    return fields


def hub_stop_path(queue: Queue, token: str) -> pathlib.Path:
    return queue.lock_file.with_name(f"{HUB_STOP_PREFIX}{token}.json")


def record_hub_stop(queue: Queue, token: str, error: Stop, entry: dict[str, Any] | None = None,
                    outcome: dict[str, Any] | None = None, tree: pathlib.Path | None = None) -> str:
    """Record a stop on a hub fault while `token` may hold a claim; the stop's text for `stopped` (sd:4184).

    The hub refused the write that would settle the entry, most often a
    build it moved past, so the entry stays `running` under a runner that is
    gone. Without this record the next run reclaimed it as a death. `outcome`
    is the end the runner could not write; without one the entry goes back
    to pending at `expected_head`, moved to a catch-up prepare pushed. Only a
    `hub_unavailable` stop is recorded: a lost claim writes nothing more. A
    record that cannot be written leaves the reclaim as it was, and says so.
    """
    if error.code != HUB_UNAVAILABLE:
        return str(error)
    record: dict[str, Any] = {"token": token, "reason": str(error)[:REASON_CHARS], "at": stamp_now()}
    if entry is not None:
        record.update(id=entry["id"], item=entry["item"], expected_head=entry["expected_head"])
    if outcome is not None:
        record["outcome"] = outcome
    try:
        write_hub_stop(queue, token, record)
        if entry is not None and tree is not None and outcome is None:  # written first: `origin` may take minutes
            write_hub_stop(queue, token, {**record, "expected_head": pushed_catch_up(
                tree, str(entry.get("branch") or ""), entry["expected_head"])})
    except OSError as failed:
        return f"{error} Its record could not be written ({failed}), so the next run reclaims the entry as dead."
    return str(error)


def write_hub_stop(queue: Queue, token: str, record: dict[str, Any]) -> None:
    """Write `record` whole or not at all, by a rename over the old one."""
    path = hub_stop_path(queue, token)
    path.parent.mkdir(parents=True, exist_ok=True)
    scratch = path.with_suffix(".tmp")
    scratch.write_text(json.dumps(record, sort_keys=True, default=str), encoding="utf-8")
    os.replace(scratch, path)


def hub_stops(queue: Queue) -> dict[str, Any]:
    """Each hub-stop record in the lane folder by its token; one that cannot be read or parsed is None."""
    found: dict[str, Any] = {}
    for path in queue.lock_file.parent.glob(f"{HUB_STOP_PREFIX}*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            record = None
        found[path.name.removeprefix(HUB_STOP_PREFIX).removesuffix(".json")] = (
            record if isinstance(record, dict) else None)
    return found


def drop_hub_stops(queue: Queue, tokens: set[str]) -> None:
    """Remove the records of `tokens`, once the write that settled their claims landed."""
    for token in tokens:
        with contextlib.suppress(FileNotFoundError):
            hub_stop_path(queue, token).unlink()


def claim_entry(queue: Queue, token: str, *, only: int | None = None) -> dict[str, Any] | None:
    """Take the first pending entry not held, by position, under a new holder; None when none.

    `only` limits the claim to that item's entry: a freeze window that excepts it (sd:13166).

    One transaction reads the lane host and claims, so a move is before the
    claim or after it. It refuses while another entry of the repository
    runs, whatever its lease says: a holder on another host whose lease
    passed may be asleep, not dead, and would merge beside this one once it
    woke (sd:4660). Its own host settles it once its pid is gone
    (`reclaim_dead`), or the operator releases it (`cancel`). A retried
    claim that finds its own token running landed before. While every build
    is stopped it takes none, a retried entry neither (sd:16451).
    """
    stopped: list[str | None] = [None]

    def allowed(connection: Any) -> None:
        sd_lib.import_sd_db()
        from sd_db.build import stop_said  # noqa: PLC0415 - after the helper
        host_check(queue)(connection)
        stopped[0] = stop_said(connection)

    def claim_first(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
        host = this_host()
        for row in entries:
            if row.get("status") != "running":
                continue
            holder = row.get("holder") or {}
            if holder.get("token") == token:
                return dict(row)
            busy = f"sd:{row.get('item')} is running under {holder.get('host')} pid {holder.get('pid')}"
            if holder.get("host") != host and lease_passed(row):
                busy += (f"; its lease passed at {row.get('lease_until')}, which is no proof that "
                         f"{holder.get('host')} stopped. That host settles it once its runner is gone; once you "
                         f"know it stopped, `sd-ship lane cancel {row.get('item')} --expected-claim "
                         f"{holder.get('token')}:{row.get('step')}` releases it")
            raise LaneError(f"{busy}; one entry of a repository runs at a time", code="lane_busy")
        for row in entries:
            if runnable(row) and (only is None or row.get("item") == only):
                if stopped[0]:
                    raise LaneError(stopped[0], code=BUILDS_STOPPED)
                row.update(status="running", started_at=stamp_now(), step="prepare",
                           holder={"host": host, "pid": os.getpid(), "token": token},
                           lease_until=prepare_lease())
                return dict(row)
        return None
    return runner_write(queue, claim_first, check=allowed)


def prepare_lease() -> str:
    """A prepare's lease: its own bound and `LEASE_SLACK_SECONDS`; `renew` sets it again before a second prepare.

    It was two prepares long, 14 hours, so a satellite runner that died held
    its lane on the hub for most of a day (sd:3481).
    """
    return stamp_at(time.time() + PREPARE_SECONDS + LEASE_SLACK_SECONDS)


def renew(queue: Queue, entry: dict[str, Any], token: str) -> None:
    """A new prepare lease while `token` holds `entry`, before its `--retry-review` prepare (sd:3481)."""
    runner_write(queue, lambda entries: held(entries, entry, token).update(lease_until=prepare_lease()))


class Moved(Stop):
    """The lane moved to another host before the merge; the entry is pending again at its place (sd:3283)."""


def advance(queue: Queue, entry: dict[str, Any], token: str, step: str = "merge",
            members: list[dict[str, Any]] | None = None, train: dict[str, str] | None = None) -> str:
    """The before-merge write: `step` and the merge lease, while `token` holds the entry on the lane host.

    `step` is `merge` before a lone merge, `prepare` after a resumed merge
    that needs one (`resumed_merge`, sd:15119), and `train` before a train's
    merge, which reclaim puts back to pending (sd:9923). Each of the
    train's `members` must still be runnable at its queued head in the
    same transaction, or `TRAIN_LEFT` refuses and nothing is written.

    The host is read in the write's transaction. Off it the entry goes back
    to pending at its place with `moved_off`, and `Moved` stops the run; a
    host that cannot be read stops it too, and reclaim settles the entry.

    `train` names the lead's prepared `head` and the train's `branch`. The
    row moves to the published head that prepare left (`prepared_head`),
    so a put-back or reclaim finds the lead where it can reconcile; a head
    no read could see holds the row (`head_unknown`) until a release, and
    marks it `TRAIN_PREPARING` so the claim after reads that head. The
    lead and each member keep `TRAIN_SENT`, which each one's next claim
    settles before any lone merge (`sent_train_settled`); a lone merge's
    write drops the lead's (review of sd:9923). Answers the head the row
    holds now, for the claim's own copy.
    """
    tree, branch = pathlib.Path(entry["worktree"]), str(entry.get("branch") or "")
    found = prepared_head(tree, branch, entry["expected_head"], train["head"]) if train else \
        pushed_catch_up(tree, branch, entry["expected_head"], queue, entry["item"])
    expected = found or str(entry["expected_head"])
    elsewhere: list[str] = []

    def read_host(connection: Any) -> None:
        try:
            found = sd_lib.lane_elsewhere(connection, hub_database(queue.environ), queue.repository)
        except Exception as error:  # noqa: BLE001 -- `LaneUnknown`, or a read fault it did not wrap
            fault = hub_fault_of(error)
            if fault is not None:  # `on_hub` names it `hub_unavailable`, which the stop's record keeps (sd:4184)
                raise fault from None
            raise Stop(f"Cannot read the lane host before the merge: {error}. No merge started; the next run "
                       "settles the entry.", code="lane_unknown") from None
        elsewhere[:] = [found] if found else []

    def to_merge(entries: list[dict[str, Any]]) -> None:
        row = held(entries, entry, token)
        now = {each["id"]: each for each in entries}
        gone = [member["item"] for member in members or ()
                if not runnable(now.get(member["id"]) or {})
                or now[member["id"]].get("expected_head") != member["expected_head"]]
        if gone:
            raise LaneError(f"{', '.join(f'sd:{item}' for item in gone)} left the queue, moved or is held "
                            "before the train merge", code=TRAIN_LEFT)
        if elsewhere:
            back_to_pending(row, expected, moved_off={"host": this_host(), "at": stamp_now()})
        else:
            row.update(step=step, lease_until=stamp_at(time.time() + MERGE_SECONDS + LANDING_SECONDS))
            if step == "prepare":  # the resumed merge needs a prepare: a put-back after it runs one too (sd:15119)
                row.pop("resume", None)
            if train:
                row.update(expected_head=expected, **{TRAIN_SENT: train["branch"]})
                row.pop("head_unknown", None)
                if found is None:  # the train may land the rewrite: a put-back here must not run the old head
                    row[TRAIN_PREPARING] = expected  # its next claim moves it to the rewrite (`settle_mark`)
                    row[TRAIN_PLACED] = train["head"]  # the rewrite prepare answered, not one a tree guesses
                    row.update(held=True, held_at=stamp_now(), head_unknown={"at": stamp_now(), "reason": (
                        f"the fence could not read origin/{branch} after prepare, so the head is unknown; "
                        f"`sd-ship lane release {entry['item']}` runs it again once that branch reads")})
            elif step == "merge":
                row.pop(TRAIN_SENT, None)
            ours = {member["id"] for member in members or ()}
            for each in entries:  # a cancel or hold reads it in its own write (`train_merging_stop`)
                if each["id"] in ours:
                    each["train_of"] = entry["id"]
                    if train:
                        each[TRAIN_SENT] = train["branch"]
                elif each.get("train_of") == entry["id"]:  # an earlier train of this lead left it
                    each.pop("train_of")
    runner_write(queue, to_merge, check=read_host)
    if elsewhere:
        raise Moved(f"{elsewhere[0]} sd:{entry['item']} is pending again at its place, for that host.",
                    code=LANE_ELSEWHERE)
    return expected if train else str(entry["expected_head"])


def owe_post_merge(queue: Queue, entry: dict[str, Any], token: str, outcome: dict[str, Any]) -> None:
    """Mark the running entry `post_merge: owed` once its merge landed, so a kill in the landing leaves the target
    owed on the entry reclaim fails (sd:4630). One try: when the hub refuses it, the merged `outcome` goes to a
    hub-stop record instead, which the next run's reclaim applies if this run dies before `finish_entry`."""
    try:
        update(queue, lambda entries: held(entries, entry, token).update(post_merge=POST_MERGE_OWED,
                                                                          release=RELEASE_OWED))
    except LaneError as error:  # unknown: the record covers a write that did not land; `settle_checkout` drops it
        record_hub_stop(queue, token, Stop(str(error), code=error.code), entry, outcome=outcome)


def finish_entry(queue: Queue, entry: dict[str, Any], token: str, outcome: dict[str, Any]) -> None:
    """Record a run entry's outcome while `token` holds it; a retry that finds its own outcome is done."""
    def mark_finished(entries: list[dict[str, Any]]) -> None:
        row = next((row for row in entries if row["id"] == entry["id"]), {})
        if (row.get("holder") or {}).get("token") == token and row.get("status") != "running":
            if row.get("status") == outcome.get("status"):
                return  # an earlier try landed unseen
        claimed = held(entries, entry, token)
        claimed.update(settled_outcome(claimed, outcome), finished_at=stamp_now())
        row.pop("lease_until", None)
    runner_write(queue, mark_finished)


def back_to_pending(row: dict[str, Any], expected: str, **fields: Any) -> None:
    """A running row back to pending at its place, its holder gone; `fields` say why.

    A row a train fenced (`TRAIN_SENT`) keeps the head the fence wrote:
    every caller's `expected` comes from a copy read before it, or from a
    hub-stop record of that copy (class pass of sd:9923).
    """
    for key in ("started_at", "holder", "step", "lease_until"):
        row.pop(key, None)
    row.update(status="pending", expected_head=row["expected_head"] if TRAIN_SENT in row else expected, **fields)


def worktrees(main: pathlib.Path) -> list[tuple[pathlib.Path, str]]:
    """Each worktree of the repository on this disk, with the branch it has checked out, or ''."""
    found: list[tuple[pathlib.Path, str]] = []
    for line in read_git(main, "worktree", "list", "--porcelain").stdout.splitlines():
        if line.startswith("worktree "):
            found.append((pathlib.Path(line.removeprefix("worktree ")), ""))
        elif line.startswith("branch refs/heads/") and found:
            found[-1] = (found[-1][0], line.removeprefix("branch refs/heads/"))
    return found


def held_branches(main: pathlib.Path) -> dict[str, str]:
    """Each local branch a worktree holds, with where: checked out, or being rebased or bisected (sd:5700).

    `git worktree list` shows a rebase or a bisect as a detached HEAD, so the
    state files of every worktree's git directory name those branches, as
    `git branch -D` reads them. A read that fails raises `PUBLISH_UNKNOWN`.
    """
    held = {branch: f"checked out in {tree}" for tree, branch in worktrees(main) if branch}
    common = main / read_git(main, "rev-parse", "--git-common-dir").stdout.strip()
    for gitdir in [common, *sorted(common.glob("worktrees/*"))]:
        for state in ("rebase-merge/head-name", "rebase-apply/head-name", "BISECT_START"):
            try:
                name = (gitdir / state).read_text(encoding="utf-8").strip().removeprefix("refs/heads/")
            except FileNotFoundError:
                continue
            except OSError as error:
                raise LaneError(f"cannot read {gitdir / state}: {error}", code=PUBLISH_UNKNOWN) from None
            if name:
                held.setdefault(name, f"being rebased or bisected in {gitdir}")
    return held


def unlanded(main: pathlib.Path, tip: str, base: tuple[str, str], heads: list[tuple[str, int]] | None) -> str | None:
    """Why `tip` is not proven landed on `base`, origin's default branch as (name, tip), or None (sd:5700).

    The proof is content, never history: a commit in a merged head's history
    may have been reverted before its squash, so it never landed (lane review
    round 1). `tip` is landed when merging it into `base` changes nothing, or
    when merging it into a merged lane head `H` from where it left `base`
    (`merge-tree --merge-base`) is clean and leaves `H`'s tree as it was: the
    squash landed that tree. `heads` are `(commit, committer time)`; one older
    than `tip`'s oldest commit off `base` is not asked. None for `heads`
    means this git cannot merge from a given base, so only the first proof
    runs. A read that fails raises `PUBLISH_UNKNOWN`.
    """
    name, commit = base
    if same_tree(main, read_git(main, "merge-tree", "--write-tree", "--allow-unrelated-histories", commit, tip,
                                ok=(0, 1)), commit):
        return None
    times = read_git(main, "log", "--format=%ct", f"{commit}..{tip}").stdout.split()
    fork = read_git(main, "merge-base", commit, tip, ok=(0, 1)).stdout.strip()
    for head in [head for head, when in heads or [] if when >= min(map(int, times), default=0)] if fork else []:
        if same_tree(main, read_git(main, "merge-tree", "--write-tree", f"--merge-base={fork}", head, tip,
                                    ok=(0, 1)), head):
            return None
    why = f"{len(times)} commit{'s' if len(times) != 1 else ''} not on origin/{name}, and no merged lane head holds its changes"
    return why if heads is not None else f"{why}; this git has no merge-tree --merge-base, so only a no-op merge proves it"


def same_tree(main: pathlib.Path, merged: subprocess.CompletedProcess[str], commit: str) -> bool:
    """Whether `merge-tree --write-tree` answered a clean merge whose tree is `commit`'s."""
    return merged.returncode == 0 and merged.stdout.split()[:1] == [read_git(main, "rev-parse", f"{commit}^{{tree}}").stdout.strip()]


def merges_from_a_base(main: pathlib.Path, commit: str) -> bool:
    """Whether this git's `merge-tree` merges from a given base (git 2.40): `commit` with itself, tried once."""
    done = publish_git(main, "merge-tree", "--write-tree", f"--merge-base={commit}", commit, commit)
    return done is not None and done.returncode == 0


def local_branches(main: pathlib.Path, default: str) -> dict[str, str]:
    """Each local branch but `default`, with its tip; a symbolic one is left out."""
    branches = {}
    for line in read_git(main, "for-each-ref", "--format=%(refname) %(objectname) %(symref)", "refs/heads").stdout.splitlines():
        ref, tip, *symref = line.split()
        if not symref and ref != f"refs/heads/{default}":
            branches[ref.removeprefix("refs/heads/")] = tip
    return branches


def known_heads(main: pathlib.Path, heads: list[str]) -> list[tuple[str, int]]:
    """Each of `heads` that names a commit here, with its committer time."""
    known = []
    for head in dict.fromkeys(head for head in heads if head):
        found = read_git(main, "log", "-1", "--format=%H %ct", f"{head}^{{commit}}", "--", ok=(0, 128)).stdout.split()
        if len(found) == 2:
            known.append((found[0], int(found[1])))
    return known


def why_kept(main: pathlib.Path, branch: str, tip: str, base: tuple[str, str], heads: list[tuple[str, int]] | None,
             held: dict[str, str]) -> str | None:
    """Why `branch` at `tip` stays, or None when it is proven landed; a read that fails says unknown."""
    if branch in held:
        return held[branch]
    try:
        return unlanded(main, tip, base, heads)
    except LaneError as error:
        return f"unknown: {error}"


def delete_branch(main: pathlib.Path, branch: str, tip: str) -> str | None:
    """`update-ref -d` of `branch` at `tip` after a fresh read of the worktrees; None once gone, else why it stays.

    `update-ref` ignores worktrees, and no lock keeps a checkout out between
    the read and the delete, so a second read follows the delete: a branch
    held by then, or a read that fails, is put back at `tip` (codex review).
    """
    try:
        held = held_branches(main).get(branch)
    except LaneError as error:
        return f"unknown: {error}"
    if held:
        return held
    done = publish_git(main, "update-ref", "-d", f"refs/heads/{branch}", tip)
    if done is None or done.returncode != 0:
        return f"the delete failed: {(done.stderr or done.stdout).strip()[-200:] if done else 'no answer'}"
    try:
        held = held_branches(main).get(branch)
    except LaneError as error:
        held = f"unknown after the delete: {error}"
    else:
        held = held and f"{held} during the delete"
    if not held:
        return None
    back = publish_git(main, "update-ref", f"refs/heads/{branch}", tip, "")
    return f"{held}; {'put back at its tip' if back is not None and back.returncode == 0 else f'put it back: git branch {branch} {tip}'}"


def prune_landed(main: pathlib.Path, heads: list[str], *, dry_run: bool = False) -> dict[str, Any]:
    """Delete each local branch of `main`'s repository that is proven landed; what went, and what stayed and why.

    `heads` are the merged lane heads; one missing here is left out. A branch
    that a worktree holds, or whose content `unlanded` cannot prove, stays,
    and `origin`'s default branch is never a candidate. Each delete is
    `update-ref -d` with the tip read before the check, after a fresh read of
    the worktrees, so a branch that moved or was checked out meanwhile stays.
    A read that fails for one branch keeps it; one that fails for all raises
    `PUBLISH_UNKNOWN`. Remote branches and worktrees are never touched.
    """
    default, base = origin_default(main)
    branches, held = local_branches(main, default), held_branches(main)
    # GitHub's own default stays when `policy.base` names another; one origin names no longer keeps both
    # usual names (sd:12894).
    if declared_base(main):
        advertised = advertised_default(main)[0]
        for spared in ([advertised] if advertised else ["main", "master"]):
            branches.pop(spared, None)
    known = known_heads(main, heads) if merges_from_a_base(main, base) else None
    reasons = {branch: why_kept(main, branch, tip, (default, base), known, held) for branch, tip in sorted(branches.items())}
    landed_now = [{"branch": branch, "tip": branches[branch]} for branch, why in reasons.items() if why is None]
    if not dry_run:
        reasons.update({row["branch"]: delete_branch(main, row["branch"], row["tip"]) for row in landed_now})
    deleted = [] if dry_run else [row for row in landed_now if reasons[row["branch"]] is None]
    kept = [{"branch": branch, "tip": branches[branch], "reason": why} for branch, why in reasons.items() if why]
    return {"base": f"origin/{default} {base}", "dry_run": dry_run, "landed": landed_now, "deleted": deleted,
            "kept": kept}
