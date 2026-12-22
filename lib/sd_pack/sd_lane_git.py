"""Lane git reads: a ref's tip, catch-up and merged-back checks, the advertised default branch.

Part of `sd_lane`, split by verb (pack sd:11310); it imports `sd_lane_base` only.
"""

from __future__ import annotations

import pathlib
import subprocess
from typing import Any

from sd_lane_base import (
    CATCH_UPS,
    PUBLISH_UNKNOWN,
    LaneError,
    Queue,
    declared_base,
    on_hub,
    publish_git,
    require_sd_db,
)


def read_git(tree: pathlib.Path, *args: str, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    """`git <args>` in `tree` for a runner decision; a failure raises `PUBLISH_UNKNOWN`, never a "no"."""
    done = publish_git(tree, *args)
    if done is None or done.returncode not in ok:
        said = (done.stderr or done.stdout).strip()[-300:] if done is not None else "no answer"
        raise LaneError(f"git {args[0]} failed in {tree} ({said}); the entry is not skipped.", code=PUBLISH_UNKNOWN)
    return done


def catch_up_of(tree: pathlib.Path, commit: str, expected: str) -> bool:
    """Whether `commit` is prepare's catch-up of `expected`, or a chain of them (sd:3283).

    Prepare's catch-up is `git merge --no-ff origin/<default branch>`, and a
    conflict aborts it, so each link must be just that: a merge whose second
    parent is on `origin`'s default branch and whose tree is the clean merge
    of its parents. A merge of anything else, or one with edits of its own, is
    scope no review saw, so the entry skips `HEAD_MOVED`. Each prepare that
    pushed a catch-up and was then put back or reclaimed adds a link, so the
    chain is at most `CATCH_UPS` long; a merged-back reviewed catch-up
    (`merged_back`) can add one more each. A read that fails raises `PUBLISH_UNKNOWN`.
    """
    default: list[str] = []
    for _ in range(2 * CATCH_UPS if commit != expected else 0):
        parents = read_git(tree, "rev-list", "--parents", "-n", "1", commit).stdout.split()[1:]
        if (len(parents) != 2 or not clean_merge(tree, commit, *parents)
                or not (landed(tree, parents[1], default) or merged_back(tree, parents, default))):
            return False
        if parents[0] == expected:
            return True
        commit = parents[0]
    return False


def merged_back(tree: pathlib.Path, parents: list[str], default: list[str], depth: int = CATCH_UPS) -> bool:
    """sd:4925. Whether `parents[1]` is a clean merge of `parents[0]`'s history and the base, or of such merges.

    Prepare merges back a reviewed catch-up that a dropped lane worktree
    took with it (`dropped_catch_up`), so the review continues from it. Its
    first parent is in the head's history or such a merge; its second is
    on the base or such a merge, never a side commit.
    """
    commit, head = parents[1], parents[0]
    inner = read_git(tree, "rev-list", "--parents", "-n", "1", commit).stdout.split()[1:]
    if depth <= 0 or len(inner) != 2 or not clean_merge(tree, commit, *inner):
        return False
    first = (read_git(tree, "merge-base", "--is-ancestor", inner[0], head, ok=(0, 1)).returncode == 0
             or merged_back(tree, [head, inner[0]], default, depth - 1))
    return first and (landed(tree, inner[1], default) or merged_back(tree, [head, inner[1]], default, depth - 1))


def clean_merge(tree: pathlib.Path, commit: str, first: str, second: str) -> bool:
    """Whether `commit`'s tree is what git's merge of `first` and `second` makes, with no conflict and no edit."""
    merged = read_git(tree, "merge-tree", "--write-tree", first, second, ok=(0, 1))
    return merged.returncode == 0 and merged.stdout.split()[:1] == [read_git(tree, "rev-parse", f"{commit}^{{tree}}").stdout.strip()]


def landed(tree: pathlib.Path, commit: str, default: list[str]) -> bool:
    """Whether `commit` is on `origin`'s default branch; `default` keeps its tip, read once per check."""
    if not default:
        default.append(origin_default(tree)[1])
    return read_git(tree, "merge-base", "--is-ancestor", commit, default[0], ok=(0, 1)).returncode == 0


def advertised_default(tree: pathlib.Path) -> tuple[str | None, str | None]:
    """The default branch `origin` advertises and its tip, either None when it names none."""
    listed = [line.split("\t") for line in read_git(tree, "ls-remote", "--symref", "origin", "HEAD").stdout.splitlines()]
    name = next((ref.removeprefix("ref: refs/heads/") for ref, *rest in listed
                 if rest == ["HEAD"] and ref.startswith("ref: refs/heads/")), None)
    return name, next((ref for ref, *rest in listed if rest == ["HEAD"] and not ref.startswith("ref: ")), None)


def origin_default(tree: pathlib.Path) -> tuple[str, str]:
    """The default branch `origin` advertises and its tip, fetched when missing here; no answer raises `PUBLISH_UNKNOWN`.

    A row's `policy.base` stands in for the advertised default: the lane lands there (sd:12894).
    """
    declared = declared_base(tree)
    name: str | None
    tip: str | None
    if declared:
        listed = [line.split("\t") for line in
                  read_git(tree, "ls-remote", "origin", f"refs/heads/{declared}").stdout.splitlines()]
        name = declared
        tip = next((ref for ref, *rest in listed if rest == [f"refs/heads/{declared}"]), None)
    else:
        name, tip = advertised_default(tree)
    if not name or not tip:
        raise LaneError(f"origin advertised no default branch to {tree}; the entry is not skipped.",
                        code=PUBLISH_UNKNOWN)
    if read_git(tree, "rev-parse", "--verify", "--quiet", f"{tip}^{{commit}}", ok=(0, 1)).returncode != 0:
        read_git(tree, "fetch", "-q", "--no-tags", "origin", f"+refs/heads/{name}:refs/remotes/origin/{name}")
    return name, tip


def caught_up(worktree: pathlib.Path, expected: str) -> str:
    """`expected`, or the worktree's HEAD when that is prepare's catch-up of it.

    A retried entry starts there (sd:3239, sd:3254); any other move of HEAD
    still skips the entry. A read that fails raises `PUBLISH_UNKNOWN`.
    """
    head = read_git(worktree, "rev-parse", "HEAD").stdout.strip()
    return head if catch_up_of(worktree, head, expected) else expected


def at_head(tree: pathlib.Path, expected: str) -> bool:
    """Whether `tree`'s HEAD is `expected` or its catch-up merge, the heads the runner prepares."""
    head = read_git(tree, "rev-parse", "HEAD").stdout.strip()
    return head == expected or catch_up_of(tree, head, expected)


def pushed_catch_up(tree: pathlib.Path, branch: str, expected: str, queue: Queue | None = None,
                    item: Any = None) -> str:
    """`origin/<branch>` when it is the catch-up merge of `expected` that prepare pushed, else `expected` (sd:3283).

    Given the `queue` and the entry's `item`, also when it is the rebase of
    `expected` its prepare pushed (`prepared_rebase`, sd:10223). A put-back
    reads `origin` only for this, so `expected_head` always names a
    published commit. A catch-up only in the worktree, or a read that fails,
    keeps `expected`; this host's worktree rule (`checkout_for`) accepts that
    catch-up, and the claim reads the receipt again.
    """
    listed = publish_git(tree, "ls-remote", "origin", f"refs/heads/{branch}") if branch else None
    tip = (listed.stdout.split() or [""])[0] if listed is not None and listed.returncode == 0 else ""
    try:
        if tip and catch_up_of(tree, tip, expected):
            return tip
        return tip if queue is not None and prepared_rebase(queue, branch, item, expected, tip) else expected
    except LaneError:  # unknown keeps the published head
        return expected


def prepared_rebase(queue: Queue, branch: str, item: Any, expected: str, tip: str) -> bool:
    """Whether `tip` is the rewrite of `expected` that `sd-ship prepare` saved for `item` on `branch` (sd:10223).

    A rebase policy's prepare rewrites the branch and force-pushes it; its
    ship receipt keeps `rebase_tip`, the commit it wrote and the head it
    rewrote (`from`). That record is the proof, so no tree is compared and
    the queued commit need not be on this disk (sd:10312). A receipt with
    no `from`, an older prepare's, proves nothing. A read that fails raises
    `LaneError`: unknown, not a skip.
    """
    try:
        number = int(str(item))
    except ValueError:
        return False
    if not (branch and tip and expected and tip != expected):
        return False
    require_sd_db()
    from sd_db import ship  # noqa: PLC0415
    from sd_db.workflow import WorkflowError  # noqa: PLC0415

    def rebase_receipt(connection: Any) -> Any:
        try:
            return ship.read(connection, ship.receipt_key(queue.repository, branch, number))[1]
        except WorkflowError as error:
            raise LaneError(f"sd:{number}'s ship receipt for {branch} cannot be read ({error}), so whether "
                            f"{tip} is its prepare's rebase is unknown", code=PUBLISH_UNKNOWN) from None
    found = on_hub(queue, rebase_receipt, write=False)
    saved = found.get("rebase_tip") if isinstance(found, dict) else None
    return isinstance(saved, dict) and saved.get("commit") == tip and saved.get("from") == expected
