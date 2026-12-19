"""Lane core: constants, `LaneError`, the queue file, hub reads and writes, publish and enqueue's add.

Part of `sd_lane`, split by verb (pack sd:11310). The sibling modules import from here;
this module imports none of them.
"""

from __future__ import annotations

import calendar
import contextlib
import dataclasses
import fcntl
import json
import os
import pathlib
import re
import secrets
import sqlite3
import subprocess
import time
from typing import Any, Callable, Iterator, Mapping

import sd_lib
import sd_ship_workflow

BIN = pathlib.Path(__file__).resolve().parents[2] / "bin"
ROOT_VARIABLE = "SD_LANE_ROOT"
#: Each also covers its gate's slot wait, which has its own bound (sd:2611).
PREPARE_SECONDS = 3 * 3600 + sd_lib.GATE_SLOT_SECONDS
MERGE_SECONDS = 3 * 3600 + sd_lib.GATE_SLOT_SECONDS
MERGE_WAIT_SECONDS = 2100
#: The pauses before each in-place retry of a merge GitHub failed transiently (sd:12215):
#: a merge sent to the queue's back for an HTTP 500 waited hours behind eight entries.
MERGE_RETRY_PAUSES = (30, 90, 180)
#: A runner's limit, at which it TERMs itself (`term_at_job_limit`), as the lane-run cron job's JOB_TIMEOUT
#: did before its runners left its session (sd:3287, sd:13467); 180m since the gate's bound became a
#: setting up to `sd_lib.GATE_CHECK_MAX` (sd:12683).
JOB_SECONDS = 180 * 60
#: How long a stopped run waits for its cancelled speculative gate, once after
#: SIGTERM and once after SIGKILL (sd:3361).
CANCEL_SECONDS = 10
#: How many entries ahead of their turn the runner gates, one gate each, on the landings predicted before them.
DEPTH = 2
#: The lines a gate writes when it ends: the pack's test runner, `make`'s own
#: failure, and the system repository's check script.
GATE_END = re.compile(r"run-tests: end head=|check\.sh: every suite passed|make: \*\*\*")
WATCH_MINUTES = 3
#: How often `watch --item` reads the queue again (sd:3565).
WATCH_PAUSE = 30
#: Prepare's delivery choices; an entry carries one and forwards it unchanged.
CLAIMS = ("deliver", "associate-only")
#: The relative places `move` takes besides a 1-based position among pending entries.
PLACES = ("up", "down", "top")
#: `(argv, log) -> sd-ship's JSON answer`; the log receives the step's whole output.
Ship = Callable[[list[str], pathlib.Path], dict[str, Any]]
#: `(root, head, base) -> the gate's result`: the next entry's gate on a predicted landing (sd:2586).
Gate = Callable[[pathlib.Path, str, str], dict[str, Any]]
#: Entries one train gates at once when `sd.lane_train` is unset (sd:9899, 3 -> 6 by sd:13236); 1 is the lane before trains.
TRAIN = 6
#: `(item, body, main checkout) -> what happened`: the landing's item note (sd:2568). `note_ended` also
#: passes `kind=`, `comment` or `followup` (sd:7357).
Note = Callable[..., str]
#: The codes of an entry that stops `prepared` for want of merge authority (sd:3132).
RUNNER_MERGE_MANUAL = "runner_merge_manual"
RUNNER_MERGE_UNKNOWN = "runner_merge_unknown"
#: How much of `sd-ship`'s refusal a failed entry keeps as its `reason`; a gate failure's leads with the
#: failing test, which a 600-character cut lost (sd:3476). The step's log keeps the whole output.
REASON_CHARS = 2000
#: The runs that put an entry back after a hub fault before the next fault fails it (sd:3239).
HUB_RETRIES = 2
#: The runs that put an entry back after a retryable prepare refusal that spent no review pass (sd:3478).
RETRYABLE_RETRIES = 1
#: Retryable refusals the lane does not put back: a failed gate runs again only when asked (sd:3478).
NOT_PUT_BACK = frozenset({"gate_failed"})
#: The refusal of a gate whose slot wait ran out at the bound the runner gave it: no gate ran (pack sd:7412).
SLOT_WAIT = sd_ship_workflow.GATE_SLOT_WAIT
#: The ends short of a merge: `retry` queues such an entry again, with its texts (sd:3254), and a cancelled
#: one at the head the caller read (sd:3389).
BLOCKED = ("failed", "skipped", "prepared")
#: The ends whose entry notes each item it carries (`note_ended`, sd:5963), as the retired runner noted its runs.
NOTED = ("failed", "skipped")
#: How each `note_ended` body starts: of the lane's own notes, only these are blockers a pass answers (sd:7357).
LANE_ENDED = tuple(f"Lane {status} in " for status in NOTED)
#: The `note.session` every `default_note` write records (build/sd-1423 review): the lane's own
#: followups are told apart by who wrote them, since an operator can paste the lane's text.
LANE_SESSION = "sd-lane"


