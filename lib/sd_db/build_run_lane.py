"""Build run lane steps: the enqueue and its refusals, publish, the pull request, checking and cleaning.

Part of `build_run`, split by verb (pack sd:11310). `Supervisor` inherits `LaneSteps`;
its methods read the supervisor's state and its other steps through `self`. It imports
`build_run_base`, `build_run_judge` and `build_run_dispatch`, never `build_run`.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import build, contributions, draft, jira_moves, paths, repos, workflow
from .build_run_base import (
    ENQUEUE_TRIES,
    FAILURE_TABLE_RULE,
    HUB_FAULTS,
    HUB_UNAVAILABLE,
    MERGE_CONFLICT,
    TITLE_MAX,
    Cancelled,
    Lost,
    _busy_refusal,
    failure_table,
)
from .build_run_dispatch import lane_entry, with_refs
from .build_run_judge import (
    READ_SECONDS,
    Unread,
    _read,
    _read_bytes,
    holds_on,
    kept_files,
    put_back,
    remove_unheld,
)
from .workflow import WorkflowError
from .writes import add_note


def unplanned(connection, members: list[int], body: str, git: list[str], head: str, *,
              env: dict | None = None) -> list[str]:
    """The refusal for a member that adds a new mechanism (`build.mechanism`) when neither the body nor a
    docs/work design.md at `head` holds its failure table, or none (sd:11508): its table comes before round 1,
    whether or not the change adds a design.md. A design.md covers the marked item it names, or one naming a
    member the marked item waits on (`fields.blocked_by`): a mechanism lead takes the design it waits on into
    its claim, and that design.md names the design item (lead review of sd:11216). One naming any other
    member covers that member alone (sd:12986). The designs an item names cover it too, whichever item
    their `item:` lines hold, once each holds a table: a slice names its parent's design. A named design.md with no
    table refuses, whatever another one holds (sd:15879).

    The one rule the supervisor (`LaneSteps.unplanned`) and every `sd-ship lane enqueue` ask (sd:15858), read
    with `git` (`git -C <worktree>`): with no such member it runs no command."""
    marked = {item: named for item in members if (named := build.designs(connection, item))}
    if not marked or failure_table(body):
        return []
    tabled: set[int] = set()
    held: dict[str, bool] = {}  # each folder with a design.md, and whether that holds a table
    for path in _read([*git, "ls-tree", "-r", "-z", "--name-only", head, "--", "docs/work"], env=env).split("\0"):
        if re.fullmatch(r"docs/work/[^/]+/design\.md", path):
            text = _read_bytes([*git, "cat-file", "blob", f"{head}:{path}"], env=env).decode("utf-8", "replace")
            folder = path.removesuffix("/design.md")
            held[folder] = failure_table(text)
            if held[folder]:
                tabled |= {int(found) for found in re.findall(r"^item:\s*sd:([0-9]+)\b", text, re.M)}
    bare = [item for item, named in marked.items() if any(held.get(folder) is False for folder in named)
            or not (all(map(held.get, named)) or ({item} | (set(waits_on(connection, item)) & set(members))) & tabled)]
    if not bare:
        return []
    return [f"{', '.join(f'sd:{item}' for item in bare)} adds a new mechanism (it names a docs/work design), "
            f"and neither the body nor each design.md it names holds a failure table: {FAILURE_TABLE_RULE}. Add the table, one row per step"]


def waits_on(connection, item: int) -> list[int]:
    """The items `item` waits on (`fields.blocked_by`); none when its fields do not read, so no other
    member's design.md covers it."""
    row = connection.execute("SELECT fields FROM item WHERE id = ?", (item,)).fetchone()
    try:
        return workflow.item_blocked_by(row) if row else []
    except ValueError:
        return []


