"""Build run fix steps: the fix rounds, the ruling round, and the enqueue fix rounds.

Part of `build_run`, split by verb (pack sd:11310). `Supervisor` inherits `FixSteps`;
its methods read the supervisor's state and its other steps through `self`. It imports
`build_run_base`, `build_run_judge` and `build_run_dispatch`, never `build_run`.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import build, pack
from .backup import BULK_PATTERN
from .build_run_base import (
    CAP_ASKED,
    CONFLICT_FIX,
    CONFLICT_FIXES,
    EFFORT,
    ESCALATE_AFTER,
    FIX,
    ITEM_ROUNDS,
    PRECHECK_FIX,
    REVIEW_ROUNDS,
    ROUND_HEAD,
    RULING,
    STRONGEST,
    Lost,
)
from .build_run_dispatch import CAP_SPLIT, _ship_body, log_dir
from .build_run_judge import CARRIED_ROW, Unread
from .database import transaction
from .writes import add_note, record_state

#: How long the supervisor waits on the bulk root for an archived round file: it may be a network mount
#: that hangs, as the archive's copier waits `ARCHIVE_DEADLINE_SECONDS` at most (sd:13886 review).
BULK_READ_SECONDS = 20

#: The longest line the round cap's question gives one blocker (pack sd:13825).
CAP_LINE = 300


class FixSteps:
    """`Supervisor`'s fix steps: the fix rounds, the ruling round, and the fix rounds an enqueue refusal starts."""

    #: The bulk root's copy of the round file once `archived_round` read it, and why it did not read; None before.
    _archived_round: tuple[str, str] | None = None
    #: The file the last `round_blockers` could not read and why; "" for one that read or is absent (sd:16946).
    round_unread: str = ""

    if TYPE_CHECKING:
        def __getattr__(self, name: str) -> Any:
            """The supervisor's state and its other steps, which `Supervisor` holds."""

    def blocked_round(self, blockers: list[dict], head: str) -> str | dict:
        self.blockers = blockers
        self.conflict_file.unlink(missing_ok=True)  # this round's blockers are the fix's now, not a conflict
        # The head these blockers were found at, for the ruling round's rulings: a run a usage limit
        # resumes has another id, so its own review file is no record of it (sd:10286).
        record_state(self.db, "checkpoint", key=f"{ROUND_HEAD}{self.row['build']}", body=head)
        # Whole, as the fix reads them: the lead's note is cut at FINDING_MAX (review of build/sd-1557). A carried
        # one with the blocker it was: a Retry past the cap finds no report of this run (sd:16865).
        part = self.round_file.with_name(f".{self.round_file.name}.{os.getpid()}.part")
        part.write_text(json.dumps([{**row, CARRIED_ROW: was} if (was := self.carried_from(row)) else row
                                    for row in blockers]))
        os.replace(part, self.round_file)
        # Once per child that blocked: a fault after this write re-walks the held review, which is the same review.
        child = (self.last or {}).get("pid")
        self.once(f"round:{child}", self.count_round)
        return self.fix_round()

    def fix_round(self) -> str | dict:
        """What follows a counted round: its fix, or the blocked end. A run stopped after the count, before its
        fix ran, asks it again at Resume (sd:16563)."""
        # Past the item's cap over all its runs, no fix round of any kind: the lead rules what the review did not
        # file (`file_past_cap`, pack sd:13825).
        counted = self.item_rounds()
        capped = {item: count for item, count in counted.items() if count > ITEM_ROUNDS}
        if capped:
            return self.capped_end(capped)
        rounds = self.fresh()["review_round"] or 0
        ruling = self.ruling_due(rounds, max(counted.values(), default=0))
        if rounds < REVIEW_ROUNDS and not ruling:
            return self.fix()
        # The ruling round (sd:10286), or the last plain fix before it. None when every member waits on a
        # question no fix answers; a question on one member leaves the others to fix, as enqueue delivers them
        # without it.
        unasked = [item for item in [self.lead, *self.others]
                   if not build.waits_on_operator(self.db, item, self.row["asked_since"])]
        if unasked and (ruling or rounds == REVIEW_ROUNDS):
            return self.fix(RULING, rounds=rounds) if ruling else self.fix()
        return self.finish("blocked", f"{rounds} review rounds left blockers: {self.summary(self.blockers)}")

    def item_rounds(self) -> dict[int, int]:
        """Each member's blocking review rounds: its build runs' and its lane passes' together, as the
        review-round rule counts them (`reads.review_costs`, pack sd:13825); sd:13543's last rounds were the
        lane's. This run's round counts once `count_round` wrote it."""
        from . import reads  # noqa: PLC0415 - `reads` imports the build family
        # Only the members this run delivers (round 2 review): a member the builder skipped leaves the bundle at
        # this block (`finish`), so its rounds, the lane's on an earlier branch too, must not park the rest. The
        # lead never leaves its bundle, so its rounds count whatever `skipped` lists (pack sd:13858).
        skipped = set(self.skipped()) - {self.lead}
        members = [item for item in [self.lead, *self.others] if item not in skipped]
        costs = reads.review_costs(self.db, members)
        return {item: costs[item]["blocking"] + costs[item]["lane_blocking"] for item in members if item in costs}

    def capped_end(self, capped: dict[int, int]) -> dict:
        """The blocked end past the item cap: one question on each member names every open blocker and asks the
        lead to rule each fix, file or reject (pack sd:13825). It is asked once, on the lead: Retry refuses the
        whole bundle while it waits, and a copy on each member stayed open once the lead's was answered, so
        Retry left those members out (round 1 review). The answer feeds the next run's ruling round
        (`cap_answer`, `ruled`), which fixes, rebuts and files as the run's own ruling round does. The detail
        does not read as `REVIEW_PARKED`: a Retry must not send the reviewer's blockers against the ruling."""
        counted = ", ".join(f"sd:{item} {count}" for item, count in sorted(capped.items()))
        head = (f"Build run {self.ident}: {CAP_ASKED}{ITEM_ROUNDS} blocking review rounds per item "
                f"({counted}), so no fix round runs. Rule every blocker below, one line each, "
                f"`N: fix|file|reject - reason` (`1: fix - <reason>`), in a decision note that answers this "
                f"question, then Retry:")
        options = "\nOption: Fix each blocker in the next build (Recommended)\nOption: Reject each blocker and deliver"
        question = self.listed(head, self.blockers, options)
        mark = f"Build run {self.ident}: {CAP_ASKED}"

        # The members the cap does not name, which the dispatch tick drops once the reap releases the run: its
        # lease holds while this supervisor lives, and a drop refuses a held run (sd:15113, ruling #147855).
        skipped = set(self.skipped()) - {self.lead}
        members = [item for item in [self.lead, *self.others] if item not in skipped]
        # An item whose rounds all met a blocker in one file leaves instead, on a design question: one more patch
        # is not the way, and the others wait for nothing of theirs (sd:16342). Every member so, none leaves.
        repeats = self.repeats(members)
        design = {str(item): self.design_question(item, rows) for item, rows in repeats.items()
                  } if len(repeats) < len(members) else {}
        out = list(repeats) if design else [item for item in members if item not in capped]

        def ask() -> None:
            # Found by its opening, as `rule` finds its note: a supervisor that walks here again without its marks
            # (a new image, a lost answer) asks nothing twice. The split's record lands with the question.
            with transaction(self.db):
                if not self.db.execute("SELECT 1 FROM note WHERE item = ? AND kind = 'question' AND substr(body, 1, ?) "
                                       "= ?", (self.lead, len(mark), mark)).fetchone():
                    asked = add_note(self.db, self.lead, "question", question)
                    if out:
                        record_state(self.db, "checkpoint", key=f"{CAP_SPLIT}{self.ident}",
                                     body={"question": asked, "items": out, "design": design})

        self.once("cap-question", ask)
        return self.finish(
            "blocked", f"{CAP_ASKED}{ITEM_ROUNDS} blocking review rounds per item ({counted}): review rounds "
                       f"left blockers for the lead to rule fix, file or reject: {self.summary(self.blockers)}")

    def listed(self, head: str, blockers: list[dict], options: str) -> str:
        """A question of `head`, one numbered line per blocker as `FINDING_MAX` has room, and `options`."""
        room = build.FINDING_MAX - len(head) - len(options) - 80
        lines: list[str] = []
        for at, row in enumerate(blockers, 1):
            # One line each, cut, so a long one leaves room to name the rest; the blockers note holds them whole.
            line = f"{at}. {' '.join(self.summary([row], None)[2:].split())}"
            line = line if len(line) <= CAP_LINE else line[:CAP_LINE - 3] + "..."
            if sum(len(each) + 1 for each in lines) + len(line) + 1 > room:
                lines.append(f"{len(blockers) - at + 1} more in the `{build.ROUND_BLOCKERS.strip()}` note")
                break
            lines.append(line)
        return "\n".join([head, *lines]) + options

    def repeats(self, members: list[int]) -> dict[int, list[dict]]:
        """This round's blockers in a file each of the last `ITEM_ROUNDS` blocking rounds named, by the one member
        whose commits alone touch that file (sd:16342). Read from this build's rounds' notes on the lead: an
        earlier build's are of another bundle, which a new member had no part in (review of build/sd-5245). A lane
        round has none, a note cut at `FINDING_MAX` may lack the file, and a file with no one owner names no
        item: each counts as no repeat, so the cap question holds the bundle."""
        notes = [body.splitlines() for (body,) in self.db.execute(
            "SELECT body FROM note WHERE item = ? AND kind = 'comment' AND substr(body, 1, ?) = ? "
            "AND timestamp >= (SELECT MIN(created_at) FROM runner_run WHERE build = ?) ORDER BY id DESC LIMIT ?",
            (self.lead, len(build.ROUND_BLOCKERS), build.ROUND_BLOCKERS, self.row["build"], ITEM_ROUNDS))]
        found: dict[int, list[dict]] = {}
        for row in self.blockers if len(notes) == ITEM_ROUNDS else ():
            path = self.locations(row)[0][0]
            starts = tuple(f"{lead}{name}:" for lead in ("- ", f"{build.ROUND_BLOCKERS}- ")
                           for name in {path, str(row.get("path"))})
            if all(any(line.startswith(starts) for line in lines) for lines in notes):
                owners = self.owners(path)
                if len(owners) == 1 and owners <= set(members):
                    found.setdefault(owners.pop(), []).append(row)
        return found

    def owners(self, path: str) -> set[int]:
        """The items the branch's commits on `path` cite or slice; none when git cannot say."""
        ship = _ship_body()
        try:
            commits = self.commits(f"{self.base()}..HEAD", path)
        except Unread:
            return set()
        return {item for commit in commits for item in (*ship.cited_ids("", [commit]), *ship.trailer_refs([commit]))}

    def design_question(self, item: int, blockers: list[dict]) -> str:
        """What a repeat item's question asks once it left its bundle. It does not open as a run's own question
        (`Build run <id>`) does: it is the item's, not its old bundle's."""
        files = ", ".join(sorted({f"`{self.locations(row)[0][0][:CAP_LINE]}`" for row in blockers})[:5])
        return self.listed(
            f"Design question from build run {self.ident}: each of the last {ITEM_ROUNDS} review rounds left a "
            f"blocker in {files}, so one more patch is not the way. The item left its bundle and builds again only "
            f"on a changed design. What replaces the approach? The blockers:", blockers,
            f"\nOption: Write its design first (`sd task edit {item} --work-kind design`), then Build it (Recommended)"
            "\nOption: Build it with the approach this answer names\nOption: Park it")

    def conflict_fix(self, reason: str, head: str) -> str | dict:
        """One fix round for a head enqueue refused `MERGE_CONFLICT` (sd:12837), or the blocked end past its bound.

        No review round: it is counted by its own notes on the lead, up to `CONFLICT_FIXES`, so a run at its review
        bound still recovers. It keeps the last blocking round's record (`round_file`, its head) as it was: the ruling round's rulings stay applied to it.
        """
        done = self.db.execute("SELECT COUNT(*) FROM note WHERE item = ? AND body LIKE ?",
                               (self.lead, CONFLICT_FIX + "%")).fetchone()[0]
        # Marked by the refusing enqueue child, not the head: a fix that leaves the head as it was is one more
        # attempt, and a head-keyed mark let it pass the bound forever (sd:12837). A replay of this enqueue holds
        # the same child, so its note, already counted, does not count twice. A note whose answer was lost
        # (`unknown`) passed the bound before it was sent: `once` asks the hub, as `precheck_fix` does (sd:13128).
        mark = f"conflict:{(self.last or {}).get('pid')}"
        if mark not in self.marks and mark not in self.unknown and done >= CONFLICT_FIXES:
            return self.finish("blocked", f"sd-ship lane enqueue refused after {done} conflict fix rounds: {reason}")
        self.once(mark, lambda: add_note(
            self.db, self.lead, "comment",
            f"{CONFLICT_FIX}{min(done + 1, CONFLICT_FIXES)} of {CONFLICT_FIXES} at {head[:12]}: "
            f"{reason}"[:build.FINDING_MAX]))
        self.blockers = [{"path": "enqueue check", "line": "-", "summary": reason}]
        part = self.conflict_file.with_name(f".{self.conflict_file.name}.{os.getpid()}.part")
        part.write_text(json.dumps(self.blockers))
        os.replace(part, self.conflict_file)
        return self.fix()

    def precheck_fix(self, refused: list[str], head: str) -> str | dict:
        """One fix round for what an enqueue check refused at `head`, or the blocked end past its bound.

        No review ran, so no review round counts (sd:12987): two of them asked a failure table before any review.
        Its own notes on the lead bound it, `REVIEW_ROUNDS` + 1 per run, as many fixes as review rounds allow.
        It keeps its blockers where a conflict fix keeps its own (`conflict_file`), so a resumed fix reads them.
        """
        prefix = f"{PRECHECK_FIX}{self.ident} "
        done = self.precheck_fixes()
        bound = REVIEW_ROUNDS + 1
        reason = "; ".join(refused)
        # Marked by the builder child whose head was refused: a replay of this check holds the same child. A
        # note whose answer was lost (`unknown`) passed the bound before it was sent, and the count may hold it
        # now: `once` asks the hub about it, the bound does not count it against its own fix (review of sd:12987).
        mark = f"precheck:{(self.last or {}).get('pid')}"
        if mark not in self.marks and mark not in self.unknown and done >= bound:
            return self.finish("blocked", f"the enqueue checks still refused after {done} fix rounds: {reason}")
        self.once(mark, lambda: add_note(self.db, self.lead, "comment",
                                         f"{prefix}{min(done + 1, bound)} of {bound} at {head[:12]}: "
                                         f"{reason}"[:build.FINDING_MAX]))
        self.blockers = [{"path": "enqueue check", "line": "-", "summary": text} for text in refused]
        part = self.conflict_file.with_name(f".{self.conflict_file.name}.{os.getpid()}.part")
        part.write_text(json.dumps(self.blockers))
        os.replace(part, self.conflict_file)
        return self.fix()

    def precheck_fixes(self) -> int:
        """How many fix rounds an enqueue check gave this run (`precheck_fix`), from its notes on the lead."""
        prefix = f"{PRECHECK_FIX}{self.ident} "
        return self.db.execute("SELECT COUNT(*) FROM note WHERE item = ? AND substr(body, 1, ?) = ?",
                               (self.lead, len(prefix), prefix)).fetchone()[0]

    def conflict_blockers(self) -> list[dict]:
        """The enqueue conflict a fix is working on, as `conflict_fix` kept it; [] for none or an unreadable file."""
        try:
            rows = json.loads(self.conflict_file.read_text())
        except (OSError, ValueError):
            return []
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def known_failure(self) -> bool:
        """Whether the last blocking round, after which a fix ran, failed a check: a blocker with no line
        that is no enqueue check, from this run's checks or the review's gate (sd:10914)."""
        return bool(self.fresh()["review_round"]) and any(
            row.get("line") == "-" and row.get("path") != "enqueue check" for row in self.round_blockers())

    def round_blockers(self) -> list[dict]:
        """The last blocking round's findings as `blocked_round` kept them; [] for none or an unreadable file,
        which `round_unread` then names.

        Where this run writes them, else the copy `archive` moved under the bulk root once the blocked run was
        released: the Retry after the round cap rules them, and found none (sd:13886). Every later round
        writes the local file, so the bulk copy is read only while no newer one exists."""
        self.round_unread = ""
        try:
            text = self.round_file.read_text()
        except FileNotFoundError:
            text, self.round_unread = self.archived_round()
        except OSError as error:
            self.round_unread = f"{self.round_file}: {error.strerror or error}"
            return []
        try:
            rows = json.loads(text)
        except ValueError:
            return []
        return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []

    def rounds_lost(self) -> str:
        """Why the last `round_blockers` gave a ruling round nothing to rule: the file and its error, or the plain
        wording for one that is absent or holds no blocker (sd:16946)."""
        return "the round's blockers did not read" + (
            f": {self.round_unread}; Retry once the disk answers" if self.round_unread else "")

    def archived_round(self) -> tuple[str, str]:
        """The bulk root's copy of the round file, "" for none, and why it did not read, "" for an absent one; read
        once per supervisor, on a daemon thread waited on `BULK_READ_SECONDS` at most: the bulk root may be a
        network mount that hangs, and an unanswered read reads as no blocker, so the ruling round ends blocked
        rather than stalls (sd:13886)."""
        if self._archived_round is not None:
            return self._archived_round
        bulk = pack.machine_value("bulk_storage_root", BULK_PATTERN, self.env)
        moved = log_dir(Path(bulk).expanduser(), self.row["repo"]) / self.round_file.name if bulk else None
        found: list[tuple[str, str]] = []

        def read(path: Path) -> None:
            try:
                found.append((path.read_text(), ""))
            except FileNotFoundError:
                found.append(("", ""))
            except (OSError, ValueError) as error:
                found.append(("", f"{path}: {getattr(error, 'strerror', None) or error}"))

        if moved is None or moved == self.round_file:
            self._archived_round = "", ""
        else:
            reader = threading.Thread(target=read, args=(moved,), name="sd-round-file-read", daemon=True)
            reader.start()
            reader.join(BULK_READ_SECONDS)
            self._archived_round = found[0] if found else ("", f"{moved}: no answer in {BULK_READ_SECONDS:g} s")
        return self._archived_round

    def resume_fix(self) -> str | dict:
        """The interrupted fix again, with its own brief: a fix or the ruling round (`fix_round`)."""
        return self.fix_round() if self.fresh()["review_round"] else self.fix()

    def count_round(self) -> None:
        """The round's count, its step and its note at once: a stop or a loss after a count left at `reviewing`
        reviewed the unfixed head again and charged a second round (sd:16563)."""
        with transaction(self.db):
            if not build.write(self.db, self.ident, step="fixing",
                               review_round=(self.fresh()["review_round"] or 0) + 1):
                raise Lost
            # The record the brief's checklist counts (sd:9770).
            add_note(self.db, self.lead, "comment",
                     (build.ROUND_BLOCKERS + self.summary(self.blockers, limit=None))[:build.FINDING_MAX])

    def fix_role(self) -> str:
        """What this round's fix child starts as: a round's count moves only between two fixes."""
        return f"fix:{self.fresh()['review_round'] or 0}"

    def fix(self, brief: str = FIX, **extra: object) -> str | dict:
        self.enter("fixing")
        session = self.fresh()["session_id"]
        if not session:
            return self.finish("blocked", "no builder session recorded to resume for the fix")
        blockers = self.summary(self.blockers, limit=None)
        if brief is RULING:
            # Numbered, as the rulings name them. A rulings file from an earlier child is not this round's
            # (a usage-limit resume, a retry that kept the count); a replayed child keeps what it wrote.
            blockers = self.numbered(self.blockers)
            if not self.will_replay("claude", self.fix_role()):
                self.rulings.unlink(missing_ok=True)
        prompt = brief.format(blockers=blockers, **self.brief(), **extra, rulings=self.rulings)
        rounds = self.fresh()["review_round"] or 0
        # The ruling round runs on the strongest model whatever this run's count: an item's round 3 can be a
        # retried run's first (sd:14520).
        if rounds <= ESCALATE_AFTER and brief is not RULING:
            return self.claude(prompt, session=session, then="reviewing", role=self.fix_role())
        self.once("escalated", lambda: self.escalate(rounds))
        return self.claude(prompt, session=session, then="reviewing",
                           role=self.fix_role(), model=STRONGEST, fallback=build.OPUS)

    def escalate(self, rounds: int) -> None:
        """Record on the lead item that this run's fix rounds now escalate (pack sd:9264).

        A note, not the run's `model`: a retry copies that column, and its first build should not escalate.
        """
        add_note(self.db, self.lead, "comment", f"Build run {self.ident}: fix rounds escalated to {STRONGEST} at "
                                                f"{EFFORT} effort after {rounds} review rounds with blockers")
