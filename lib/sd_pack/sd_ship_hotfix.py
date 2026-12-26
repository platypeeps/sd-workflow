"""`sd-ship hotfix pin --item N` (sd:12912): pin the hub's pack to a super-hotfix's head before the lane lands it.

Slice 3 of `docs/work/2026-12-06-lane-hotfix/design.md`. Run in the item's
worktree, on its branch. It reads the head once and binds every step to that
sha, so a branch that moves meanwhile changes nothing it checks or pins:

1. the checkout is a worktree of the pack the hub runs (`hub_pack`): the registered repository its origin
   names, which repo-sync refreshes and reads as a pack; only the pack is pinned. The item is open, belongs
   to that repository, its newest lane entry is live and its own (`refuse_lane`), and it takes the super
   mark (`refuse_unmarkable`, a dry run of the real edit), asked here and again just before step 5;
2. the head holds the commit that checkout runs, and changes no `lib/sd_db` `.py` or `.sql` file against it:
   a schema move cannot be undone by moving the checkout back, and a hub on
   another sd_db build refuses its satellites (`repo-sync.sh` refuses it too);
3. a passing `sd-review --scope branch` pass covers the head
   (`head_review`, `sd_ship_review.lead_review`): clean, advisory, or every blocker ruled
   through `sd-ship adjudicate`;
4. the local gate passes at the head (`sd_gate_run.check_in_worktree`): it
   runs the suites `make check` selects for the changed files, and reuses the
   receipt an earlier `sd gate check` at the head left, so that is the suite
   receipt;
5. `repo-sync.sh refresh --to <head> --item N` moves the hub and writes the
   pin record; the record is read back and must name this head and item;
6. the item is marked `super` (`workflow.edit_item(pinned=)`), its note
   naming the commit.

A failure before step 5 moves nothing. One at step 5 leaves what refresh's
rollback point leaves; when the record already names the head and item (a
later step failed, a timeout, a Ctrl-C), the pin is live, so the item is
marked and the failure still reported. One at step 6, which the dry run just before step 5
leaves to a fault of the moment (a locked database, a hub that stopped
answering), leaves the pin live with no mark and says so: the pin again keeps
the record (and its start) and sets the mark. The system script
returns the hub to main when the item's lane entry merges or is cancelled, or
24 h after the pin.
"""

from __future__ import annotations

import getpass
import os
import pathlib
import re
import signal
import sqlite3
import subprocess
from typing import Any, Mapping

import sd_gate_run
import sd_lib
import sd_ship_review
from sd_ship_remote import Refusal

BASE = "main"
#: What `repo-sync.sh` compares, as its `pin_plan` does: the sd_db build.
SD_DB_BUILD = (":(glob)lib/sd_db/**/*.py", ":(glob)lib/sd_db/**/*.sql")
#: How long the refresh may run: it waits for the lane's hold and restarts services.
SYNC_SECONDS = 3600
#: How long a stopped refresh may take to exit on SIGTERM before SIGKILL.
STOP_SECONDS = 30
#: A push of one branch head to origin; a slow remote refuses, and nothing has moved yet.
PUSH_SECONDS = 120
SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def refuse(message: str, next_action: str) -> Refusal:
    return Refusal(message, code="hotfix_pin_refused", state="operator_decision", next_action=next_action)


def pin_record(environ: Mapping[str, str]) -> pathlib.Path:
    """`repo-sync.sh`'s `HOTFIX_PIN`: `${XDG_STATE_HOME:-$HOME/.local/state}/repo-sync/hotfix-pin`."""
    state = environ.get("XDG_STATE_HOME") or os.path.join(environ.get("HOME") or os.path.expanduser("~"),
                                                          ".local/state")
    return pathlib.Path(state) / "repo-sync" / "hotfix-pin"