def lane_note(session: object, body: object) -> bool:
    """Whether a note is a blocker `note_ended` wrote: the lane's session and its opening. The lane's
    `Release:` and `Post-merge:` followups are its too, but a later merge answers neither."""
    return session == LANE_SESSION and str(body).startswith(LANE_ENDED)


class LaneError(RuntimeError):
    """A lane command that cannot do what it was asked; nothing was changed. `code` is a stable refusal name, or None."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class Stop(LaneError):
    """A runner write that cannot land: its claim was voided, or the hub stayed down past `WRITE_RETRY_SECONDS`."""


class BuildRefused(LaneError):
    """A `hub_unavailable` refusal no retry in this process can pass (`sd_ship_workflow.BUILD_FAULTS`, sd:3359).
    `fault` is the `sd_db` refusal `on_hub` read it from: a watch asks it which build the hub runs (sd:14471)."""

    fault: BaseException | None = None


#: The refusal code of a cancel, move, hold or release whose `--expected-revision` no longer matches (sd:2717).
STALE_REVISION = "stale_revision"
#: The refusal code of a retry whose `--expected-head` is not the head of the item's last entry (sd:3268).
STALE_HEAD = "stale_head"
#: A last entry the dashboard's Fix (`sd_db.build.lane_fix`, pack sd:8584) cancelled and handed to a builder: its
#: worktree is the builder's, so `retry` refuses it.
HANDED_BACK = "handed_back"
#: sd:10287. Past `ROUND_CAP` counted review rounds of an item (`reads.review_costs`: build and lane rounds
#: together), a re-prepare of the head a lane review blocked waits on the lead's rulings: refused `UNRULED`.
ROUND_CAP, UNRULED = 3, "unruled_blockers"
#: pack sd:13602 (ruling #125202). An entry at this round of its item or later, its place among the item's entries
#: as `lane list` prints it (`item_rounds`), is added `TRIPPED` (`trip_breaker`): the lead splits the item, or
#: overrides with `sd-ship lane release`, which makes that one entry pending.
BREAKER_ROUND = 6
#: A tripped entry's status, `sd_db.reads.LANE_TRIPPED`: its own word, not a held pending entry, so a reader of
#: pending or live entries that does not know it counts it in neither (lane review of pack sd:13602).
TRIPPED = "tripped"
#: An entry on a build bundle's branch would deliver a member the operator cancelled on its own (sd:9222).
MEMBER_LEFT = "member_cancelled_alone"
#: A `Closes:` trailer cites a blocked item that no `--item` names and no `Refs:` keeps (sd:9918).
CITED_BLOCKED = "cited_blocked"
#: Set on every `sd-ship` the runner starts: a lane prepare never renews a delivery claim, even once a forced
#: runner stop leaves it running under another parent (sd:9335).
LANE_CHILD = "SD_LANE_CHILD"
#: The refusal code of a cancel whose `--expected-claim` no longer holds the item's running entry (sd:3330).
STALE_CLAIM = "stale_claim"
#: The refusals of a cancelled entry's retry (sd:3389): its item has a newer entry, or merged at its head.
SUPERSEDED, ALREADY_MERGED = "superseded", "already_merged"
#: The refusal code of a lane verb whose hub database did not answer; a write may have landed (sd:3282).
HUB_UNAVAILABLE = "hub_unavailable"
#: The code of a runner write whose claim token no longer holds its entry: a reclaim or a release voided it.
CLAIM_LOST = "claim_lost"
#: A publish whose read, fetch or push failed: `origin` may have moved, so the answer is unknown, not "no".
PUBLISH_UNKNOWN = "publish_unknown"
#: The definite publish answers: the head's commit is in neither place, or the remote branch and the head diverged.
HEAD_GONE, BRANCH_DIVERGED = "head_gone", "branch_diverged"
#: The definite publish answer for no branch or `origin`'s default branch: only a pull request lands there.
DEFAULT_BRANCH = "default_branch"
#: The skips of an entry with no checkout here (sd:3283): `origin/<branch>` is past the queued head and its
#: catch-up merge, or a local branch of that name is at another commit; `HEAD_GONE` when `origin` has no branch.
HEAD_MOVED, BRANCH_BUSY = "head_moved", "branch_busy"
#: The refusal code of an enqueue whose branch holds another open entry's head (sd:6493).
STACKED = "stacked_branch"
#: The refusal code of an enqueue whose head conflicts with origin's default branch, as prepare's merge would (sd:12837).
MERGE_CONFLICT = "merge_conflict"
#: The code of a lane verb off its lane host, and of an `sd-ship merge` that met a lane move (sd:3003).
LANE_ELSEWHERE = "lane_elsewhere"
#: Each entry is the latest `state` row, kind `checkpoint`, of its key `lane:v1:<owner/repo>:<id>` (sd:3282).
KEY_PREFIX = "lane:v1:"
#: A runner write that meets a hub fault is tried every `WRITE_PAUSE` seconds for this long, then the run stops.
WRITE_RETRY_SECONDS = 600
WRITE_PAUSE = 30
#: The reclaim of a dead holder in prepare that fails its entry instead of putting it back, so a crash loop stops.
RECLAIMS = 3
#: A runner stopped by a hub fault while it held a claim leaves `<lane>/queue/<prefix><token>.json` (sd:4184).
HUB_STOP_PREFIX = "hub-stop-"
#: A merge lease is `MERGE_SECONDS` and this long for the landing.
LANDING_SECONDS = 1800
#: The bound on the main checkout's `make post-merge` after a run that merged (sd:3566).
POST_MERGE_SECONDS = 600
#: A merged entry's `post_merge` until a run claims its target; then the claim, then `{"ran", "at"}` (sd:4630).
POST_MERGE_OWED = "owed"
#: A merged entry's release obligation, written with the merge as `post_merge` is (sd:6881); `release_chain`
#: turns it into a chain when the policy declares `release`, else leaves it for when one does.
RELEASE_OWED = "owed"
#: The `make_post_merge` answers of a target that never started: its entries stay owed, and the next run retries.
#: The third is a refresh that waited out its bound on another lane's runner and moved nothing (sd:11538).
NOT_STARTED = ("make post-merge unknown", "make post-merge did not start", "make post-merge waited for a busy lane")
#: The line `refresh_drain.py` prints when a refresh refuses on a busy lock, as a whole stderr line: it guarantees
#: nothing moved. Any other refusal or failure is a failure (sd:11538).
BUSY_REFUSAL = re.compile(r"^repo-sync\.sh refresh: refused, nothing moved: still waiting for [^\n]+ after \d+s$",
                          re.MULTILINE)
#: After this long a run starts no new entry (sd:3287): one started just inside it, the longest entry seen,
#: then `make post-merge` and five minutes of the run's own reads and landings end before the job TERMs the
#: runner. A 55-minute budget assumed 30 to 45 minutes an entry, and runners died mid-merge (sd:3481).
def entry_seconds(environ: Mapping[str, str] | None = None) -> int:
    """The longest entry, claim to end: its gate's bound and five minutes. A gate that timed out at one hour
    took 61 to 64 minutes (sd:3481); the bound is the setting `sd.gate_check_seconds` (sd:12683)."""
    return sd_lib.gate_check_seconds(environ) + 5 * 60


def run_budget_seconds(environ: Mapping[str, str] | None = None) -> int:
    """After this long a run claims no new entry; above 0 while the gate's bound is at most `GATE_CHECK_MAX`."""
    return JOB_SECONDS - entry_seconds(environ) - POST_MERGE_SECONDS - 5 * 60