class LaneSteps:
    """`Supervisor`'s lane steps: the enqueue and its refusals, an unmanaged repository's publish and pull request, and the checking and cleaning after the lane."""

    if TYPE_CHECKING:
        def __getattr__(self, name: str) -> Any:
            """The supervisor's state and its other steps, which `Supervisor` holds."""

    def unplanned(self, head: str, body: str) -> list[str]:
        """`unplanned` for this run's members, read in its worktree at `head`."""
        return unplanned(self.db, [self.lead, *self.others], body, [*self.tools.git, "-C", str(self.work)], head,
                         env=self.env)

    def undesigned(self, head: str, body: str) -> list[str]:
        """The refusal for a design item the branch closes with no design.md of its own, or none (review of
        sd:10096): two designs with one title closed from one file that kept only one. A design.md the branch
        adds or changes under `docs/work` is the file of the item its front matter's `item: sd:N` line names."""
        designs = [item for item in [self.lead, *self.others] if draft.is_design(self.db, item)]
        cited = self.cited(self.work, self.base(), head, body) if designs else None
        designs = [item for item in designs if item in (cited or ())]
        if not designs:
            return []
        git = [*self.tools.git, "-C", str(self.work)]
        owned = set()
        for path in _read([*git, "diff", "--name-only", "-z", "--diff-filter=d", f"{self.base()}...{head}", "--",
                           "docs/work"], env=self.env).split("\0"):
            if re.fullmatch(r"docs/work/[^/]+/design\.md", path):
                text = _read_bytes([*git, "cat-file", "blob", f"{head}:{path}"], env=self.env).decode("utf-8", "replace")
                # The front matter's `item:` line alone: one in a Markdown example names no owner (review).
                # It ends at the first closing `---` line, an empty one too (class pass).
                lines = text.split("\n")
                front = lines[1:lines.index("---", 1)] if lines[0] == "---" and "---" in lines[1:] else []
                named = next((found for line in front if (found := re.fullmatch(r"item:\s*sd:([0-9]+)\s*", line))),
                             None)
                owned |= {int(named.group(1))} if named else set()
        missing = [item for item in designs if item not in owned]
        if not missing:
            return []
        return [f"each design item the branch closes needs a docs/work/<date>-<slug>/design.md of its own: "
                f"{', '.join(f'sd:{item}' for item in missing)} has none whose first `item:` line names it"]

    def jira_keys(self, items: list[int]) -> dict[int, str]:
        """The Jira key of each of `items` whose ref is one, `jira:KEY` (sd:14911)."""
        rows = self.db.execute(f"SELECT id, external_id FROM item WHERE id IN ({', '.join('?' for _ in items)}) "
                               "ORDER BY id", items)
        return {row["id"]: found[1] for row in rows if (found := jira_moves.KEY.fullmatch(row["external_id"] or ""))}

    def unkeyed(self, head: str, body: str) -> list[str]:
        """The refusal of a body whose first line leaves out the Jira key of an item the branch closes, or none
        (sd:14911): the ticket's readers find the change's place in the plan there. A skipped item needs no key."""
        keys = self.jira_keys([self.lead, *self.others])
        cited = self.cited(self.work, self.base(), head, body) if keys else None
        first = next((line for line in body.splitlines() if line.strip()), "")
        missing = [key for item, key in keys.items() if item in (cited or ())
                   and not re.search(rf"(?<![\w-]){re.escape(key)}(?!-?\w)", first)]
        return [f"the body's first line names no {', '.join(missing)}: open the body with one line that names the "
                "Jira key, its epic and its plan step"] if missing else []

    def untabled(self, head: str, body: str) -> list[str]:
        """The failure-table refusal for a change that moves state in steps, or none (sd:9770).

        `docs/work/*/design.md` exists only for such a change (docs/work/README.md): the change is one when the
        branch adds or changes a design.md there, or one there names a member (`item: sd:N`); deleting a finished
        one moves no state (review of sd:9770). It passes when each such
        design.md, or the body, holds a failure table (`failure_table`): a header and a data row.
        """
        git = [*self.tools.git, "-C", str(self.work)]
        # NUL-split, so git quotes no path (a non-ASCII one under core.quotePath; lane review of 0e395efb).
        changed = _read([*git, "diff", "--name-only", "-z", "--diff-filter=d", f"{self.base()}...{head}", "--",
                         "docs/work"], env=self.env).split("\0")
        named = re.compile(r"^item:\s*sd:(" + "|".join(str(item) for item in [self.lead, *self.others]) + r")\b", re.M)
        # The committed head, as the clean review worktree holds it: no uncommitted or ignored file counts.
        texts = {}
        for path in _read([*git, "ls-tree", "-r", "-z", "--name-only", head, "--", "docs/work"],
                          env=self.env).split("\0"):
            if re.fullmatch(r"docs/work/[^/]+/design\.md", path):
                text = _read_bytes([*git, "cat-file", "blob", f"{head}:{path}"], env=self.env).decode("utf-8", "replace")
                if path in changed or named.search(text):
                    texts[path] = text
        # Each design needs its own table; the body's covers one it names, or the only one (review of sd:9770).
        bare = [path for path, text in sorted(texts.items()) if not failure_table(text)
                and not (failure_table(body) and (len(texts) == 1 or str(Path(path).parent) in body))]
        if not bare:
            return []
        return [f"this change moves state in steps ({', '.join(bare)}), and neither that design.md nor "
                f"the body holds its failure table: {FAILURE_TABLE_RULE}. Add the table, one row per step"]

    def enqueuing(self) -> str | dict:
        if not build.enqueuing(self.db, self.ident):
            if self.fresh()["cancel_requested"]:
                raise Cancelled
            raise Lost
        self.last_beat = time.monotonic()
        head = self.head()
        unmanaged = build.unmanaged(self.db, self.row["repo"])
        # No lane gate re-checks an unmanaged head: it publishes only the head this supervisor's review and
        # checks passed, so a resumed or retried run reviews and tests again first (review of pack sd:7868).
        if head != self.reviewed and (unmanaged or self.reviewed is not None):
            if not build.write(self.db, self.ident, step="reviewing"):
                raise Lost
            return "reviewing"
        try:
            body = self.body.read_text(encoding="utf-8")
        except OSError:
            body = ""
        except ValueError:
            return self.finish("blocked", f"the body at {self.body} is not UTF-8 text")
        cited = self.cited(self.work, self.base(), head, body)
        if cited is None:
            raise Unread(f"the commits {head[:12]} adds were not read")
        # Delivery as the lane reads it: a member no `Closes:` trailer cites was skipped, and stays open. A
        # member skipped with a question, or a design whose ruling was taken back, does not deliver (pack
        # sd:6571, class pass of sd:10096); a design that holds the delivery, or one alone, blocks. One rule,
        # `build.delivery_hold`, which `sd-ship lane enqueue --build` asks too (sd:11280).
        # A member the operator cancelled on its own needs no line: the lane reads it from data (`build.left`).
        # A rebuild of a lane-failed bundle can hold that bundle's trailers (`start_point`), and the start read
        # them once: one a revert hid there, revived since, would close an item no one selected. Read again
        # here, each outside the bundle stays open (class pass of build/sd-1808).
        # A member a `Refs:` trailer alone names has a slice on the branch: it lands, its item stays open (sd:16349).
        delivered, slices, asked, outside, held = build.delivery_hold(
            self.db, self.row["build"], [self.lead, *self.others], cited, self.row["asked_since"],
            self.referred(self.commits(f"{self.base()}..{head}")))
        lands = [*delivered, *slices]
        if held:  # all asked delivers nothing to retry; any other hold names what to settle first
            return self.finish("blocked", f"{held}, then Retry" if lands else held)
        if outside:
            self.once("outside", lambda: add_note(
                self.db, self.lead, "comment", f"Build run {self.ident}: {self.row['branch']} has commits that "
                f"close {', '.join(f'sd:{item}' for item in outside)}, outside this bundle; a `Refs:` line in the "
                f"body keeps each open"))
        if asked or outside or slices:
            # The lane closes every open item a branch trailer cites; a `Refs:` line keeps these open. A delivering
            # enqueue also refuses an open item the Summary names and no line does (`closing_set_incomplete`).
            kept = with_refs(body, [*asked, *outside, *slices])
            if kept is None:
                return self.finish("blocked", f"the body at {self.body} ends inside a code fence or a comment, "
                                              f"so no `Refs:` line added after it keeps an item open; close it, "
                                              f"then Retry")
            if kept != body:
                body = kept
                self.body.write_text(body, encoding="utf-8")
        if not lands:
            return self.finish("blocked", "the branch delivers no item: no commit has a `Closes: sd:N` trailer, "
                                          "or a `Refs: sd:N` one for a slice, for one of the run's items")
        stacked = None if unmanaged else self.stacked()
        if stacked:  # the lane merges only into the default base (sd:14233)
            return self.finish("blocked", f"stacked on {stacked[0]}: land by hand; {self.row['branch']} holds the "
                                          f"head of {stacked[1]}, and the lane merges only into "
                                          f"{self.default_base().removeprefix('origin/')}")
        if not unmanaged:
            entry = lane_entry(self.tools.ship, self.work, lands, branch=self.row["branch"], env=self.env,
                               branchless=build.lane_failed_start(self.db, self.row["build"]) is None)
            # Only this run's branch's entry is its own (`lane_entry`): a rebuild that starts at a failed
            # bundle's head (`start_point`) shares that head with the old failed entry (review of build/sd-1808).
            if entry and entry.get("status") != "cancelled" and entry.get("expected_head") == head:
                return self.lane_done(entry, delivered, slices, head)
        try:
            title = self.title.read_text(encoding="utf-8").strip()
        except (OSError, ValueError):  # missing or not UTF-8: refused just below
            title = ""
        if not title or len(title) > TITLE_MAX or "\n" in title:
            return self.finish("blocked", f"the title at {self.title} is missing, not UTF-8 text, or over "
                                          f"{TITLE_MAX} characters")
        # The builder's report ran this lint too (`prechecked`, sd:13230); this run checks the body published,
        # which `with_refs` may have changed since.
        refused = self.body_lint()
        if refused:
            return self.finish("blocked", refused)
        if unmanaged:
            return self.publish(head, title, delivered)
        out = self.out("enqueue")
        # An associate-only claim closes nothing and takes one item; any other slice rides it (sd:16349).
        items = [arg for item in delivered or slices[:1] for arg in ("--item", str(item))]
        claim = "--deliver" if delivered else "--associate-only"
        for attempt in range(1, ENQUEUE_TRIES + 1):
            self.empty(out, "enqueue")
            # The run is each delivered item's whole delivery, so it is the last pull request: `--deliver`.
            self.child([*self.tools.ship, "-C", str(self.work), "lane", "enqueue", *items, claim, "--title",
                        title, "--body-file", str(self.body), "--expected-head", head], cwd=self.work, name="enqueue")
            try:
                answer = json.loads(out.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                answer = None
            if isinstance(answer, dict) and answer.get("ok") is True:
                return self.lane_done(answer, delivered, slices, head)
            # pack sd:10420: the enqueue imports an earlier version's queue file first, and then refuses an item
            # that file queued or ended at this head; the shared queue says whether that entry is this head, read
            # as before the enqueue: an entry the lane failed is the run's, for the watch to end, not to requeue.
            # A dropped hub may also have lost the answer of an enqueue that landed: the same read finds it, and
            # an unread one leaves it to the next enqueue, which refuses an item already queued at this head.
            again = isinstance(answer, dict) and answer.get("code") == HUB_UNAVAILABLE and attempt < ENQUEUE_TRIES
            try:
                entry = lane_entry(self.tools.ship, self.work, lands, branch=self.row["branch"], env=self.env,
                                   branchless=build.lane_failed_start(self.db, self.row["build"]) is None)
            except Unread:
                if not again:
                    raise
                entry = None
            if entry and entry.get("status") != "cancelled" and entry.get("expected_head") == head:
                return self.lane_done(entry, delivered, slices, head)
            if not again:  # sd:11504: only a hub that did not answer is asked again, once it answers
                break
            if not self.hub_back():
                return {"run": self.ident, "outcome": None,
                        "why": f"no answer from the hub for {self.settle_seconds:g} s after an enqueue refused: "
                               f"{answer.get('error')}"}
            if not build.enqueuing(self.db, self.ident):  # a cancel asked while the hub was away wins
                if self.fresh()["cancel_requested"]:
                    raise Cancelled
                raise Lost
        reason = answer.get("error") if isinstance(answer, dict) else "no JSON answer"
        if isinstance(answer, dict) and answer.get("code") == MERGE_CONFLICT:
            # Before the probe the lane met this conflict and `build.lane_failed` queued a rebuild; the builder
            # still holds the branch here, so it merges main now, bounded by the run's review rounds.
            return self.conflict_fix(str(reason), head)
        return self.finish("blocked", f"sd-ship lane enqueue refused: {reason}; see {out}")

    def hub_back(self) -> bool:
        """Whether the hub answers this supervisor again within `settle_seconds`, asked every few seconds."""
        stop = time.monotonic() + self.settle_seconds
        while True:
            time.sleep(min(self.beat_seconds, 5.0))
            try:
                self.db.execute("SELECT 1").fetchone()
                return True
            except HUB_FAULTS:
                if time.monotonic() >= stop:
                    return False

    def unfinished_aside(self, head: str, lands: list[int]) -> bool:
        """Whether a member the run skipped may have unfinished work on the branch (`uncited`, review of
        sd:11248); False when it skipped none."""
        members = [self.lead, *self.others]
        return any(item not in lands for item in members) and self.uncited(head, members)

    def lane_done(self, entry: dict, delivered: list[int], slices: list[int], head: str) -> str | dict:
        lands = [*delivered, *slices]
        if build.enqueued(self.db, self.ident, delivered, slices=slices, uncited=self.unfinished_aside(head, lands)):
            add_note(self.db, lands[0], "comment",
                     f"Build run {self.ident} enqueued {self.row['branch']} in the lane"
                     f"{' as entry ' + str(entry.get('id')) if entry.get('id') else ''}")
            return "enqueued"
        if self.fresh()["cancel_requested"]:
            return self.finish("blocked", f"a cancel was asked after the lane entry was written; cancel it with "
                                          f"`sd-ship lane cancel {lands[0]}`")
        raise Lost

    def publish(self, head: str, title: str, delivered: list[int]) -> str | dict:
        """An unmanaged repository's end (pack sd:7868): push the branch, open or find its draft pull request,
        link it on the first delivered task, then `enqueued` with the run's `detail` naming it. No lane, no merge.

        Each step finds its own state on a retry: the push of the same head is a no-op, an open pull request
        for the branch is reused, and the link of the same url changes nothing.
        """
        remote = self.db.execute(f"SELECT remote FROM repo WHERE path IN ({paths.placeholders(paths.keys(self.row['repo']))})",
                                 paths.keys(self.row["repo"])).fetchone()
        repository = build.github_repository(remote["remote"] if remote else None)
        if not repository:
            return self.finish("blocked", "the repository's remote is not on GitHub, so no draft pull request opens")
        branch = self.row["branch"]
        # The owners of a private repository already see work names; a public one, or one whose visibility did
        # not read, is scanned first, as machine-setup guards only public clones (operator ruling, pack sd:7868).
        if self.private(repository):
            self.note(self.lead, f"Build run {self.ident}: {repository} is private, so the "
                                 f"privacy-pattern scan before the push was skipped")
        else:
            leaked = self.leaks(head, title)
            if leaked:
                return self.finish("blocked", f"nothing was pushed: {leaked}")
        if self.child([*self.tools.git, "-C", str(self.work), "push", "-q", "origin", f"{head}:refs/heads/{branch}"],
                      cwd=self.work, name="push") != 0:
            return self.finish("blocked", f"git push of {branch} to origin failed; see {self.out('push.err')}")
        url = self.open_pull(repository, branch, title, head)
        if isinstance(url, dict):
            return url
        try:
            contributions.configure(self.db, delivered[0], {"pull_url": url}, who="build")
        except WorkflowError as error:
            return self.finish("blocked", f"{url} is open, but linking it on sd:{delivered[0]} failed: {error}")
        if not build.write(self.db, self.ident, detail=build.DRAFT_PULL + url):
            raise Lost
        if build.enqueued(self.db, self.ident, delivered, held_by=build.DRAFT_PULL + url,
                          uncited=self.unfinished_aside(head, delivered)):
            add_note(self.db, delivered[0], "comment",
                     f"Build run {self.ident} pushed {branch} and opened {build.DRAFT_PULL}{url}; "
                     f"its owners merge it, and the merge closes the delivered items")
            return "enqueued"
        if self.fresh()["cancel_requested"]:
            return self.finish("blocked", f"a cancel was asked after {url} opened; close it on GitHub")
        raise Lost

    def private(self, repository: str) -> bool:
        """True only when `gh repo view` reads `repository` as private; a failed or odd read is False (public)."""
        try:
            done = subprocess.run([*self.tools.gh, "repo", "view", repository, "--json", "isPrivate"],
                                  capture_output=True, text=True, timeout=READ_SECONDS, check=False,
                                  stdin=subprocess.DEVNULL, env=self.env)
            answer = json.loads(done.stdout) if done.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, ValueError):
            return False
        return isinstance(answer, dict) and answer.get("isPrivate") is True

    def leaks(self, head: str, title: str) -> str:
        """What the privacy-pattern scan refuses in the text a publish sends; "" when it passed.

        It reads the title, the body, and each commit in base..head as `leak-guard.sh check` does: its message,
        the paths it touches and its added lines. A scan that matches, fails or has no pattern is a refusal:
        unknown is not clean before a push to someone else's repository.
        """
        # Bytes throughout, split on LF alone: a file or body that is not UTF-8 is scanned, not a crash, and a CR
        # or form feed inside a line does not cut it in two (review of ac8175265). Patterns match ASCII values.
        try:
            body = self.body.read_bytes()
        except OSError:
            body = b""
        span = f"{self.base()}..{head}"
        # A merge commit's diff is against its first parent, the branch: every byte the merge adds to the
        # branch, a conflict resolution's too, which plain `git log` leaves out (review of 5a5adca64). Beside it
        # come main's bytes, already in the target repository: a match there blocks, it never leaks. `--cc`
        # would show only the resolution, in a combined format this parse does not read. A root commit's diff
        # is forced on, whatever `log.showRoot` says.
        git = [*self.tools.git, "-C", str(self.work), "-c", "core.quotePath=false", "-c", "log.showRoot=true",
               "log", "--no-color", "--no-ext-diff", "--no-renames", "--diff-merges=first-parent"]
        messages = _read_bytes([*git, "--format=%B", span], env=self.env)
        touched = _read_bytes([*git, "--format=", "--name-only", "-z", span], env=self.env)
        diff = _read_bytes([*git, "--format=", "-p", "--unified=0", span], env=self.env)
        # A file's header runs from `diff --git` to its first `@@`: mode, index, rename, `Binary files` and the
        # `---`/`+++` lines are skipped there, and a hunk line is `+`, `-` or `\`, so `+++x` in a hunk is the
        # added line `++x`. Messages and paths come from their own reads, never from this parse.
        added, header = [], False
        for line in diff.split(b"\n"):
            if line.startswith(b"diff --git "):
                header = True
            elif line.startswith(b"@@"):
                header = False
            elif not header and line.startswith(b"+"):
                added.append(line[1:])
        parts = [("the title", [title.encode("utf-8", "surrogateescape")]), ("the body", body.split(b"\n")),
                 ("the commits", [*messages.split(b"\n"), *(name for name in touched.split(b"\0") if name), *added])]
        text = b"".join(line.replace(b"\n", b" ") + b"\n" for _part, lines in parts for line in lines)
        try:
            done = subprocess.run(self.tools.guard, input=text, capture_output=True, timeout=READ_SECONDS,
                                  check=False, env=self.env)
        except (OSError, subprocess.SubprocessError) as error:
            return f"the privacy-pattern scan did not run: {type(error).__name__}"
        if done.returncode == 0:
            return ""
        if done.returncode != 1:
            return (f"the privacy-pattern scan could not check the text (exit {done.returncode}; 3 is no pattern "
                    f"file): {done.stderr.decode('utf-8', 'replace').strip()[-300:]}")
        hits, first = set(), 1
        numbers = {int(word) for word in done.stdout.split() if word.isdigit()}
        for part, lines in parts:
            if any(first <= number < first + len(lines) for number in numbers):
                hits.add(part)
            first += len(lines)
        return f"a privacy pattern matches {', '.join(sorted(hits)) or 'the text'}; replace the value with a synthetic one"

    def open_pull(self, repository: str, branch: str, title: str, head: str) -> str | dict:
        """The open pull request for `branch`, or a new draft one; its url, or the run's blocked end.

        `gh pr list --head` matches the branch name alone, so a fork's pull request with the same name is
        listed too, and is never this run's: only one from `repository` itself counts. That one must target
        the run's base and hold the pushed `head`, or it is not linked (review of b34af431e). GitHub moves
        `headRefOid` a moment after a push, so another head is unread, for the reap's retry to read again.
        """
        listed = _read([*self.tools.gh, "pr", "list", "--repo", repository, "--head", branch, "--state", "open",
                        "--json", "url,isCrossRepository,baseRefName,headRefOid", "--limit", "5"], env=self.env)
        try:
            rows = json.loads(listed)
        except ValueError:
            raise Unread("gh pr list answered no JSON") from None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise Unread("gh pr list gave no list of pull requests")
        if not all(isinstance(row.get("url"), str) and contributions.PULL.fullmatch(row["url"])
                   and isinstance(row.get("isCrossRepository"), bool) for row in rows):
            raise Unread("gh pr list gave no pull-request urls with their head repository")
        own = [row for row in rows if row["isCrossRepository"] is False]
        if len(own) > 1:
            return self.finish("blocked", f"{len(own)} open pull requests use {branch}: "
                                          f"{', '.join(row['url'] for row in own)}")
        if own:
            url, base = own[0]["url"], self.base().removeprefix("origin/")
            if own[0].get("baseRefName") != base:
                return self.finish("blocked", f"{url} uses {branch} but targets {own[0].get('baseRefName')!r}, "
                                              f"not {base!r}; it was not linked: close it or retarget it")
            if own[0].get("headRefOid") != head:
                raise Unread(f"{url} reads head {own[0].get('headRefOid')!r}, not the pushed {head[:12]}")
            return url
        out = self.out("pull")
        self.empty(out, "pull")
        if self.child([*self.tools.gh, "pr", "create", "--repo", repository, "--draft", "--head", branch,
                       "--base", self.base().removeprefix("origin/"), "--title", title, "--body-file", str(self.body)],
                      cwd=self.work, name="pull") != 0:
            return self.finish("blocked", f"gh pr create refused the draft pull request; see {self.out('pull.err')}")
        found = [line.strip() for line in out.read_text(encoding="utf-8").splitlines()
                 if contributions.PULL.fullmatch(line.strip())]
        if not found:
            # Opened, perhaps, with its url unread: the retry's list finds it, so none opens twice.
            raise Unread(f"gh pr create printed no pull-request url; see {out}")
        return found[-1]

    def checking(self) -> str:
        """After an auto-pickup merge: refresh the repository, then the dashboard's health (design, "Auto-pickup").

        A non-zero exit turns auto-pickup off and files an item (`build.health_failed`), then the run cleans up.
        A check that gives no answer raises, so the reap retries it once; a second loss is `_health_unknown`.
        A refresh refused busy, nothing moved (`REFRESH_BUSY`), is no answer too (sd:11068).
        """
        self.enter("checking")
        for argv, name, said in (([*self.tools.sync, "refresh", str(self.repo)], "checking-sync", "repo-sync.sh refresh"),
                                 ([*self.tools.health, "health"], "checking-health", "dashboard.sh health")):
            errors = self.out(name + ".err")
            # The log appends across attempts: only this attempt's lines count, so an earlier busy line excuses nothing.
            offset = errors.stat().st_size if errors.is_file() else 0
            code = self.child(argv, cwd=self.repo, name=name)
            if code == 1 and name == "checking-sync":
                busy = _busy_refusal(errors, offset)
                if busy is not None:
                    raise Unread(f"`{said}` refused, nothing moved: still waiting for {busy}; no answer yet")
            if code != 0:
                build.health_failed(self.db, self.ident, f"`{said}` exit {code}; output in {self.out(name)}")
                break
        return "cleaning"

    def cleaning(self) -> dict:
        self.enter("cleaning")
        try:  # a run that died mid-removal left the tree aside
            put_back(self.tools.git, str(self.repo), str(self.work), env=self.env)
        except Unread as unread:
            self.note(self.lead, f"Build run {self.ident} kept worktree {self.work}: it is aside ({unread})")
            return self.finish("done", f"worktree {self.work} kept: aside")
        if not self.work.is_dir():
            return self.finish("done", f"worktree {self.work} was already removed")
        # A session other than this run's builder works in it (pack sd:6024): it stays, and keeps every file.
        own = self.fresh()["session_id"]
        holds = holds_on(self.db, str(self.work), exclude=(own,) if own else ())
        if holds:
            self.note(self.lead, f"Build run {self.ident} kept worktree {self.work}: {holds}")
            return self.finish("done", f"worktree {self.work} kept: {holds}")
        generated = repos.generated_paths(self.db, self.repo)
        try:
            # sd:10752: a file the repository declares its tools write keeps no tree; any other file does.
            dirty = kept_files(self.tools.git, str(self.work), env=self.env, generated=generated)
        except Unread as unread:
            dirty = f"unread: {unread}"
        if dirty:
            first = dirty.split("\n")[0]
            self.note(self.lead, f"Build run {self.ident} kept worktree {self.work}: it is not clean ({first})")
            return self.finish("done", f"worktree {self.work} kept: not clean")
        try:
            # The hold and the clean check read above went stale meanwhile: both are read again with the remove.
            held = remove_unheld(self.db, self.tools.git, str(self.repo), str(self.work),
                                 exclude=(own,) if own else (), generated=generated, env=self.env)
        except Unread as unread:
            self.note(self.lead, f"Build run {self.ident} kept worktree {self.work}: git worktree remove failed "
                                 f"({unread})")
            return self.finish("done", f"worktree {self.work} kept: removal failed")
        if held:
            self.note(self.lead, f"Build run {self.ident} kept worktree {self.work}: {held}")
            return self.finish("done", f"worktree {self.work} kept: {held}")
        return self.finish("done", f"worktree {self.work} removed")

    # ------------------------------------------------------------ helpers

    def body_lint(self) -> str | None:
        """The body lint's refusal of the body as it is now, naming its first FAIL lines; None when it passes.

        A foreign repository's docs tree follows none of this pack's rules: only the body is linted there.
        """
        errors = self.out("lint.err")
        self.empty(errors, "lint")
        if self.child(self.lint(), cwd=self.work, name="lint") == 0:
            return None
        # The lint prints its failures on stderr; its stdout holds only notes (pack sd:6402).
        try:
            failures = [line[5:] for line in errors.read_text(encoding="utf-8").splitlines()
                        if line.startswith("FAIL ")]
        except (OSError, ValueError):
            failures = []
        return (f"sd-docs-lint refused the body at {self.body}: "
                f"{'; '.join(failures[:3]) or 'no FAIL line'}; see {errors}")

    def lint(self) -> list[str]:
        """The body lint's argv, as the run checks the body and as the brief has the builder run it (sd:11664).
        A foreign repository's docs tree follows none of this pack's rules: only the body is linted there."""
        only = ["--body-only"] if build.unmanaged(self.db, self.row["repo"]) else []
        return [*self.tools.lint, "--pr-body", str(self.body), *only]

    def builder_report_lint(self) -> list[str]:
        """The lint the brief has the builder run before its report: the body lint, and with the title enqueue's
        own check of the title, body and commits (sd:12839); a foreign repository reaches no lane, so no title."""
        lint = self.lint()
        return lint if "--body-only" in lint else [*lint, "--pr-title", str(self.title)]