def read_record(path: pathlib.Path) -> dict[str, str]:
    """The record's `key=value` lines; empty when there is none or it does not read."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    found: dict[str, str] = {}
    for line in text.splitlines():
        key, equals, value = line.partition("=")
        if equals:
            found.setdefault(key, value)
    return found


def head_review(connection: Any, root: pathlib.Path, repository: str, branch: str, head: str) -> tuple[dict | None, str]:
    """The passing lead review that covers `head`, and why (`sd_ship_review.lead_review`)."""
    return sd_ship_review.lead_review(connection, root, repository, branch, head, BASE,
                                      sd_lib.lead_review_binding(root))


def head_gate(root: pathlib.Path, head: str, database: pathlib.Path) -> dict:
    """The local gate at `head`, as `sd gate check` runs it: a receipt at the head answers, else it runs."""
    try:
        return sd_gate_run.check_in_worktree(root, head, base=sd_gate_run.base_ref(BASE), database=database,
                                             slot_timeout=sd_lib.GATE_SLOT_SECONDS)
    except sd_gate_run.GateError as error:
        return {"status": "error", "summary": str(error)}


def push_pin_head(root: pathlib.Path, branch: str, head: str) -> tuple[bool, str]:
    """Push `head` to the branch on origin, as the lane's push would: refresh fetches the pin from origin, so a
    head only this worktree holds never pins. Whether it landed, and git's last words."""
    try:
        done = subprocess.run(["git", "push", "--quiet", "origin", f"{head}:refs/heads/{branch}"], cwd=root,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=PUSH_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, str(error)
    return done.returncode == 0, (done.stderr or done.stdout).strip()[-500:]


def git_exit(args: list[str], root: pathlib.Path) -> tuple[int, str]:
    """`git <args>`'s exit code and stderr, bounded: exit 1 is an answer here (not an ancestor, differs), which
    `sd_lib.git_output` folds into a failure; a git that does not answer in time reads as -1."""
    try:
        done = subprocess.run(["git", *args], cwd=root, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=sd_lib.GIT_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        return -1, str(error)
    return done.returncode, done.stderr.strip()


def sync(head: str, item: int, environ: Mapping[str, str]) -> tuple[int | None, str]:
    """`repo-sync.sh refresh --to head --item N`: its exit code (None past `SYNC_SECONDS`) and its output's tail.

    The script leads its own process group, so a timeout or an interrupt stops its children too."""
    sd_lib.import_sd_db()
    import sd_db.config  # noqa: PLC0415 -- imported by `sd-ship` before this runs

    script = sd_db.config.system_checkout(dict(environ)) / "local-repo-sync" / "repo-sync.sh"
    try:
        child = subprocess.Popen([str(script), "refresh", "--to", head, "--item", str(item)], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                                 start_new_session=True, env=dict(environ))
    except OSError as error:
        return 127, f"{script} did not start: {error}"
    try:
        output, _ = child.communicate(timeout=SYNC_SECONDS)
    except subprocess.TimeoutExpired:
        return None, stop(child)[-4000:]
    except BaseException:
        # Ctrl-C, or any other way out: the refresh leads its own session, so the terminal's interrupt never
        # reaches it, and left running it would pin the hub with no mark set. Stop it, then go on out.
        stop(child)
        raise
    return child.returncode, output[-4000:]


def stop(child: subprocess.Popen) -> str:
    """Stop `child`'s process group, SIGKILL past `STOP_SECONDS`, and wait for it; its remaining output."""
    for sent in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(child.pid, sent)
        except ProcessLookupError:
            pass
        except PermissionError:  # macOS answers EPERM for an exiting group (sd:7900): signal the run itself
            child.send_signal(sent)
        try:
            return child.communicate(timeout=STOP_SECONDS)[0] or ""
        except subprocess.TimeoutExpired:
            continue
    return ""  # a grandchild still holds the pipe past SIGKILL: no read without a bound (sd:7910)


class DryRun(Exception):
    """Ends `refuse_unmarkable`'s transaction, so the edit it tried is rolled back."""


def refuse_foreign(connection: Any, item: int, pack: pathlib.Path) -> None:
    """Refuse unless `item` belongs to `pack`, the registered checkout pinned, as `sd-ship` asks of every `--item`
    (`ship.identity`, `foreign_item`): a pin for another repository's item would mark it super while the hub runs
    a branch that does not deliver it, and its lane entry would never return the pin."""
    sd_lib.import_sd_db()
    from sd_db import ship  # noqa: PLC0415 -- imported by `sd-ship` before this runs
    from sd_db.workflow import WorkflowError  # noqa: PLC0415

    try:
        theirs = ship.identity(connection, item)["repo"]["path"]
    except WorkflowError as error:
        raise refuse(f"sd:{item} cannot be pinned: {error}; nothing moved",
                     "Register the item's repository, or name the pack's item the branch delivers.") from None
    if not sd_lib.same_repo(theirs, pack):
        raise refuse(f"item repository does not match the pack the hub runs: sd:{item} belongs to {theirs}, "
                     f"not {pack}; nothing moved", "Name the pack's item the branch delivers.")


def refuse_undelivered(root: pathlib.Path, pack: pathlib.Path, head: str, item: Any) -> None:
    """Refuse unless a commit the pin adds to the hub names the item in a `Closes:` or `Refs:` trailer: the item's
    lane entry returns the pin, so an item the branch does not deliver (a mistyped id) would keep it forever."""
    running = sd_lib.git_output(["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], pack)
    if running == head:  # a retry after a failed mark: the hub runs the pin, whose record names its item
        return
    said = None if running is None else sd_lib.git_output(["log", "--format=%B", f"{running}..{head}"], root)
    if said is None or not re.search(rf"^(?:Closes|Refs):.*\bsd:{item}\b", said, re.M):
        raise refuse(f"no commit of {head[:12]} past the hub's commit names sd:{item} in a Closes: or Refs: trailer; "
                     "nothing moved", "Name the item the branch's commits close.")


def refuse_lane(connection: Any, item: int, repository: str, branch: str) -> None:
    """Refuse unless the item's newest lane entry leaves a pin standing and leading the queue.

    The newest entry is read as repo-sync's `lane_state` reads it: the item's own or a bundle's whose `closes`
    holds it, newest by the order the hub took the entries in (`workflow.lane_enqueue_order`), which is what
    `sd-ship lane list` prints as `enqueue_seq`: a stored row holds no such key. One merged or cancelled would have the next refresh return the pin at once,
    before a replacement entry reaches the lane; one led by another item is ordered by that lead's mark
    (`workflow.place_marked`), so this item's super mark would not move it. No entry yet passes: the pin may
    come first, and the entry enqueued for the item then reads its mark."""
    sd_lib.import_sd_db()
    import sd_db.workflow as workflow  # noqa: PLC0415 -- imported by `sd-ship` before this runs

    order = workflow.lane_enqueue_order(connection, repository)
    mine = [entry for entry in workflow.lane_stored(connection, repository)
            if entry.get("item") == item or (isinstance(entry.get("closes"), list) and item in entry["closes"])]
    if not mine:
        return
    newest = max(mine, key=lambda entry: order.get(str(entry.get("id")), 0))
    if (status := newest.get("status")) in ("merged", "cancelled"):
        raise refuse(f"sd:{item}'s newest lane entry is {status}: the next refresh would return the pin to main "
                     "at once; nothing moved", "Enqueue the item again, then pin.")
    if (lead := newest.get("item")) != item:
        raise refuse(f"sd:{item} rides in bundle lead sd:{lead}'s lane entry, which the lane orders by the lead's "
                     f"mark; nothing moved", f"Pin the bundle: sd-ship hotfix pin --item {lead}.")
    if (theirs := newest.get("branch")) and theirs != branch:
        raise refuse(f"sd:{item}'s lane entry rides {theirs}, not {branch}: that entry returns the pin, and it "
                     "does not deliver this code; nothing moved", "Name the item this branch delivers.")


def refuse_unmarkable(connection: Any, item: Any, head: str, who: str, pack: pathlib.Path,
                      repository: str, branch: str) -> None:
    """Refuse unless the super mark would be written on `item` now; nothing is written.

    The mark comes after the hub moves, and a pin for an item it refuses would stand until its return, refusing
    the intended item's pin meanwhile. So the real `edit_item` is asked, in a transaction rolled back: every row
    it refuses is refused here, with no copy of its rules to fall behind them. A done item is refused too: the pin
    returns when its lane entry lands. `pin` asks first, and again once the gate passed, just before the refresh.
    """
    sd_lib.import_sd_db()
    import sd_db.workflow as workflow  # noqa: PLC0415 -- imported by `sd-ship` before this runs
    from sd_db.database import transaction  # noqa: PLC0415

    row = connection.execute("SELECT status FROM item WHERE id = ?", (item,)).fetchone() if workflow.is_item_id(
        item) else None
    why = "it names no item" if row is None else "it is done" if row["status"] == "done" else None
    if why is None:
        refuse_foreign(connection, item, pack)
        refuse_lane(connection, item, repository, branch)
        try:
            with transaction(connection):
                workflow.edit_item(connection, item, {workflow.HOTFIX: "super"}, who=who, pinned=head)
                raise DryRun
        except DryRun:
            return
        except workflow.WorkflowError as error:
            why = str(error)
    raise refuse(f"sd:{item} cannot be marked super: {why}; nothing moved",
                 "Name the open task, followup or work item the branch delivers.")


def hub_pack(connection: Any, root: pathlib.Path) -> pathlib.Path | None:
    """The pack checkout the hub runs, which `root` is a worktree of; None when it names none.

    The registry decides, not the origin of the clone `sd-ship` serves from, which may carry the pack's former
    name: the row is the checkout itself when registered, else the one row its origin names
    (`repos.registered_for`), and it must read as a pack the way repo-sync's `hub_checkout` reads one. That
    checkout is the one repo-sync refreshes, so its HEAD is the commit the hub runs."""
    sd_lib.import_sd_db()
    from sd_db import paths, repos  # noqa: PLC0415 -- imported by `sd-ship` before this runs

    origin = sd_lib.git_output(["config", "--get", "remote.origin.url"], root)
    found = repos.registered_for(connection, str(root), origin)
    if repos.row_for(connection, found) is None:
        return None
    pack = paths.expand(found)
    return pack if (pack / "bin" / "sd_install.py").is_file() else None


def pin_subject(connection: Any) -> tuple[pathlib.Path, pathlib.Path, str, str, str]:
    """The checkout, the hub's pack checkout, the checkout's `owner/name`, branch and head; refused unless it is a
    worktree of the pack, on a branch other than `BASE`."""
    root = sd_lib.repo_root(None)
    found = None if root is None else sd_lib.github_head(root)
    if root is None or found is None:
        raise refuse(f"{pathlib.Path.cwd()} is no checkout of a github.com repository with a commit at HEAD",
                     "Run it with -C the item's worktree.")
    owner, name, head = found
    pack = hub_pack(connection, root)
    if pack is None:
        raise refuse(f"{owner}/{name} is not the pack the hub runs (no registered pack checkout has its origin); "
                     "only the pack is pinned", "Mark the item hot instead.")
    branch = sd_lib.git_output(["symbolic-ref", "--quiet", "--short", "HEAD"], root)
    if not branch:
        raise refuse("HEAD is detached; the review a pin needs is recorded for a branch",
                     "Run it in the item's worktree, on its branch.")
    if branch == BASE:  # sd:15852: `push_pin_head` pushes to the branch's own name, and only the lane merges to this one
        raise refuse(f"HEAD is on {BASE}; a pin pushes its head to its branch on origin, never to {BASE}",
                     "Run it in the item's worktree, on its branch.")
    return root, pack, f"{owner}/{name}", branch, head


def pin_prerequisites(connection: Any, root: pathlib.Path, pack: pathlib.Path, repository: str, branch: str,
                      head: str, database: pathlib.Path) -> tuple[str, Any]:
    """Why the review covers `head`, and the gate's summary; refused at the first that does not hold."""
    # The commit the hub runs now, read from the pack checkout repo-sync refreshes, not a cached origin ref or the
    # clone sd-ship serves from, either of which may lag: a head without it would roll the hub back past fixes.
    running = sd_lib.git_output(["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], pack)
    if running is None or git_exit(["merge-base", "--is-ancestor", running, head], root)[0] != 0:
        raise refuse(f"{head[:12]} does not hold {(running or 'the hub commit')[:12]}, the commit the hub runs: "
                     "pinning it would roll the hub back",
                     f"Merge origin/{BASE} into the branch, review the new head, then pin again.")
    # Against what the hub runs, as repo-sync's `pin_plan` compares: what the pin would move.
    code, stderr = git_exit(["diff", "--quiet", running, head, "--", *SD_DB_BUILD], root)
    if code == 1:
        raise refuse(f"{head[:12]} changes the sd_db build (lib/sd_db .py or .sql) against {running[:12]}, "
                     "the commit the hub runs: a schema move cannot be undone by moving the checkout back",
                     "Land the change through the lane as a hot item.")
    if code != 0:
        raise refuse(f"git could not compare lib/sd_db at {head[:12]} with {running[:12]}: "
                     f"{stderr[-500:]}", "Fetch origin, then pin again.")
    passed, why = head_review(connection, root, repository, branch, head)
    if passed is None:
        raise refuse(f"no passing branch review covers {head[:12]}: {why}",
                     "Run sd-review --scope branch at the head; fix or rule each blocker, then pin again.")
    gated = head_gate(root, head, database)
    if gated.get("status") != "success":
        raise refuse(f"the gate did not pass at {head[:12]}: {gated.get('summary') or gated.get('status')}",
                     "Fix the failing check fail-first, review the new head, then pin again.")
    return why, gated.get("summary")


def pinned(head: str, item: int, environ: Mapping[str, str]) -> dict[str, str] | None:
    """The pin record when it names `head` and `item`, so the hub is pinned for this item; else None."""
    record = read_record(pin_record(environ))
    return record if record.get("commit") == head and record.get("item") == str(item) else None


def refresh_failure(head: str, code: int | None, output: str) -> str:
    """What the refresh's end says: a stop past `SYNC_SECONDS`, or its exit code, with its output's tail."""
    if code is None:
        return f"repo-sync.sh refresh --to {head[:12]} ran past {SYNC_SECONDS} s and was stopped. Its output ended: {output}"
    return f"repo-sync.sh refresh --to {head[:12]} exited {code}: {output}"


def refused_pin(head: str, item: int, code: int | None, output: str, record: dict[str, str]) -> Refusal:
    """The refusal for a refresh that left no pin record naming `head` and `item`: the item is not marked."""
    if code is None:
        return Refusal(f"{refresh_failure(head, code, output)}; where the hub stands is unknown",
                       code="hotfix_pin_unknown", boundary="runtime", state="operator_decision",
                       next_action="Run repo-sync refresh: it returns a pin left without a record to main.")
    if code != 0:
        return Refusal(refresh_failure(head, code, output), code="hotfix_pin_refused",
                       boundary="runtime", state="operator_decision",
                       next_action="Read the refresh's refusal, resolve it, then pin again.")
    return Refusal(f"repo-sync.sh refresh exited 0, but the pin record names commit "
                   f"{record.get('commit') or 'none'} and item {record.get('item') or 'none'}, "
                   f"not {head} and {item}: the item is not marked super", code="hotfix_pin_unknown",
                   boundary="runtime", state="operator_decision",
                   next_action="Read the pin record and the refresh's output, then pin again.")


def pin(connection: Any, item: Any, database: pathlib.Path, environ: Mapping[str, str] | None = None) -> dict:
    """Check the prerequisites at the head, pin the hub to it, then mark the item `super`; the result object."""
    sd_lib.import_sd_db()
    import sd_db.workflow as workflow  # noqa: PLC0415 -- imported by `sd-ship` before this runs
    from sd_db.database import refuse_hub_only  # noqa: PLC0415
    from sd_db.errors import SdDbError  # noqa: PLC0415

    refuse_hub_only(database, "sd-ship hotfix pin")  # the pin moves this machine's pack checkout: the hub's alone
    environ = os.environ if environ is None else environ
    try:
        who = getpass.getuser()  # read before anything moves: the mark names who set it
    except (KeyError, OSError) as error:
        raise refuse(f"the user's name does not read ({error!r}), and the mark's note names it; nothing moved",
                     "Run it as a user the system names.") from None
    root, pack, repository, branch, head = pin_subject(connection)
    refuse_unmarkable(connection, item, head, who, pack, repository, branch)
    refuse_undelivered(root, pack, head, item)
    why, summary = pin_prerequisites(connection, root, pack, repository, branch, head, database)
    refuse_unmarkable(connection, item, head, who, pack, repository, branch)  # the gate may have run for long: the item is read again
    pushed, said = push_pin_head(root, branch, head)
    if not pushed:
        raise refuse(f"could not push {head[:12]} to origin/{branch}, which refresh fetches the pin from: {said}",
                     "Fetch and merge the branch's origin, review the new head, then pin again.")

    def mark_super() -> dict:
        try:
            return workflow.edit_item(connection, item, {workflow.HOTFIX: "super"}, who=who, pinned=head)
        except (SdDbError, sqlite3.Error, OSError) as error:  # whatever failed it, the hub is pinned: say so
            raise Refusal(f"the hub is pinned at {head}, but sd:{item} was not marked super: {error}",
                          code="hotfix_mark_failed", boundary="runtime", state="retryable_failure",
                          next_action="Pin again: refresh keeps the live pin and its start, and the mark is set.") from None

    # The record, not the refresh's exit, says whether the hub is pinned: one written before a later step failed
    # (the hub-pin publication), a timeout or a Ctrl-C is a live pin, and the mark follows it so the two agree.
    try:
        code, output = sync(head, item, environ)
    except BaseException:
        if pinned(head, item, environ) is not None:
            mark_super()
        raise
    record = pinned(head, item, environ)
    if record is None:
        raise refused_pin(head, item, code, output, read_record(pin_record(environ)))
    state = mark_super()
    if code != 0:
        raise Refusal(f"the hub is pinned at {head} and sd:{item} is marked super, but "
                      f"{refresh_failure(head, code, output)}", code="hotfix_pin_partial", boundary="runtime",
                      state="operator_decision",
                      next_action="Read the refresh's output and resolve it; then refresh again, which keeps "
                                  "the live pin, or cancel the item's lane entry to return it.")
    return {"ok": True, "phase": "hotfix", "item": item, "head": head, "branch": branch, "review": why,
            "gate": summary, "pin": record, "revision": state["revision"]}