#: A claim's lease beyond its prepare's bound: the checkout before it and the writes after (sd:3481).
LEASE_SLACK_SECONDS = 1800
#: The bound on the screenshots of a branch's changed dashboard pages, inside that slack (sd:6728).
SHOTS_SECONDS = 300
#: A `post-merge` rule in a Makefile, not a `post-merge :=` variable.
POST_MERGE_RULE = re.compile(r"^post-merge\s*:(?!=)", re.MULTILINE)
#: The bound on one `git` step of a publish: a fetch or a push crosses the network.
PUBLISH_SECONDS = 300
#: The longest chain of catch-up merges an entry's head may carry: one per prepare that pushed a catch-up
#: and was then reclaimed or put back, so every reclaim, hub retry and retryable retry fits (sd:3283, sd:3478).
CATCH_UPS = RECLAIMS + HUB_RETRIES + RETRYABLE_RETRIES + 1


@dataclasses.dataclass(frozen=True)
class Queue:
    """One repository's queue in the hub database, and this machine's lane folder for its logs and its runner lock."""

    repository: str
    lane: pathlib.Path
    environ: dict[str, str]

    @property
    def lock_file(self) -> pathlib.Path:
        return self.lane / "queue" / "runner.lock"


def lane_root(environ: dict[str, str]) -> pathlib.Path:
    """Where every repository's lane folder lives: the variable, the setting, or the state default."""
    value = environ.get(ROOT_VARIABLE) or sd_lib.core_setting("lane_root", environ)
    if value:
        return pathlib.Path(os.path.expanduser(value))
    state = environ.get("XDG_STATE_HOME") or os.path.join(environ.get("HOME") or os.path.expanduser("~"), ".local/state")
    return pathlib.Path(state) / "sd" / "lanes"


def refresh_waiting(environ: dict[str, str]) -> str | None:
    """Why the runner claims no next entry while a refresh waits for the lanes, or None (sd:11207).

    `repo-sync.sh refresh` and `follow` hold `refresh.lock` in the lane root
    while they wait for every runner lock. A runner kept its lock while its
    queue had entries, so a refresh on a busy lane never got a turn. A shared
    probe never waits and does not block another runner's probe; the entry
    already run has finished, and the refresh's own drain restarts nothing:
    the next run after it takes the pending entries.
    """
    lock = lane_root(environ) / "refresh.lock"
    try:
        handle = os.open(lock, os.O_RDONLY)
    except OSError:  # no refresh ever ran here, so none waits
        return None
    try:
        fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return f"a refresh waits for the lanes (it holds {lock}); the next run takes the pending entries"
    finally:
        os.close(handle)
    return None


def lane_dir(root: pathlib.Path, environ: dict[str, str]) -> pathlib.Path:
    """This repository's lane folder, named after its main checkout, so every worktree shares it."""
    return lane_root(environ) / sd_lib.main_worktree_root(root).resolve().name / "lane"


def queue_path(root: pathlib.Path, environ: dict[str, str]) -> pathlib.Path:
    """The path `lane list` names as its queue: its folder's parent is the lane folder, which the Queue page reads."""
    return lane_dir(root, environ) / "queue" / "queue.json"


def require_sd_db() -> None:
    """Make `sd_db` importable through `sd_lib.import_sd_db`, or refuse: the queue lives in its database."""
    imported = sd_lib.import_sd_db()
    if imported.module is None:
        raise LaneError(f"the lane queue lives in the workflow database: {imported.problem}", code=HUB_UNAVAILABLE)


def hub_database(environ: dict[str, str]) -> Any:
    """The workflow database: the file on the hub, the hub's over the tailnet on a satellite."""
    require_sd_db()
    from sd_db.database import default_path  # noqa: PLC0415
    return default_path(environ.get("HOME"))


def this_host() -> str:
    require_sd_db()
    from sd_db.ship import (
        this_host as host,  # noqa: PLC0415 -- the one host name the lane host rows use
    )
    return host()


def runnable(row: dict[str, Any]) -> bool:
    """A pending entry, not held: the lane host runs it from whichever host enqueued it (sd:3283)."""
    return row.get("status") == "pending" and not row.get("held")


def lease_passed(row: dict[str, Any]) -> bool:
    """Whether a running entry's `lease_until` is past; a lease that is missing or unreadable has not passed."""
    try:
        return calendar.timegm(time.strptime(str(row["lease_until"]), "%Y-%m-%dT%H:%M:%SZ")) < time.time()
    except (KeyError, ValueError, OverflowError):
        return False


def repository_of(root: pathlib.Path) -> str | None:
    """`owner/name`, lower-cased, of the GitHub repository `root`'s origin names, or None."""
    require_sd_db()
    from sd_db.protection import github_slug  # noqa: PLC0415
    found = github_slug(lane_git(sd_lib.main_worktree_root(root), "config", "--get", "remote.origin.url") or "")
    return "/".join(found).lower() if found else None


def queue_for(root: pathlib.Path, environ: dict[str, str]) -> Queue:
    """The queue of the repository `root` is a checkout of; one whose origin names no GitHub repository has none."""
    repository = repository_of(root)
    if repository is None:
        raise LaneError(f"{root} has no lane: its origin names no GitHub repository, so prepare could not open "
                        "its pull request either")
    return Queue(repository, lane_dir(root, environ), environ)


def on_hub(queue: Queue, work: Callable[[Any], Any], *, write: bool = True) -> Any:
    """`work(connection)` in one hub database transaction, `BEGIN IMMEDIATE`; it replaces the queue file's lock.

    Local on the hub, over the tailnet session on a satellite. The read, the
    check and the write sit in one transaction, so a revision or head check
    keeps its meaning. A fault of the database or its session refuses with
    `HUB_UNAVAILABLE`: an unknown answer, since a write may have landed.
    `write=False` reads in a plain `BEGIN` on a read-only connection: one
    snapshot, and no write lock to wait on or hold (pack sd:7042).
    """
    require_sd_db()
    from sd_db.database import connect, transaction  # noqa: PLC0415
    from sd_db.errors import SdDbError  # noqa: PLC0415
    try:
        connection = connect(hub_database(queue.environ), write=write)
        try:
            if write:
                with transaction(connection):
                    return work(connection)
            connection.execute("BEGIN")
            try:
                return work(connection)
            finally:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
        finally:
            connection.close()
    except (SdDbError, sqlite3.Error, OSError, EOFError) as error:
        text = (f"The hub database did not answer: {type(error).__name__}: {error}. A write may have "
                "landed; `sd-ship lane list` shows the queue once the hub answers.")
        if not sd_ship_workflow.is_hub_fault(error, sd_ship_workflow.BUILD_FAULTS):
            raise LaneError(text, code=HUB_UNAVAILABLE) from None
        refused = BuildRefused(text, code=HUB_UNAVAILABLE)
        refused.fault = error
        raise refused from None


def _key_range(prefix: str) -> tuple[str, str]:
    """The bounds of the keys that start with `prefix`, which ends in `:`: `;` sorts right after `:`.

    A range uses the `state_by_kind_key` index; `substr(key, ...)` scanned every checkpoint row (pack sd:10077).
    """
    return prefix, prefix[:-1] + ";"


def stored(connection: Any, repository: str) -> list[dict[str, Any]]:
    """The latest row of each of `repository`'s entry keys, in queue order; older rows are each entry's history.

    `sd_db.workflow.lane_stored` reads them, so an edit of a hotfix mark reads the lane the same way."""
    require_sd_db()
    from sd_db.workflow import lane_stored  # noqa: PLC0415
    return lane_stored(connection, repository)


def store(connection: Any, repository: str, entry: dict[str, Any]) -> None:
    """A new row of `entry` under its key (`sd_db.workflow.lane_store`)."""
    require_sd_db()
    from sd_db.workflow import lane_store  # noqa: PLC0415
    lane_store(connection, repository, entry)


def update(queue: Queue, change: Callable[[list[dict[str, Any]]], Any],
           check: Callable[[Any], None] | None = None) -> Any:
    """One read-modify-write: `change` edits the entries, each entry it changed or added gets a new row.

    `check(connection)` runs first in the same transaction, and refuses by raising. An entry `change` put back
    from running to pending is placed by its item's hotfix mark now (`sd_db.workflow.place_requeued`, sd:12767).
    """
    def work(connection: Any) -> Any:
        if check is not None:
            check(connection)
        entries = stored(connection, queue.repository)
        before = {row["id"]: json.dumps(row, sort_keys=True) for row in entries}
        running = {row["id"] for row in entries if row.get("status") == "running"}
        answer = change(entries)
        requeued = [row for row in entries if row["id"] in running and row.get("status") == "pending"]
        if requeued:
            from sd_db.workflow import place_requeued  # noqa: PLC0415 - `stored` required sd_db
            for row in requeued:
                place_requeued(connection, queue.repository, entries, row)
        for row in entries:
            if before.get(row["id"]) != json.dumps(row, sort_keys=True):
                store(connection, queue.repository, row)
        return answer
    return on_hub(queue, work)


def read_queue(queue: Queue) -> list[dict[str, Any]]:
    return on_hub(queue, lambda connection: stored(connection, queue.repository), write=False)


def runner_write(queue: Queue, change: Callable[[list[dict[str, Any]]], Any],
                 check: Callable[[Any], None] | None = None) -> Any:
    """`update` for the runner: a hub fault is tried again every `WRITE_PAUSE` seconds, up to `WRITE_RETRY_SECONDS`.

    Then it raises `Stop`, and the run stops; a write that landed unseen is
    found by the next try or the next run, under the claim's token. A hub
    that refuses this process's build (`BuildRefused`) stops it at once
    (sd:3359): no retry in this process can pass, and the `repo-sync.sh
    follow` that clears it waits for the runner lock the retry would hold.
    """
    deadline = time.monotonic() + WRITE_RETRY_SECONDS
    while True:
        try:
            return update(queue, change, check)
        except Stop:
            raise
        except BuildRefused as error:
            raise Stop(f"{error} This process keeps the build it loaded, so the runner stops now and frees its "
                       "lock; the next run settles the entry.", code=HUB_UNAVAILABLE) from None
        except LaneError as error:
            if error.code != HUB_UNAVAILABLE:
                raise
            if time.monotonic() >= deadline:
                raise Stop(f"{error} The runner stops; the next run settles the entry.", code=HUB_UNAVAILABLE) from None
        time.sleep(WRITE_PAUSE)


@contextlib.contextmanager
def runner_lock(queue: Queue) -> Iterator[bool]:
    """This machine's runner lock for the repository, never waited for: True when held, False when busy."""
    queue.lock_file.parent.mkdir(parents=True, exist_ok=True)
    with open(queue.lock_file, "a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


def lane_git(worktree: pathlib.Path, *args: str) -> str | None:
    return sd_lib.git_output(list(args), worktree)


def stamp_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def stamp_at(seconds: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(seconds))


def entry_id() -> str:
    """`<UTC stamp>-<8 hex>`, made once at enqueue: the last part of the entry's key."""
    return f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{secrets.token_hex(4)}"


def shown(row: Any) -> Any:
    """An entry as a verb prints it: the body and acceptance texts as their sizes."""
    if not isinstance(row, dict):
        return row
    texts = {f"{key}_bytes": len(row[key].encode()) for key in ("body", "acceptance") if isinstance(row.get(key), str)}
    return {**{key: value for key, value in row.items() if key not in ("body", "acceptance")}, **texts}


def publish_git(root: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=PUBLISH_SECONDS,
                              check=False, env=sd_lib.without_fsmonitor(os.environ))
    except (OSError, subprocess.SubprocessError):
        return None


def declared_base(tree: pathlib.Path) -> str | None:
    """The row's `policy.base` for `tree`, or None when it declares none (sd:12894); an unread row raises."""
    try:
        return sd_lib.policy_base(tree)
    except sd_lib.ConfigError as error:
        raise LaneError(f"the repository's policy was not read, so its base branch is unknown: {error}; "
                        "nothing moved", code=HUB_UNAVAILABLE) from None


def lane_base(tree: pathlib.Path) -> str:
    """The branch the lane lands onto: `policy.base`, else `origin/HEAD` as `tree` holds it; "" for neither."""
    return declared_base(tree) or \
        (lane_git(tree, "symbolic-ref", "--short", "refs/remotes/origin/HEAD") or "").removeprefix("origin/")


def check_target(declared: str | None, default: str, check: Callable[[str], None] | None,
                 answer: Callable[..., Any]) -> None:
    """`check` on the branch the entry lands on: `declared`, fetched first so the checks read `origin/<base>`
    as fresh as the default's advertised tip, else `default` (sd:12894)."""
    if check is None:
        return
    if declared:
        answer("fetch", "-q", "--no-tags", "origin", f"+refs/heads/{declared}:refs/remotes/origin/{declared}")
    check(declared or default)


def publish_head(root: pathlib.Path, branch: str, head: str,
                 check: Callable[[str], None] | None = None,
                 ahead: Callable[[str], str | None] = lambda tip: None) -> str | None:
    """Put `head` on `origin/<branch>`; None once it is there, else `DEFAULT_BRANCH`, `HEAD_GONE` or `BRANCH_DIVERGED` (sd:3282).

    Another host runs an entry only from a commit on `origin`. The one push is
    `<head>:refs/heads/<branch>`, never the branch tip and never with force,
    so a branch the builder moved after enqueue still publishes the head the
    entry names. A tip that is `head` or contains it pushes nothing. The two
    answers are definite: the same push can never succeed. A failed read,
    fetch or push raises `PUBLISH_UNKNOWN`: `origin` may have moved.
    No branch, or `origin`'s default branch, answers `DEFAULT_BRANCH`: a push
    there lands commits no pull request reviewed. The default branch is the
    `HEAD` symref `origin` advertises in the same read as the tip, never a
    local `origin/HEAD` or a guess; no symref is `PUBLISH_UNKNOWN`.
    `check`, when given, reads the branch the entry lands on before
    anything is pushed, and refuses by raising: the row's `policy.base`,
    fetched first, else that default branch (sd:12894). `ahead(tip)` answers for
    a tip that holds `head` and more, or refuses by raising; by default it
    is published. Enqueue refuses one that is not prepare's catch-up of
    `head` (`tip_past`, sd:5989).
    """
    if not branch:
        return DEFAULT_BRANCH
    ref = f"refs/heads/{branch}"

    def answer(*args: str, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
        done = publish_git(root, *args)
        if done is None or done.returncode not in ok:
            said = (done.stderr or done.stdout).strip()[-400:] if done is not None else "no answer"
            raise LaneError(f"Cannot tell whether {head} is on origin/{branch}: git {args[0]} failed ({said}). "
                            "Nothing was queued; retry when origin answers.", code=PUBLISH_UNKNOWN)
        return done

    def has(commit: str) -> bool:
        return answer("rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}", ok=(0, 1)).returncode == 0

    def descends(newer: str, older: str) -> bool:
        return answer("merge-base", "--is-ancestor", older, newer, ok=(0, 1)).returncode == 0
    listed = [line.split("\t") for line in answer("ls-remote", "--symref", "origin", "HEAD", ref).stdout.splitlines()]
    default = next((name.removeprefix("ref: refs/heads/") for name, *rest in listed
                    if rest == ["HEAD"] and name.startswith("ref: refs/heads/")), None)
    if default is None:
        raise LaneError(f"Cannot tell whether {branch} is origin's default branch: origin advertised no HEAD branch. "
                        "Nothing was queued or pushed; retry when origin answers.", code=PUBLISH_UNKNOWN)
    declared = declared_base(root)
    if branch in (default, declared):  # the declared base takes pull requests only too (sd:12894)
        return DEFAULT_BRANCH
    check_target(declared, default, check, answer)
    tip = next((name for name, *rest in listed if rest == [ref]), None)
    if tip == head:
        return None
    if tip and not has(tip):
        answer("fetch", "-q", "--no-tags", "origin", ref)
    if not has(head):
        return HEAD_GONE
    if tip and descends(tip, head):
        return ahead(tip)
    if tip and not descends(head, tip):
        return BRANCH_DIVERGED
    answer("push", "-q", "origin", f"{head}:{ref}")
    return None


def require_published(root: pathlib.Path, branch: str, head: str, gone: str,
                      check: Callable[[str], None] | None = None,
                      ahead: Callable[[str], str | None] = lambda tip: None) -> None:
    """`publish_head`, refusing a definite answer: `gone` says what to do when the head's commit is nowhere."""
    found = publish_head(root, branch, head, check, ahead)
    if found == DEFAULT_BRANCH:
        raise LaneError(f"{branch or 'a detached HEAD'} is not a feature branch: the lane publishes and prepares a "
                        "branch other than origin's default; nothing was queued or pushed.", code=DEFAULT_BRANCH)
    if found == HEAD_GONE:
        raise LaneError(gone, code=HEAD_GONE)
    if found == BRANCH_DIVERGED:
        raise LaneError(f"origin/{branch} and {head} each lack the other's commits; nothing was queued. "
                        "Push the branch yourself, or enqueue a head that contains origin's.", code=BRANCH_DIVERGED)


def add_entry(queue: Queue, entry: dict[str, Any],
              guard: Callable[[list[dict[str, Any]]], None] | None = None,
              check: Callable[[Any], None] | None = None) -> dict[str, Any]:
    """Append `entry` at the largest position plus one; `guard` and `check` refuse first, in the same transaction.

    `guard` reads the entries, `check(connection)` the hub database (`update`). An entry whose item carries a
    hotfix mark, read in the same transaction, records it and goes first among the pending entries, behind the
    hot entries already there in their order (`sd_db.workflow.place_marked`, which an edit of the mark also runs);
    a running entry is not pending and keeps its claim.
    Every pending entry's mark is read again there, so one whose mark was turned off no longer leads.
    """
    hub: dict[str, Any] = {}

    def read_mark(connection: Any) -> None:
        if check is not None:
            check(connection)
        hub["connection"] = connection

    def append_last(entries: list[dict[str, Any]]) -> dict[str, Any]:
        if guard is not None:
            guard(entries)
        refuse_live(entries, entry["item"], entry.get("branch"), entry.get("closes"))
        entry["position"] = max((int(row.get("position") or 0) for row in entries), default=0) + 1
        for row in entries:  # an unsettled train of the item's earlier entry guards this one now (sd:9923)
            if row.get("item") == entry["item"] and TRAIN_SENT in row:
                entry[TRAIN_SENT] = row.pop(TRAIN_SENT)
        # Its round as `item_rounds` counts it: every entry of the item the hub holds, this one last.
        trip_breaker(hub["connection"], entry, 1 + sum(row.get("item") == entry["item"] for row in entries))
        entries.append(entry)
        require_sd_db()
        from sd_db.workflow import place_marked  # noqa: PLC0415

        place_marked(hub["connection"], entries, entry, enqueue_order(hub["connection"], queue.repository))
        return entry
    return update(queue, append_last, read_mark)


def trip_breaker(connection: Any, entry: dict[str, Any], round_: int) -> None:
    """Trip `entry`, the `round_`th of its item, from `BREAKER_ROUND` on: status `TRIPPED`, with a comment note on
    the item that says why and what releases it (pack sd:13602). Both go in the caller's hub transaction: no
    entry trips unsaid, and no note names an entry the queue does not hold. An item the hub lacks gets no note;
    the trip stands."""
    if round_ < BREAKER_ROUND:
        return
    item = entry["item"]
    held = (f"held by the lane circuit breaker at round {round_} (from round {BREAKER_ROUND}): split the item, "
            f"or run `sd-ship lane release {item}` to run this entry once")
    entry.update(status=TRIPPED, tripped_at=stamp_now(), breaker={"round": round_, "held": held})
    if connection.execute("SELECT 1 FROM item WHERE id = ?", (item,)).fetchone() is None:
        return
    require_sd_db()
    from sd_db import writes  # noqa: PLC0415
    writes.add_note(connection, item, "comment", f"Lane entry {entry['id']} on {entry.get('branch')} is {held}.")


def breaker_holds(entry: dict[str, Any] | None) -> str | None:
    """The breaker's reason while `entry` is `TRIPPED` (`trip_breaker`), else None: a release ends it."""
    require_sd_db()
    from sd_db.reads import breaker_hold  # noqa: PLC0415
    return breaker_hold(entry)


def breaker_way_out(row: dict[str, Any]) -> str | None:
    """What frees a breaker-held entry's branch and item for other work, for a refusal that would else say to
    wait on it: it runs only once released (pack sd:13602)."""
    if not breaker_holds(row):
        return None
    item = row.get("item")
    return (f"nothing was queued; it is held by the lane circuit breaker, so it runs only once released: run "
            f"`sd-ship lane release {item}` to run it, or `sd-ship lane cancel {item}` to free its branch and "
            f"items for a split")


def _members(row: dict[str, Any]) -> set[int]:
    """The items an entry delivers: its item and its closes, each a whole number; anything else names none."""
    found: set[int] = set()
    closes = row.get("closes")  # stored JSON of any shape: one that is no list names no item
    for value in [row.get("item"), *(closes if isinstance(closes, (list, tuple)) else ())]:
        if isinstance(value, int) and not isinstance(value, bool):
            found.add(value)
        elif isinstance(value, str) and value.isascii() and value.isdigit():
            found.add(int(value))
    return found


def refuse_live(entries: list[dict[str, Any]], item: int, branch: object, closes: object) -> None:
    """Refuse an entry a live one already claims (sd:11087): a pending, running or tripped entry for `item`, on
    `branch`, or sharing any item of `item` and `closes` with its item and closes. The live entry is the
    claim, so the refusal names it and says to watch it, or for a tripped one, to release or cancel it
    (pack sd:13602); an ended entry claims nothing."""
    mine = _members({"item": item, "closes": closes})  # `closes` may be a stored entry's: read as one is
    for row in entries:
        if row.get("status") not in ("pending", "running", TRIPPED):
            continue
        held = f"entry {row.get('id')} (sd:{row.get('item')}, enqueued {row.get('enqueued_at')})"
        watch = (breaker_way_out(row)
                 or f"nothing was queued; watch it with `sd-ship lane watch --item {row.get('item')}`")
        if row.get("item") == item:
            raise LaneError(f"sd:{item} is already queued in this lane as {held}; {watch}")
        if branch and row.get("branch") == branch:
            raise LaneError(f"{branch} is already live in this lane as {held}; {watch}")
        shared = sorted(mine & _members(row))
        if shared:
            raise LaneError(f"{', '.join(f'sd:{number}' for number in shared)} already live in this lane "
                            f"in {held}; {watch}")


def enqueue_order(connection: Any, repository: str) -> dict[str, int]:
    """Each entry id's first row id: the order the hub took the entries in, which no clock and no `move` changes.

    `sd_db.workflow.lane_enqueue_order` reads it, so a hotfix edit places an entry by the same order."""
    require_sd_db()
    from sd_db.workflow import lane_enqueue_order  # noqa: PLC0415
    return lane_enqueue_order(connection, repository)
#: A lead row's train branch, from its fence to the settle of that train's pull request (review of sd:9923).
TRAIN_SENT = "train_sent"


def default_ownership(root: pathlib.Path) -> Any:
    """The remote's answer to the three ownership questions, asked fresh (`sd_lib.remote_permits_full`).

    Asked in every written mode, as `sd-ship`'s merge asks it (`GitHub.owned`): `mode_answer` asks nothing
    under `guest` or `minimal`, and merge still refuses there (review of sd:13125). Read at the call, so a
    suite can replace it, as `default_runner_merge` is; None stands for an owned repository."""
    return sd_lib.remote_permits_full(root)


def refuse_unowned_manual(root: pathlib.Path) -> None:
    """Refuse a `--manual` grant the runner's merge would refuse as `ownership_refused` (sd:13125).

    The rule is `merge`'s, before anything is queued or pushed: a written `guest` mode has no merge
    authority, and a mode line that does not read fails merge too. Then the remote's answer: owned
    merges; a row that says `auto` stands in only for other pushers or for push without admin
    (`merge_ownership`), never for a fork or no push right. A question the remote did not answer
    refuses nothing: merge asks again.
    """
    import sd_lane_train  # noqa: PLC0415 -- the row reader lives above this module; loaded by now

    hint = "merge by hand"
    try:
        why = "guest mode has no merge authority" if sd_lib.written_mode(root) == "guest" else ""
    except sd_lib.ConfigError as error:
        why = f"its mode line does not read: {error}"
    if not why:
        answer = default_ownership(root)
        if answer is None or answer.full or not answer.answered:
            return
        if sd_lib.coownership_only(answer) or sd_lib.push_only(answer):
            try:
                if sd_lane_train.default_runner_merge(root) == "auto":
                    return
            except LaneError:
                pass  # an unread row grants nothing
            hint = ("set repo.runner_merge to auto with `sd-db repo runner-merge <path> auto` if that is "
                    "expected, or merge by hand")
        why = answer.reason
    raise LaneError(f"--manual merges only where this account may merge the repository, and {why}; the "
                    "runner's merge would refuse it as ownership_refused after a full prepare, so nothing "
                    f"was queued or pushed. To land it, {hint}.", code="ownership_refused")
