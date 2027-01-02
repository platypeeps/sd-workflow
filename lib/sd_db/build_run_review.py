"""Build run review steps: the review child, its prior report, deferred and ruled blockers, the checks.

Part of `build_run`, split by verb (pack sd:11310). `Supervisor` inherits `ReviewSteps`;
its methods read the supervisor's state and its other steps through `self`. It imports
`build_run_base`, `build_run_judge` and `build_run_dispatch`, never `build_run`.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import shlex
import sqlite3
from collections.abc import Callable, Collection
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import build, paths, repos
from .activity_reads import NO_DIFF
from .build_run_base import (
    CAP_ASKED,
    EVIDENCE_MAX,
    FILED,
    GATE_NOT_STARTED,
    HELD_NOTES,
    ITEM_ROUNDS,
    NOT_APPLIED,
    PRIOR_REPORT_BYTES,
    RATE_LIMIT_WAIT_SECONDS,
    RATE_LIMIT_WAITS,
    REASON_MAX,
    REVIEW_ROUNDS,
    ROUND_HEAD,
    RULED,
    RULINGS,
    RULINGS_APPLIED,
)
from .build_run_dispatch import _checks_environ
from .build_run_judge import (
    CALL_DEPTH,
    CALL_HITS,
    CARRIED_ROW,
    NAMED_DUNDERS,
    Unread,
    _grep,
    _has_text,
    _read,
    aliases,
    bound_names,
    callable_words,
    changed_lines,
    defined_names,
    definition,
    finding_words,
    function_words,
    implicit,
    instance_files,
    literals,
    names_in,
    round_words,
    ruleable,
    statement,
    unwalked,
)
from .database import transaction
from .errors import SdDbError
from .writes import add_note, create_item, record_state, reopen_note

#: `sd-review` triggers past the item's ruling round that name no data-loss, secret-leak or trust-boundary path:
#: `file_past_cap` files these, and any other trigger, or none, still blocks (sd:14520).
FILED_TRIGGERS = frozenset({"caller", "recorded", "synthetic", "out_of_model"})
#: sd:15852. What a blocker's own family or summary says when it loses data or leaks a secret. `trigger` asks a
#: reader where the input comes from, so `caller` fits a loss a real caller reaches, and such a blocker was
#: filed past the cap on that word alone. A floor, not a reading: a hit only keeps the blocker for the lead.
LOSS_OR_LEAK = re.compile(
    r"(?i)data[-_ ]?loss|secret[-_ ]?leak|\bleak(?:s|ed|ing|age)?\b"
    r"|\b(?:los(?:e|es|ing|t)|delet(?:e|es|ed|ing)|overwrit(?:e|es|ing|ten)|truncat(?:e|es|ed|ing)"
    r"|corrupt(?:s|ed|ing)?|destroy(?:s|ed|ing)?|wip(?:e|es|ed|ing))\b"
    r"|\b(?:secret|credential|password|passphrase)s?\b|\b(?:api|private|access)[-_ ]?(?:key|token)s?\b")


def fileable(row: dict) -> bool:
    """Whether blocker `row` may be filed past the cap: its trigger is one of `FILED_TRIGGERS`, and neither its
    family nor its summary says it loses data or leaks a secret (`LOSS_OR_LEAK`, sd:15852)."""
    said = " ".join(value for value in (row.get("family"), row.get("summary")) if isinstance(value, str))
    return isinstance(trigger := row.get("trigger"), str) and trigger in FILED_TRIGGERS and not LOSS_OR_LEAK.search(said)

#: The one form a FILE ruling's reason names the item the lead filed for it in: it starts `filed as sd:N`.
CITED = re.compile(r"filed as sd:(\d{1,18})\b")
#: The marks of a run's one schema merge, and of a finished review it set aside, each with its head (sd:15203).
SCHEMA_MERGE, SET_ASIDE = "schema-merge:", "set-aside:"


def cited_item(db: sqlite3.Connection, reason: str, delivered: Collection[int] = ()) -> int | None:
    """The item `reason` cites as the blocker's filing, else None (sd:14780). Only a reason that starts
    `filed as sd:N`, N open and not in `delivered` (it closes with the build), cites: any other wording,
    a negated or past mention included, files a follow-up (lead 2026-12-19, round 9)."""
    match = CITED.match(reason)
    if match and int(match[1]) not in delivered and db.execute(
            "SELECT 1 FROM item WHERE id = ? AND status != 'done'", (int(match[1]),)).fetchone():
        return int(match[1])
    return None


def follow_up_item(db: sqlite3.Connection, repo: str, branch: str, row: dict) -> int:
    """The item a review blocker of `branch` is filed as, by a build or by lane prepare (sd:15149). It waits on
    nothing: a wait on the item it came from let neither land (sd:15146)."""
    title = f"Review follow-up from build {branch}: {row.get('path')}:{row.get('line')} {row.get('summary') or ''}"
    return create_item(db, kind="task", title=title[:200], repo=repo)


def open_blockers(report: dict) -> list[dict]:
    """A review report's blocking findings in order: `sd-review` carries the first as `B1`."""
    rows = report.get("findings") if isinstance(report.get("findings"), list) else []
    return [row for row in rows if isinstance(row, dict) and row.get("disposition") == "blocking"]


class ReviewSteps:
    """`Supervisor`'s review steps: the review child and its answer, the prior report it verifies, deferred and ruled blockers, and the checks the review did not run."""

    if TYPE_CHECKING:
        def __getattr__(self, name: str) -> Any:
            """The supervisor's state and its other steps, which `Supervisor` holds."""

    #: The files the last `deferred` judged against, the branch's own: a rebuttal lapses once one changes.
    judged: tuple[str, ...] = ()

    def reviewing(self) -> str | dict:
        self.enter("reviewing")
        self.conflict_file.unlink(missing_ok=True)  # the conflict fix, if one ran, is over: review its head
        head = self.head()
        ruled = self.ruling_round()
        if ruled:
            asked = self.ruled(head)  # the ruling round ran: its rulings, before the review that reads them
            if asked is not None:
                return asked
        # What enqueue would refuse goes back to the builder before a review is spent (pack sd:6926).
        refused = self.prechecked(head)
        if refused:
            return self.precheck_fix(refused, head)
        # A check the last round failed runs again first: one that still fails spends no review (sd:10914).
        # ponytail: the whole check, not only its failing tests; a narrower rerun if the gate's cost bites.
        rerun = self.own_checks(head) if self.known_failure() else None
        if isinstance(rerun, (dict, str)):
            return rerun
        if rerun:
            return self.blocked_round(rerun, head)
        if ruled and self.ruled_unchanged(head):
            # The review that found the blockers judged this very tree; a second one only rewords them (sd:14779).
            # Its blocking report ran no gate: the repository's checks run here, once.
            failed = rerun if rerun is not None else self.own_checks(head)
            if isinstance(failed, (dict, str)):
                return failed
            if failed:
                return self.blocked_round(failed, head)
            # No receipt of its own: prepare reads the rulings `rule` recorded (`sd_ship_review.build_ruled`), and
            # `sd-review` keeps their evidence and lapse rules (lane review of build 4413).
            self.once(f"ruled-unchanged:{head}", lambda: self.note(
                self.lead, f"Build run {self.ident}: the ruling round ruled every blocker reject or file and added "
                           f"no commit, so no second review runs; enqueuing at the ruled head {head[:12]}"))
            self.reviewed = head
            return "enqueuing"
        answer: dict | None = None
        argv, prior = self.review_plan(head)
        unknown = waits = 0
        while unknown < 2:
            out = self.out("review")
            self.empty(out, "review")
            self.child(argv, cwd=self.work, name="review")
            answer = self.review_answer(out, head)
            # A delta verdict stands for the branch only on a report that covers it (sd:9769): one that covers
            # nothing (another binding, a short round) is no pass, and the branch is reviewed in full.
            # A skipped delta (docs only) read no code: it proves no prior code blocker fixed (sd:9769).
            if answer is not None and not (prior and (answer["status"] == "skipped" or answer["status"] in (
                    "clean", "advisory") and not answer["covers"])):
                break
            if answer is None and self.rate_limited(out):
                if waits >= RATE_LIMIT_WAITS:
                    return self.finish("blocked", f"the review stayed rate_limited after {waits} waits of "
                                                  f"{RATE_LIMIT_WAIT_SECONDS:g} s at {head[:12]}; see {out}")
                waits += 1
                self.note(self.lead, f"Build run {self.ident}: the review is rate_limited at {head[:12]}; "
                                     f"asking again in {RATE_LIMIT_WAIT_SECONDS:g} s ({waits} of {RATE_LIMIT_WAITS})")
                self.pause(RATE_LIMIT_WAIT_SECONDS)
                continue
            if answer is None and self.refused_empty(out):  # no diff: asking again finds none (sd:11079)
                return self.finish("blocked", f"{NO_DIFF} at {head[:12]}: "
                                              f"nothing to review; see {out}")
            unknown += 1
            answer = None
            if prior:  # `sd-review` can refuse a verify plan (input past its bound): retry the branch in full
                # verify args close the argv; a stacked branch's full review keeps its fork base (sd:15105)
                argv, prior = [*argv[:argv.index("--verify-report")], *self.stacked_base(head)], None
        if answer is None:
            return self.finish("blocked", f"the review gave no answer twice at {head[:12]}; see {self.out('review')}")
        # A blocking report this run settles to a pass is no pass `sd-review` recorded for the lane (sd:10919).
        settled = answer["status"] == "blocking"
        # `sd-review` runs no gate in an unmanaged checkout (sd:5953): the repository's own checks run here.
        # A rerun that passed at `head` is this round's check: it runs once (sd:10914).
        unmanaged = build.unmanaged(self.db, self.row["repo"])
        checked: list[dict] | dict | str | None = rerun
        # `sd-review` runs no gate on a blocking report: a pass made from one here runs the checks (sd:10286).
        ungated = unmanaged or answer["status"] == "blocking"
        # Read before `file_new_findings` rebuilds the answer: only a whole report may settle to a pass. A
        # full-branch one with no `covers_from` read patches only, as a delta's does (sd:10286).
        whole = bool(answer.get("complete")) and bool(answer.get("covers"))
        # A short report, or one `sd-review` cleared `covers_from` on (a binding change), blocks (sd:9769).
        if prior and answer["status"] == "blocking" and answer.get("complete") and answer.get("covers"):
            new, blockers = self.deferred(answer, prior, head)
            if ungated and not blockers and checked is None:  # before any rebuttal: a failed check, a fix round
                reviewed = (answer, prior)

                def merging() -> None:  # the merged head's review may omit what this one deferred: file it first
                    self.file_new_findings(*reviewed, head, rebut=False, split=(new, blockers))
                    self.set_aside(head, prior)
                checked = self.own_checks(head, merging)
            answer = self.file_new_findings(answer, prior, head, rebut=not checked, split=(new, blockers))
            if isinstance(checked, (dict, str)):
                return checked
        # A short or uncovered report proves nothing else clean: a cleared ruling must not pass it (sd:10286).
        if whole and answer["status"] == "blocking" and self.ruling_round():
            answer = self.settled(answer, head)
        if whole and answer["status"] == "blocking" and max(self.item_rounds().values(), default=0) >= ITEM_ROUNDS:
            answer = self.file_past_cap(answer, head)
        if answer.get("held") and not whole:  # `sd-review` held a repeat back in a report that proves no rest clean
            return self.blocked_round(answer["held"], head)
        if answer["status"] in ("clean", "advisory", "skipped"):
            failed = checked if checked is not None else self.own_checks(
                head, lambda: self.set_aside(head, prior)) if ungated else []
            if isinstance(failed, (dict, str)):
                return failed
            if failed:
                return self.blocked_round(failed, head)
            if whole and settled and answer["status"] in ("clean", "advisory"):
                self.once(f"lead-pass:{head}", lambda: self.lead_pass(head, answer["status"]))
            self.reviewed = head
            return "enqueuing"
        return self.blocked_round(answer["blockers"], head)

    def ruling_round(self) -> bool:
        """Whether this review follows a ruling round, whose rulings `ruled` applies before it and `settled`
        reads after: the run's own (`ruling_due`, sd:10286), or, before this run's first review, the one that
        carried out the lead's answer to the item round cap's question (`cap_answer`, pack sd:13825)."""
        rounds = self.fresh()["review_round"] or 0
        if not rounds:
            return self.cap_answer() is not None
        return self.ruling_due(rounds, max(self.item_rounds().values(), default=0))

    @staticmethod
    def ruling_due(rounds: int, top: int) -> bool:
        """Whether the fix after this run's blocking round `rounds` is the ruling round: the item's round
        `ITEM_ROUNDS`, its builder and lane rounds together (`top`, operator ruling, fleet sd:14514), or this
        run's round past `REVIEW_ROUNDS` when the item is under that cap (sd:10286)."""
        return top == ITEM_ROUNDS or top < ITEM_ROUNDS and rounds == REVIEW_ROUNDS + 1

    def file_past_cap(self, answer: dict, head: str) -> dict:
        """The review past the item's ruling round (`ITEM_ROUNDS`, operator ruling, fleet sd:14514), less each
        blocker on no data-loss or secret-leak path (`sd-review`'s `trigger`), filed as a follow-up item: the
        build ships without it. Any other still blocks, for the lead to rule (`capped_end`): `loss_or_leak`,
        `untrusted` (a trust boundary), a trigger missing or unknown, fail closed (sd:14520 review), and one whose
        own family or summary says it loses data or leaks a secret, whatever its trigger (`fileable`, sd:15852)."""
        kept = [row for row in answer["blockers"] if not fileable(row)]
        for index, row in enumerate(row for row in answer["blockers"] if row not in kept):
            self.once(f"past-cap:{head}:{index}", functools.partial(self.file_follow_up, row, head, past_cap=True))
        return dict(answer, status="blocking" if kept else "advisory", blockers=kept)

    def cap_unanswered(self) -> str:
        """Why this run, before its first review, may not build: the newest round-cap question an earlier run of
        this build asked is open with no standing ruling (a ruling taken back reopens it; round-cap review of
        build/sd-3759); "" otherwise. Built anyway, it ran no ruling round, around the cap. One resolved with no
        ruling holds nothing (operator ruling, pack sd:13655). One resolved by an answer that rules nothing, saved
        before the one form, is reopened here, so Decisions and `--answers` take a new one (lead review at
        bd0266331), unless a run already applied the rulings of that round: that answer was carried out."""
        from .needs_sweep import cap_waits, standing_ruling  # noqa: PLC0415 - needs_sweep imports the build family
        for row in self.db.execute("SELECT id, item, body, resolved_at FROM note WHERE item = ? AND kind = "
                                   "'question' AND body LIKE ? ORDER BY id DESC",
                                   (self.lead, f"Build run %: {CAP_ASKED}%")):
            asker = re.match(r"Build run ([0-9a-f]{32}): ", row["body"] or "")
            if asker is None or asker[1] == self.ident or not self.db.execute(
                    "SELECT 1 FROM runner_run WHERE id = ? AND build = ?", (asker[1], self.row["build"])).fetchone():
                continue
            if standing_ruling(self.db, row) is not None:
                return ""
            if row["resolved_at"] is not None:
                with transaction(self.db):  # read again with the write: a strict answer may have landed since
                    if self.rulings_applied() or not cap_waits(self.db, row["id"]):
                        return ""
                    reopen_note(self.db, row["id"])
            return (f"the lead's answer to round-cap question #{row['id']} does not stand"
                    f"{cap_waits(self.db, row['id'])}. Answer question #{row['id']} again, then Retry")
        return ""

    def cap_answer(self) -> dict | None:
        """The lead's standing answer to this build's newest round-cap question (`capped_end`, pack sd:13825),
        as `{"question", "id", "body"}`; None for no such question, one this run asked, or one still waiting.
        Only the newest counts: every blocking round past the cap asks again, so an older one is settled."""
        from .needs_sweep import standing_ruling  # noqa: PLC0415 - needs_sweep imports the build family
        for row in self.db.execute("SELECT id, item, body FROM note WHERE item = ? AND kind = 'question' "
                                   "AND body LIKE ? ORDER BY id DESC", (self.lead, f"Build run %: {CAP_ASKED}%")):
            asker = re.match(r"Build run ([0-9a-f]{32}): ", row["body"] or "")
            if asker is None or not self.db.execute("SELECT 1 FROM runner_run WHERE id = ? AND build = ?",
                                                    (asker[1], self.row["build"])).fetchone():
                continue  # another build's question: a hand split moved the item
            ruling = standing_ruling(self.db, row) if asker[1] != self.ident else None
            if ruling is None:
                return None
            answer = self.db.execute("SELECT id, body FROM note WHERE id = ?", (ruling,)).fetchone()
            return {"question": row["id"], "id": answer["id"], "body": answer["body"] or ""} if answer else None
        return None

    def cap_ruled(self, found: dict[int, tuple[str, str]]) -> tuple[dict[int, tuple[str, str]], str]:
        """The rulings file `found` as the lead's standing answer to this build's round-cap question
        (`cap_answer`) rules it, and why none applies, "" when each verb is the lead's.

        Each reason is the lead's own: the copy's was recorded as the lead's, so a builder that swapped two
        put each on the wrong blocker (lead review at f65bd958c, pack sd:13655)."""
        from .needs_sweep import cap_rulings  # noqa: PLC0415 - needs_sweep imports the build family
        cap = self.cap_answer()
        if cap is None:  # taken back since the round began: nothing the copy could stand on
            return {}, "have nothing to copy: the lead's answer no longer stands"
        asked = self.db.execute("SELECT body FROM note WHERE id = ?", (cap["question"],)).fetchone()
        # The one reading that made the answer stand (`cap_rulings`, pack sd:13655).
        lead = cap_rulings(asked["body"] if asked else "", cap["body"]) or {}
        differs = ", ".join(str(number) for number, (ruling, _reason) in sorted(found.items())
                            if number not in lead or lead[number][0] != ruling)
        if differs:
            return {}, f"rule blocker(s) {differs} differently from the lead's answer"
        return {number: (ruling, " ".join(lead[number][1].split()))
                for number, (ruling, _reason) in found.items()}, ""

    def review_plan(self, head: str) -> tuple[list[str], dict | None]:
        """This round's `sd-review` argv and the prior report it verifies, if any.

        Pack sd:9769: round 1 reviews the whole branch; a later one verifies the last round's findings over
        the lines changed since its head.
        """
        held = self.held
        if held is not None and held["name"] == "review":
            # A replay after the review wrote its report: that report sits at `head` and would read as a fix
            # with no commit. The held review's own arguments decide, so it answers from its record.
            prior = self.kept_prior() if "--verify-report" in held["argv"] else None
        elif held is not None and held["name"] == "checks":
            # A replay held at an unmanaged repo's checks: the review ran and its report sits at `head`. The
            # prior it verified decides, matched by the digest `sd-review` stamped on that report (sd:9769).
            prior = self.verified_prior()
        else:
            prior = self.prior_review(head)
        verify = ["--verify-report", str(self.out("prior")), "--base", prior["subject"]["head"]] if prior else []
        # The gate runs `make precheck` alone; the lane prepare runs the suites (sd:11147).
        return [*self.tools.review, "-C", str(self.work), "--scope", "branch", "--json", "--precheck-only",
                *(verify or self.stacked_base(head))], prior

    def stacked_base(self, head: str) -> list[str]:
        """A full review's `--base`: a stacked branch's own change, from its fork off the PR base (sd:14233)."""
        if not self.stacked():
            return []
        return ["--base", _read([*self.tools.git, "-C", str(self.work), "merge-base", self.base(), head],
                                env=self.env).strip()]

    def verified_digest(self, last: Path | None = None) -> str | None:
        """The digest of the prior report this round's review verified, from its own report; None if none."""
        try:
            answer = json.loads((last or self.out("review")).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        digest = answer.get("verification_report_digest") if isinstance(answer, dict) else None
        return digest if isinstance(digest, str) else None

    def verified_prior(self, last: Path | None = None, kept: Path | None = None) -> dict | None:
        """The kept prior report, when this round's review verified that very one; else None."""
        prior = self.kept_prior(kept)
        return prior if prior is not None and self.verified_digest(last) == hashlib.sha256(
            json.dumps(prior, sort_keys=True).encode()).hexdigest() else None

    def carried_from(self, row: dict) -> dict | None:
        """The blocker of the verified report that `sd-review` carried as `row`, by its id there (`prior_blocker`,
        `B1` the first); None for a fresh finding or an id that names none. A carried row's evidence is no match
        for the recorded one: the readers' follows it, and both are cut to fit (sd:16832). The reports are the run's,
        or those of the run it resumed (`review_files`); a Retry past the cap resumes none, so its row holds the blocker
        `blocked_round` kept (sd:16865). Its `original` is the identity that report keeps for it (sd:16867)."""
        if isinstance(was := row.get(CARRIED_ROW), dict):
            return was
        named = re.fullmatch(r"B([1-9][0-9]{0,5})", str(row.get("prior_blocker")))
        prior = (self.verified_prior(*self.review_files()) if named else None) or {}
        blockers, kept, at = open_blockers(prior), prior.get("originals"), int(named[1]) - 1 if named else 0
        if at >= len(blockers):
            return None
        return dict(blockers[at], original=kept[at]) if isinstance(kept, list) and len(kept) == len(blockers) else blockers[at]

    def finding_id(self, row: dict) -> str:
        """What makes blocker `row` the finding it is, whatever id a later report carries it by: the `original` kept
        with it, else its own record (`place`). A row carried before originals were kept adds the id it was
        carried by, as two blockers a carry cut alike are one record but for it (sd:16832, sd:16867)."""
        kept = row.get("original")
        return kept if isinstance(kept, str) else hashlib.sha256(
            json.dumps([self.place(row), row.get("prior_blocker")], default=str).encode()).hexdigest()

    def originals(self, blockers: list[dict], last: Path, mine: Path) -> list[str]:
        """The `finding_id` each of the `last` report's open `blockers` had when a review first found it, for the
        report kept of them (sd:16867). `sd-review` names a carried one by its place in the report it verified, which
        `mine` is until this step writes over it; a step run again finds these very blockers there, and their ids."""
        kept = self.kept_prior(mine) or {}
        if kept.get("originals") and open_blockers(kept) == blockers and self.verified_prior(last, mine) is None:
            return kept["originals"]
        return [self.finding_id(self.carried_from(row) or row) for row in blockers]

    def kept_prior(self, kept: Path | None = None) -> dict | None:
        """The prior report `prior_review` kept for this round's verification; None when it does not read."""
        try:
            answer = json.loads((kept or self.out("prior")).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return answer if isinstance(answer, dict) and isinstance((answer.get("subject") or {}).get("head"), str) else None

    def prior_review(self, head: str) -> dict | None:
        """The last round's review answer, kept as `prior`, when a fix round followed it; None for round 1.

        Its head must be an ancestor of `head`: the delta since it is what the next round reads (pack sd:9769).
        """
        if not (self.fresh()["review_round"] or 0):
            return None
        last, mine = self.review_files()
        kept = self.out("prior")
        carried: list[dict] | None = None  # the open blockers of a last report at `head`
        verified: Any = None  # the digest of the prior that report verified
        for path in (last, mine):
            try:
                text = path.read_text(encoding="utf-8")
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                return None  # a report that does not read proves nothing: review the branch in full
            if not text.strip():
                continue  # no last report: the kept one is the last round's
            # A last report that fails a check below falls through to None, never to the older kept report,
            # which omits that round's blockers (an amended fix, two JSON objects after a replay).
            try:
                answer = json.loads(text)
            except ValueError:
                if path == last:
                    return None
                continue
            reviewed = (answer.get("subject") or {}).get("head") if isinstance(answer, dict) else None
            if path == last and f"{SET_ASIDE}{reviewed}" in self.marks:
                continue  # that review ended in no round: the kept report is the last round's
            if reviewed == head:
                # A fix with no commit (a rebuttal): the older kept report verifies the same delta again, its
                # blockers replaced by the ones this round left open (sd:10902). Anything else reviews in full.
                # A round short of a reader, or one that covers no branch, cleared a blocker on part of the
                # answers: its verdicts replace nothing.
                if (path != last or not isinstance(answer, dict) or not isinstance(answer.get("findings"), list)
                        or not 1 <= int(answer.get("requested_reviews") or 0) <= int(answer.get("completed_reviews") or 0)
                        or answer.get("review_shortfall") or not answer.get("covers_from")):
                    return None
                # Each read at this head, with no pass number: `sd-review` walks a row's path from its own
                # `prior_review.head`, and reads a pass number against the older report's history.
                carried = [dict(row, prior_review={"head": head}) for row in open_blockers(answer)]
                verified = answer.get("verification_report_digest")
                continue
            # `sd-review` verifies only these statuses: a `skipped` round has no prior to verify (sd:2721).
            if (not isinstance(reviewed, str) or answer.get("scope") != "branch"
                    or answer.get("status") not in ("clean", "advisory", "blocking", "gate_failed")
                    or not isinstance(answer.get("findings"), list)
                    # A round short of a reader read part of the patch: its delta proves nothing (sd:9769).
                    or not 1 <= int(answer.get("requested_reviews") or 0) <= int(answer.get("completed_reviews") or 0)
                    or answer.get("review_shortfall")
                    # A round that covers no branch (patch-only, another binding): a delta since it leaves the
                    # earlier commits unreviewed (sd:9769).
                    or not answer.get("covers_from")):
                if path == last:
                    return None
                continue
            try:
                _read([*self.tools.git, "-C", str(self.work), "merge-base", "--is-ancestor", reviewed, head],
                      env=self.env)
            except Unread:
                if path == last:
                    return None
                continue
            if carried is not None:
                # One row for each open blocker, so one verdict id: the last round verified this report and
                # carried what it left open, so its blockers are the open ones, a cleared one among neither.
                # No row is matched across the two reports. Its digest names the report it verified; a kept
                # report that already holds exactly its blockers is a re-run of this step.
                held = open_blockers(answer)
                if held != carried and verified != hashlib.sha256(
                        json.dumps(answer, sort_keys=True).encode()).hexdigest():
                    return None  # it verified another prior, or none: review the branch in full
                rest = [row for row in answer["findings"] if row not in held]
                answer["findings"] = [*rest, *carried]
                if carried:
                    answer["status"] = "blocking"
            for row in answer["findings"]:  # `sd-review` refuses an absolute prior path, even inside the checkout
                if isinstance(row, dict) and isinstance(row.get("path"), str) and os.path.isabs(row["path"]):
                    row["path"] = self.locations({"path": row["path"]})[0][0]
            # Each instance's file too: `sd-review` attaches and checks every one (sd:9769).
            if not all(self.verifiable(path, head) for row in open_blockers(answer)
                       for path in (row["path"], *instance_files(row.get("instances")))):
                return None  # `sd-review` would refuse it as --verify-report: review the branch in full
            if path == last or carried is not None:  # else the kept report, which holds its own
                answer["originals"] = self.originals(open_blockers(answer), last, mine)
            encoded = json.dumps(answer)
            if len(encoded.encode("utf-8")) > PRIOR_REPORT_BYTES:
                return None  # `sd-review` refuses it before writing any JSON: review the branch in full
            part = kept.with_name(f".{kept.name}.part")  # whole or not at all: no other file holds the originals
            part.write_text(encoded, encoding="utf-8")
            os.replace(part, kept)
            return answer
        return None

    def set_aside(self, head: str, prior: dict | None) -> None:
        """Before a schema merge moves the branch off `head`: its finished review, settled to a pass, is no round,
        so its raw report, blocking still, is no prior of the merged head's review (`prior_review`). That review
        verifies `prior`, as this one did; with none, a kept report is an older round's and goes (sd:15203)."""
        if prior is None:
            self.out("prior").unlink(missing_ok=True)
        self.marks.add(f"{SET_ASIDE}{head}")

    def review_files(self) -> tuple[Path, Path]:
        """The last and kept review reports: this run's, or, when it holds neither, the latest earlier run's of
        its build that does. A usage-limit or loss resume is a new run that keeps the round, so its own
        names hold no review, and the next round would review the branch afresh (pack sd:10236). Only the runs
        it resumed: the walk stops at a fresh claim (`claimed`), whose earlier attempt's review covers another
        start (review of build/sd-1726). The files are read here, under the local root: the archive leaves them
        until every run of the build is released (`_released`), and while a rate_limited run is the last.
        So an earlier run that ended otherwise may have lost a report to the archive before this run claimed:
        its prior with no last report beside it, or no report at all, ends the walk with none (lane review of
        build/sd-1726): an older report omits the moved round's blockers."""
        rows = [(self.ident, self.row["start_step"], None), *((row[0], row[1], row[2]) for row in self.db.execute(
            "SELECT id, start_step, outcome FROM runner_run WHERE build = ? AND run < ? ORDER BY run DESC",
            (self.row["build"], self.row["run"])))]
        for ident, start, outcome in rows:
            pair = (self.logs / f"{ident}.review.out", self.logs / f"{ident}.prior.out")
            earlier = ident != self.ident
            if any(_has_text(path) for path in pair):
                if earlier and not os.path.lexists(pair[0]):
                    break  # its last report moved: the prior left beside it is an older round's
                return pair
            if start in ("claimed", None):  # a row with no start step reads as fresh: fail closed
                break
            if earlier and outcome not in build.QUEUED_AGAIN:
                break  # its reports may be in the archive: a run before it reviewed an older round
        return self.out("review"), self.out("prior")

    def verifiable(self, path: Any, head: str) -> bool:
        """Whether `sd-review --verify-report` takes a prior blocker at `path`: inside the checkout and a
        tracked regular file at `head`, or absent from it (pack sd:9769)."""
        if not isinstance(path, str) or os.path.isabs(path) or ".." in Path(path).parts:
            return False
        if not os.path.realpath(self.work / path).startswith(os.path.realpath(self.work) + os.sep):
            return False
        try:
            entry = _read([*self.tools.git, "-C", str(self.work), "ls-tree", "-z", head, "--", f":(literal){path}"],
                          env=self.env)
        except Unread:
            return False
        if entry:
            return entry.split()[:2] in (["100644", "blob"], ["100755", "blob"])
        return not (os.path.lexists(self.work / path))

    def locations(self, row: dict) -> list[tuple[str, int | None]]:
        """A finding's primary place and each `path:line` instance, paths relative to the worktree (sd:9769)."""
        places: list[tuple[Any, Any]] = [(row.get("path"), row.get("line"))]
        for entry in row.get("instances") or []:
            path, _, line = str(entry).rpartition(":")
            places.append((path, int(line)) if path and line.isascii() and line.isdigit() else (str(entry), None))
        root = os.path.realpath(self.work)
        found = []
        for path, line in places:
            path = str(path or "<unknown>")
            if os.path.isabs(path) and os.path.realpath(path).startswith(root + os.sep):
                path = os.path.relpath(os.path.realpath(path), root)
            found.append((os.path.normpath(path), line if isinstance(line, int) else None))
        return found

    def file_new_findings(self, answer: dict, prior: dict, head: str, *, rebut: bool = True,
                          split: tuple[list[dict], list[dict]] | None = None) -> dict:
        """File each blocker `deferred` names as a follow-up item; the rest still block (pack sd:9769). Each
        follow-up is one transaction under its own mark, so a lost answer stands for that one write only.

        A rebuttal for the lane is written only from a round that ends the review: one that still holds a
        blocker, or whose own checks failed (`rebut` False), is followed by a fix its deferral never judged."""
        new, blockers = split or self.deferred(answer, prior, head)
        rebut = rebut and not blockers
        for index, row in enumerate(new):
            self.once(f"followup:{head}:{index}", functools.partial(self.file_follow_up, row, head, rebut=rebut))
        return {"status": "blocking" if blockers else "advisory", "blockers": blockers}

    def deferred(self, answer: dict, prior: dict, head: str) -> tuple[list[dict], list[dict]]:
        """The blockers on code neither the last round's findings nor the delta since name, at any of its
        places, and the rest (pack sd:9769). A blocker with no file (`<review-response>`) or a delta git
        cannot read stays with the rest."""
        named = {path for row in prior["findings"] if isinstance(row, dict) for path, _ in self.locations(row)}
        changed = self.branch_delta(prior["subject"]["head"], head)
        if (not 1 <= int(prior.get("requested_reviews") or 0) <= int(prior.get("completed_reviews") or 0)
                or prior.get("review_shortfall") or not prior.get("covers_from")):
            # A last round short of a reader, or one that read patches only (no `covers_from`), proves no
            # finding absent: hold every blocker.
            changed = None
        self.judged = tuple(sorted(changed or ()))
        # ponytail: location, not causation: a defect a new caller causes in unchanged code is filed, not held,
        # unless the finding's own words name a changed file. Its `evidence` is among them: a blocker's repro
        # routes the failing input through the change (pack sd:9867), so a dropped check holds (sd:9900).
        # The identifiers of the functions the branch changes, read whole: a caller named by function (sd:9769).
        functions = self.branch_words(head) if changed is not None else None

        sources: dict[str, list[str] | None] = {}
        # A change to a function reached by no name (a registered handler, a `__getitem__`) reaches readers no
        # walk finds: every blocker holds (sd:10027).
        if functions is not None and changed and self.implicit_change(changed, head, sources):
            functions = None

        def held(row: dict) -> bool:
            # `<...>` names no file; an absolute or `..` path is outside the checkout no delta of it can clear.
            # A file the branch changes holds at every line: a cited line can be off by a few, and a change can
            # break unchanged code in a file it touches.
            if changed is None or functions is None or any(path.startswith(("<", "/", "../")) or path == ".." or path in named
                                      or path in changed for path, _line in self.locations(row)):
                return True
            # A finding cited at unchanged code that names a changed file (a new caller) is the branch's own.
            # Each path-like word, as `./x`, `a/../x` or an absolute path spells it: whole names, not substrings.
            words = finding_words(row)
            if names_in(words, changed):
                return True
            # A function or method the change touches, as `name(`, `a_b`, `camelCase` or `` `x.name` ``.
            # Or a plain word that is the name of a function the change defines (`export`).
            if callable_words(words) & functions[0] or set(re.findall(r"[A-Za-z_]\w*", words)) & functions[1]:
                return True
            # A place inside a function the changed code calls, directly or through unchanged ones: a changed
            # caller can break an unchanged callee (a crash on an empty value) whatever the finding's words
            # name, so its path defers nothing.
            # Or a place whose function calls a changed one, directly or through unchanged ones: a fix that makes
            # `lookup()` return None breaks the unchanged consumer at `lookup().name`.
            # Or a place reached by no name: under a registering decorator, a dunder, or a reader of a quoted key
            # the changed code also spells (sd:10027).
            if any(self.implicit_place(path, line, head, sources, functions[0])
                   or self.called_from(path, line, head, sources, functions[0])
                   or self.calls_into(path, line, head, sources, functions[1]) for path, line in self.locations(row)):
                return True
            return False
        new = [row for row in answer["blockers"] if not held(row)]
        return new, [row for row in answer["blockers"] if row not in new]

    def implicit_place(self, path: str, line: int | None, head: str, sources: dict[str, list[str] | None],
                       words: set[str]) -> bool:
        """Whether the code at `path:line` is reached by no name (`implicit`, any dunder), or its scope quotes a
        literal the changed code quotes too; an answer git cannot give counts as reached (sd:10027)."""
        if (found := self.scope(path, line, head, sources)) is None:
            return True
        lines = sources.get(path) or []
        at = definition(lines, line) if line is not None else None
        return bool(at and implicit(lines, at[0])) or bool(literals("\n".join(found[1])) & words)

    def implicit_change(self, changed: dict[str, set[int]], head: str,
                        sources: dict[str, list[str] | None]) -> bool:
        """Whether a line the branch changes sits in a definition reached by no name, a dunder outside
        `NAMED_DUNDERS` or a registered function; a path with no lines reads whole, one git cannot read
        counts (sd:10027)."""
        for path, numbers in changed.items():
            if (found := self.scope(path, None, head, sources)) is None:
                return True
            lines = found[1]
            starts = ({at[0] for number in numbers if (at := definition(lines, number))} if numbers
                      else {index for index, text in enumerate(lines) if defined_names(text)})
            if any(implicit(lines, start, named=NAMED_DUNDERS) for start in starts):
                return True
        return False

    def called_from(self, path: str, line: int | None, head: str, sources: dict[str, list[str] | None],
                    words: set[str]) -> bool:
        """Whether the function around `path:line` is one the changed code's `words` name, or calls one of
        them through `CALL_DEPTH` unchanged callers at `head`; an answer git cannot give, or a search past
        its bounds, counts as called (pack sd:9769)."""
        frontier, seen = self.enclosing(path, line, head, sources), set[str]()
        for _depth in range(CALL_DEPTH):
            if frontier is None or frontier & words:
                return True
            frontier -= seen
            if not frontier:
                return False
            seen |= frontier
            callers: set[str] = set()
            for name in sorted(frontier):
                hits = self.naming(name, head)
                if hits is None:
                    return True
                for place, number, text in hits:
                    if (found := self.scope(place, number, head, sources)) is None:
                        return True
                    # Outside every function a reference passes on what its statement binds: users of
                    # `HANDLERS = {"a": handler_a}` reach `handler_a` (a missed edge would defer).
                    names = found[0] or {bound for row in found[1][:1] for bound in bound_names(row)}
                    # A line that binds `name` to another (`parse as decode`): callers of the alias call it too.
                    callers |= names | {alias for bound, alias in aliases(text) if bound == name}
            frontier = callers
        return True

    def calls_into(self, path: str, line: int | None, head: str, sources: dict[str, list[str] | None],
                   defined: set[str]) -> bool:
        """Whether the function around `path:line` names one the change `defined`, or reaches one through
        `CALL_DEPTH` unchanged definitions of the names it uses at `head`; an answer git cannot give, or a
        search past its bounds, counts as reaching (pack sd:9769).

        Every name counts, not only `name(`: a function passed as a value (`apply(rows, handler)`), named in
        a string (`getattr(mod, "handler")`) or held in a table is an edge too. A missed edge would defer.
        ponytail: prose and keywords count as names, so this holds more, never fewer."""
        places: list[tuple[str, int | None]] = [(path, line)]
        seen: set[str] = set()
        for _depth in range(CALL_DEPTH):
            called: set[str] = set()
            for place, number in places:
                if (found := self.scope(place, number, head, sources)) is None:
                    return True
                calls = set(re.findall(r"[A-Za-z_]\w*", "\n".join(found[1])))
                # A call through an alias the file binds (`decode()` after `parse as decode`) calls the name too.
                called |= calls | {name for text in sources.get(place) or [] for name, alias in aliases(text)
                                   if alias in calls}
            if called & defined:
                return True
            called -= seen
            if not called:
                return False
            seen |= called
            if len(seen) > CALL_HITS:
                return True
            places = []
            for name in sorted(called):
                hits = self.definitions(name, head)
                if hits is None:
                    return True
                # A definition, or a build that binds the name (`HANDLERS = {"a": handler_a}`).
                places += [(place, number) for place, number, text in hits
                           if name in defined_names(text) | bound_names(text)]
        return True

    def definitions(self, name: str, head: str) -> list[tuple[str, int, str]] | None:
        """`naming`, for the lines that may define `name` only: a keyword form, a `name(...) {` method, an
        build or a statement that mutates it, so a common name (`self`) is not a search past its bounds (pack sd:9769)."""
        return self.naming(name, head, [
            rf"(def|function|func|fn|class|sub|proc|struct|interface|type|module|trait|enum)[[:space:]]+\*?[[:space:]]*{name}([^[:alnum:]_]|$)",
            rf"(^|[^[:alnum:]_.]){name}[[:space:]]*\([^()]*\)[[:space:]]*\{{",
            rf"(^|[^[:alnum:]_.]){name}[[:space:]]*([,:][^=]*)?=([^=]|$)",
            rf"^[[:space:]]*{name}[[:space:]]*[.[]"])

    def naming(self, name: str, head: str, patterns: list[str] | None = None) -> list[tuple[str, int, str]] | None:
        """Each `(path, line, text)` at `head` that names `name` as a whole word, or matches one of the
        extended `patterns`; None when git cannot say or past `CALL_HITS` lines (pack sd:9769)."""
        search = ["-E", *(part for pattern in patterns for part in ("-e", pattern))] if patterns else ["-w", "-e", name]
        try:  # `head:path\0line\0text` per line
            hits = _grep([*self.tools.git, "-C", str(self.work), "grep", "-n", "-z", "-I", *search, head, "--"],
                         env=self.env).split("\n")
        except Unread:
            return None
        if len(hits) > CALL_HITS + 1:
            return None
        found = []
        for hit in filter(None, hits):  # `split`, not `splitlines`: a form feed is no line end
            place, number, text = (hit.split("\0", 2) + ["", ""])[:3]
            if not place.startswith(f"{head}:") or not number.isascii() or not number.isdigit():
                return None
            found.append((place[len(head) + 1:], int(number), text))
        return found

    def enclosing(self, path: str, line: int | None, head: str,
                  sources: dict[str, list[str] | None]) -> set[str] | None:
        """The names the function around `path:line` at `head` defines, or every name the file defines when the
        place has no line; none for a file `head` does not hold; None when git cannot say (lead ruling on pack
        sd:9769)."""
        found = self.scope(path, line, head, sources)
        return None if found is None else found[0]

    def scope(self, path: str, line: int | None, head: str,
              sources: dict[str, list[str] | None]) -> tuple[set[str], list[str]] | None:
        """`enclosing`'s names and the lines of that function: from its definition to the next line indented no
        deeper, the first that holds the cited line; the whole file for a place with no line, and the cited
        line's whole statement outside every function."""
        if path not in sources:
            try:
                sources[path] = _read([*self.tools.git, "-C", str(self.work), "show", f"{head}:{path}"],
                                      env=self.env).splitlines()
            except Unread:
                try:  # absent at `head` reads as no callee; any other failure is unknown, so the blocker holds
                    absent = not _read([*self.tools.git, "-C", str(self.work), "ls-tree", "-z", head, "--",
                                        f":(literal){path}"], env=self.env)
                except Unread:
                    absent = False
                sources[path] = [] if absent else None
        if (lines := sources[path]) is None:
            return None
        if line is None:
            return {name for text in lines for name in defined_names(text)}, lines
        if (found := definition(lines, line)) is not None:
            return defined_names(lines[found[0]]), lines[found[0]:found[1]]
        return set(), statement(lines, max(line - 1, 0))

    def branch_words(self, head: str) -> tuple[set[str], set[str]] | None:
        """`function_words` of the branch from its fork: its identifiers and defined names; None when unread
        or when the branch changes code outside any function (every blocker holds)."""
        try:
            fork = _read([*self.tools.git, "-C", str(self.work), "merge-base", self.base(), head], env=self.env).strip()
        except Unread:
            return None
        return function_words(self.tools.git, str(self.work), fork, head, env=self.env) if fork else None

    def branch_delta(self, since: str, head: str) -> dict[str, set[int]] | None:
        """The lines the fix changed since `since` together with every line the branch changes from its fork:
        a blocker on either is the change's own, whichever round introduced it (pack sd:9769). The fix is
        measured from `since` with the fork merged in, so a line a merge of the base brought is not the fix's
        (sd:16471); a conflict keeps the branch's side there, so dropping it is. A file whose edit main made too
        is in neither, and is the branch's, whole (`matched`, sd:16566). None when a delta, the fork, a merge or
        the branch's commits do not read; a path either marks whole stays whole."""
        try:
            fork = _read([*self.tools.git, "-C", str(self.work), "merge-base", self.base(), head], env=self.env).strip()
            tree = [*self.tools.git, "-C", str(self.work), "merge-tree", "--write-tree", "--no-messages"]
            try:
                merged = _read([*tree, "-X", "ours", since, fork], env=self.env).strip()
            except Unread:  # git before 2.43 has no `-X` here, and a clean merge needs none (sd:16585)
                merged = _read([*tree, since, fork], env=self.env).strip()
            deltas = [changed_lines(self.tools.git, str(self.work), base, head, env=self.env) for base in (merged, fork)]
            if not fork or any(delta is None for delta in deltas):
                return None
            fix, branch = deltas[0] or {}, deltas[1] or {}
            matched = self.matched(fork, head, fix.keys() | branch.keys())
        except Unread:
            return None
        return {path: set() if (path in fix and not fix[path]) or (path in branch and not branch[path])
                else fix.get(path, set()) | branch.get(path, set()) for path in fix.keys() | branch.keys() | matched}

    def matched(self, fork: str, head: str, known: Collection[str]) -> set[str]:
        """The paths past `known` where `head` still holds an edit of the branch's own that no diff shows, as
        main made it too (sd:16566). The branch's commits fall into runs, one for each commit of main they
        stand on; a run's edit is its last commit against that one, so an edit undone is none. An edit lives
        on where taking it back out changes each later run's last commit, `head` among them, hunk by hunk: one
        the branch dropped for main's conflicts there, stays as it is (`-X ours`), and is main's. Where one
        side has no file git keeps the other's (exit 1): a file main deleted counts. A merge git cannot make
        proves no drop, so the run's paths count.
        ponytail: an own line that touches a dropped one is one hunk with it, and goes with it; so do the lines
        of a file the branch added that main's file of that name shares, unless the two are one."""
        def names(*args: str) -> set[str]:
            return set(filter(None, _read([*self.tools.git, "-C", str(self.work), "diff-tree", "-r", "--name-only", "-z",
                                           "--no-renames", *args], env=self.env).split("\0")))
        runs: dict[str, str] = {}  # the commit of main a run stands on, and the run's last commit: newest first
        for commit in _read([*self.tools.git, "-C", str(self.work), "rev-list", "--topo-order", head, f"^{fork}"],
                            env=self.env).split():
            runs.setdefault(_read([*self.tools.git, "-C", str(self.work), "merge-base", commit, fork], env=self.env).strip(),
                            commit)
        found, later = set[str](), list[str]()
        for base, last in runs.items():
            paths = names(base, last) - set(known)
            for state in later if paths else ():
                try:
                    paths &= names(_read([*self.tools.git, "-C", str(self.work), "merge-tree", "--write-tree",
                                          "--no-messages", "-X", "ours", "-X", "no-renames", f"--merge-base={last}",
                                          state, base], env=self.env, ok=(0, 1)).split("\n", 1)[0], state)
                except Unread:
                    pass
            found |= paths
            later.append(last)
        return found

    def file_follow_up(self, row: dict, head: str, *, rebut: bool = True, past_cap: bool = False) -> None:
        """One deferred blocker as a follow-up item, its note and its rebuttal, in one transaction (pack sd:9769).

        The lane reviews the branch again; the rebuttal, in the record `sd-review` reads for this branch
        (pack sd:9270), holds back the same finding there and tells its readers where it went. `past_cap`: one
        `file_past_cap` filed, ruled as a ruling round's FILE is, so its cited repeat is held back too."""
        why = (f"it is past the item's {ITEM_ROUNDS} blocking review rounds and on no data-loss or secret-leak "
               f"path (operator ruling, fleet sd:14514)" if past_cap else
               "it is on code the build's fix did not change (pack sd:9769)")
        repository = self.github()
        said = (f"Build run {self.ident} round {self.fresh()['review_round'] or 0} "
                f"filed this blocker, not fixed: {why}: {self.summary([row], None)}")
        with transaction(self.db):
            # The review after a schema merge may repeat what the one it set aside filed: one item (sd:15203).
            again = self.db.execute("SELECT item FROM note WHERE kind = 'comment' AND body = ?", (said,)).fetchone(
                ) if any(mark.startswith(SET_ASIDE) for mark in self.marks) else None
            filed = again["item"] if again else self.filed_as(row)
            if not self.db.execute("SELECT 1 FROM note WHERE item = ? AND kind = 'comment' AND body = ?",
                                   (filed, said)).fetchone():  # else a replay wrote it
                add_note(self.db, filed, "comment", said)
            if repository and rebut:  # no GitHub origin: `sd-review` reads no rebuttal there either
                # Every instance too: the lane drops the rebuttal once any file the finding names changes.
                # And each file the branch changes: a lane gate fix to its own caller lapses it (sd:9769).
                raw = {"path": self.locations(row)[0][0], "summary": row.get("summary"), "line": row.get("line"),
                       "instances": [str(entry) for entry in row.get("instances") or []] + list(self.judged),
                       **({"evidence": row.get("evidence")} if past_cap else {})}
                record_state(self.db, "checkpoint", key=f"ship-adjudication:build-run:{self.ident}:{filed}", body={
                    "decision": "accepted", "proposal": {
                        "bindings": {"repository": repository, "branch": self.row["branch"], "head": head},
                        "findings": [{"raw_finding": raw, "response_disposition": "rebutted",
                                      **({"ruled": True} if past_cap else {}),
                                      "reason": f"filed as follow-up sd:{filed}: {why}"}]}})

    def filed_as(self, row: dict, cited: int | None = None) -> int:
        """The item blocker `row` is filed as, in the caller's transaction: `cited`, else the open one a run of
        this build filed the same finding as, else a new one (sd:16832). An item the build delivers is none: the
        blocker would close with it. The same finding is the same `finding_id`: a carried row is the blocker a review
        first found, however many rounds carried it, and a full review's repeat of that one is it too (sd:16867)."""
        key = f"{FILED}{self.row['build']}:"
        known: list[tuple[int, str]] = []
        for item, body in self.db.execute(
                "SELECT item.id, state.body FROM state JOIN item ON item.id = CAST(substr(state.key, ?) AS INTEGER) "
                "WHERE state.kind = 'checkpoint' AND substr(state.key, 1, ?) = ? AND item.status != 'done' "
                "ORDER BY state.id DESC", (len(key) + 1, len(key), key)).fetchall():
            try:
                old = json.loads(body)
            except (TypeError, ValueError, RecursionError):
                continue  # no record of a finding: its repeat files an item of its own
            if isinstance(old, dict) and item not in {self.lead, *self.others}:
                known.append((item, self.finding_id(old)))
        found = self.finding_id(self.carried_from(row) or row)
        filed = cited or next((item for item, one in known if one == found), None) or follow_up_item(
            self.db, self.row["repo"], self.row["branch"], row)
        if (filed, found) not in known:
            record_state(self.db, "checkpoint", key=f"{key}{filed}", body=dict(row, original=found))
        return filed

    def github(self) -> str:
        """The repository's GitHub `owner/name`, lowercased, as a rebuttal binds it; "" with no GitHub origin."""
        remote = self.db.execute(f"SELECT remote FROM repo WHERE path IN ({paths.placeholders(paths.keys(self.row['repo']))})",
                                 paths.keys(self.row["repo"])).fetchone()
        return build.github_repository(remote["remote"] if remote else None).lower()

    def numbered(self, blockers: list[dict]) -> str:
        """The blockers as the ruling round names them: `N. path:line summary`, N from 1 (sd:10286)."""
        def evidence(row: dict) -> str:
            # The failing input the builder rules on, as a JSON string: one line, its own whitespace kept
            # (class pass on sd:10286); a cut one says so, never a shorter input passed off as the whole.
            text = row["evidence"] if isinstance(row.get("evidence"), str) else ""
            if not text.strip():
                return ""
            cut = f", its first {EVIDENCE_MAX} of {len(text)} characters" if len(text) > EVIDENCE_MAX else ""
            return f" (evidence, a JSON string{cut}: {json.dumps(text[:EVIDENCE_MAX], ensure_ascii=False)})"
        return "\n".join(f"{at}. {self.summary([row], None)[2:]}{evidence(row)}" for at, row in enumerate(blockers, 1))

    def read_rulings(self, count: int, capped: bool = False) -> tuple[dict[int, tuple[str, str]], str]:
        """The rulings file as {blocker number: (ruling, reason)} and what did not read, "" for nothing.

        External input: a row counts only as an object with an int `blocker` in 1..count, a known `ruling` and a
        `reason` that is text; the reason is folded to one line, and `rule` cuts it once it read its cite. Two rulings for one blocker rule
        neither: no order says which the builder meant. `capped`: the round copies a round-cap answer, which
        has no `ask` (round 2 of pack sd:13825), so an `ask` row does not read; its reasons are the answer's
        (`cap_ruled`), so a row needs none."""
        try:
            rows = json.loads(self.rulings.read_text(encoding="utf-8"))
        except OSError:
            return {}, "no rulings file"
        except (ValueError, RecursionError):
            return {}, "the rulings file is not JSON"
        if not isinstance(rows, list):
            return {}, "the rulings file is not a JSON list"
        found: dict[int, tuple[str, str]] = {}
        twice, bad = set[int](), 0
        for row in rows:
            number, ruling, reason = (row.get(key) for key in ("blocker", "ruling", "reason")) if isinstance(
                row, dict) else (None, None, None)
            reason = " ".join(reason.split()) if isinstance(reason, str) else ""
            if (type(number) is not int or not 1 <= number <= count or ruling not in RULINGS
                    or (ruling == "ask" if capped else not reason)):
                bad += 1
            elif number in found or number in twice:
                twice.add(number)
                found.pop(number, None)
            else:
                found[number] = (ruling, reason)
        unruled = [str(at) for at in range(1, count + 1) if at not in found]
        return found, "; ".join(filter(None, (
            f"{bad} row(s) did not read" if bad else "",
            f"no single ruling for blocker(s) {', '.join(unruled)}" if unruled else "")))

    def ruled(self, head: str) -> dict | None:
        """Apply the ruling round's rulings at `head`, once, before the review after it (sd:10286); the blocked
        end when one is the operator's, else None.

        The supervisor writes what the builder cannot: the builder's review is no ship review `sd-ship
        adjudicate` reads, and no blocker names a bundle member. So each ruling is a note on the lead;
        a reject or file is a rebuttal in the record `sd-review` reads for this branch, bound to `head`, the
        head after the round's last commit; a file is an item too. An `ask` ends the run with the question on
        every member, so none is delivered around it. No file, a blocker with no ruling that reads, or round
        blockers that do not read apply nothing and end the run blocked before the review: that review may
        omit an unruled blocker, and the lane reuses its pass (sd:10914, sd:10919). The applied mark is
        written only past that check, so no caller reads a partial round as applied.
        A blocker that is no review finding (an enqueue check, a failed gate: line "-") takes no rebuttal: no
        review reads one for it."""
        if not self.rulings.exists():
            # Applied at this round head already (a later walk, a retry that kept the count): review as usual.
            # Else the ruling round wrote none: its blockers stand unruled, and a review that omits them must
            # not deliver around them (sd:10913).
            if self.rulings_applied():
                return None
            return self.finish("blocked", f"the ruling round wrote no rulings file at {head[:12]}, so its "
                                          f"blockers stand unruled: {' '.join(self.summary(self.round_blockers()).split())}")
        blockers = self.round_blockers()
        # A round-cap answer rules every blocker (round 2 of pack sd:13825): an `ask` there is no copy of it.
        capped = (self.fresh()["review_round"] or 0) == 0
        found, unread = self.read_rulings(len(blockers), capped)
        if not blockers:  # a ruling round follows a blocking round: none that read is a round file lost
            unread = "the round's blockers did not read"
        if unread:
            # Fail closed (sd:10914): apply no ruling and write no mark, so a later walk reads the same file and
            # ends the same way; the review after it may omit the unruled blocker and the lane reuses its pass.
            # The blocked end notes the lead with this detail.
            return self.finish("blocked", f"the ruling round's rulings at {head[:12]} do not rule every blocker "
                                          f"({unread}), so none is applied: "
                                          f"{' '.join(self.summary(blockers).split()) if blockers else 'no blocker read'}")
        differs = ""
        if capped:
            # The builder copies the lead's answer; a copy that rules a blocker another way is no copy (pack
            # sd:13858). Fail closed as above: nothing applied, no mark written. From here on `found` holds the
            # lead's reasons: the note, the filed item and the rebuttal read no other.
            found, differs = self.cap_ruled(found)
        if differs:
            return self.finish("blocked", f"the ruling round's rulings at {head[:12]} {differs}, so none is applied: "
                                          f"{' '.join(self.summary(blockers).split())}")
        repository = self.github()
        delta = self.branch_delta(head, head) if found else {}
        changed = None if delta is None else delta.keys()
        # What the round's own commits changed since the head its rulings judged; None when it does not read.
        reviewed = self.round_head() if found else None
        moved = changed_lines(self.tools.git, str(self.work), reviewed, head, env=self.env) if reviewed else None
        # The names the round's commits use and define, for a finding that names a changed caller by
        # function, or that names nothing the round changed and is reached all the same (`reaches`).
        words = (round_words(self.tools.git, str(self.work), reviewed, head, env=self.env)
                 if reviewed and moved is not None else None)
        data = self.runtime_data() if found else []
        if data is None:  # a declaration that does not read: every path the round changed may be one (fail closed)
            data = ["**"]
        for number, (ruling, reason) in sorted(found.items()):
            row = blockers[number - 1]
            reached = (self.reaches(row, words, head) + unwalked(self.work, moved or {}, data=data)
                       if ruling in ("reject", "file") and ruleable(row) and words is not None else [])
            self.once(f"ruling:{head}:{number}", functools.partial(
                self.rule, number, row, ruling, reason, head, repository, changed,
                None if moved is None else moved.keys(), None if words is None else words[1], reached))
        asked = [(blockers[number - 1], reason[:REASON_MAX]) for number, (ruling, reason) in sorted(found.items()) if ruling == "ask"]
        if asked:
            # Kept beside the body until the run ends: a replay of this end reads the same rulings.
            # One line: a summary's own newline or `Option:` line must not reshape the question.
            text = " ".join("; ".join(f"{self.summary([row])} ({reason})" for row, reason in asked).split())
            return self.finish(
                "blocked", f"the ruling round left {len(asked)} blocker(s) to the operator: {text}",
                question=(f"Build run {self.ident} cannot rule on: {text}"[:build.FINDING_MAX - 80]
                          + "\nOption: Fix it in this build (Recommended)\nOption: Reject it and deliver"))
        # Applied: a later walk of this run, or a retry that keeps the count, must not apply them to another head.
        # Bound to the blocking round itself (its `ROUND_HEAD` record), not its commit: a later round at the
        # same commit is another round, whose rulings are its own (review of sd:10913).
        self.once(f"rulings-applied:{head}", lambda: record_state(
            self.db, "checkpoint", key=f"{RULINGS_APPLIED}{self.row['build']}", body=self.round_mark()))
        self.rulings.unlink(missing_ok=True)
        return None

    def ruled_unchanged(self, head: str) -> bool:
        """Whether `ruled` applied a REJECT or FILE ruling at `head` for every blocker of the last blocking round,
        `head` is that round's own head (no commit since, sd:14779), and each blocker of the lead's blocking
        review of `head` is one of them, so prepare reads that review as ruled (`sd_ship_review.build_ruled`);
        else False, and the review runs. A FIX, an `ask`, a lapsed ruling or a gate line writes no `RULED` record.
        `sd-review` records only a whole review that covers the branch, so a patch-only or short one, which
        proves no rest of the tree clean, leaves no record here and reviews again (review of build 4397).
        Bound to the round's own report (`review_files`): whole, covering the branch, its blockers the round's,
        and the record's blockers exactly those. An older review of `head`, recorded with fewer, is no record
        of the round (lane review of build 4413). A report that does not read reviews again (fail closed)."""
        blockers = self.round_blockers()
        if not blockers or head != self.round_head():
            return False
        places = sorted(self.place(row) for row in blockers)
        report = self.review_answer(self.review_files()[0], head)
        if not report or report["status"] != "blocking" or not (report["complete"] and report["covers"]) \
                or sorted(self.place(row) for row in report["blockers"]) != places:
            return False
        key = f"{RULED}{self.ident}:{head}:"
        ruled: dict[str, Any] = {}
        for name, body in self.db.execute("SELECT key, body FROM state WHERE kind = 'checkpoint' "
                                          "AND substr(key, 1, ?) = ?", (len(key), key)):
            try:
                ruled[name[len(key):]] = json.loads(body)
            except (TypeError, ValueError, RecursionError):
                return False
        if set(ruled) != {str(number) for number in range(1, len(blockers) + 1)}:
            return False
        repository, branch = self.github(), self.row["branch"]
        found = self.db.execute("SELECT body FROM state WHERE id = (SELECT MAX(id) FROM state WHERE kind = "
                                "'checkpoint' AND key = ?)", (f"review:v1:{repository}:{branch}",)).fetchone()
        try:
            record = json.loads(found[0]) if found and repository else None
        except (TypeError, ValueError, RecursionError):
            return False
        if not isinstance(record, dict) or [record.get(name) for name in ("repository", "branch", "head", "status")] \
                != [repository, branch, head, "blocking"] or not isinstance(record.get("findings"), list) \
                or not record.get("base"):
            return False
        recorded = [row for row in record["findings"] if isinstance(row, dict) and row.get("disposition") == "blocking"]
        return sorted(self.place(row) for row in recorded) == places == sorted(
            self.place(row) for row in ruled.values() if isinstance(row, dict))

    def rulings_applied(self) -> bool:
        """Whether `ruled` applied rulings for the blockers of the last blocking round (`round_mark`), in this
        run or one before it on the build; False when that round does not read (fail closed)."""
        mark = self.round_mark()
        if mark is None:
            return False
        for (body,) in self.db.execute("SELECT body FROM state WHERE kind = 'checkpoint' AND key = ?",
                                       (f"{RULINGS_APPLIED}{self.row['build']}",)):
            try:
                if json.loads(body) == mark:
                    return True
            except (TypeError, ValueError):
                continue
        return False

    def runtime_data(self) -> list[str] | None:
        """The repository's declared runtime-data globs (policy `runtime_data`, sd:10906); [] for none, None
        for a declaration that does not read or a value that is no list of globs."""
        try:  # the row's policy over its owner's preset (sd:12018)
            globs = repos.policy(self.db, self.row["repo"]).get("runtime_data", [])
        except (SdDbError, sqlite3.Error):
            return None
        if not isinstance(globs, list) or not all(isinstance(text, str) and text.strip() for text in globs):
            return None
        return globs

    def reaches(self, row: dict, words: tuple[set[str], set[str]] | None, head: str) -> list[str]:
        """How a ruling round's own changes (`round_words`) reach a blocker that names none of them, at each
        of its places (class pass on sd:10286): a changed function calls the function around the place,
        directly or through unchanged callers (`called_from`), or that function uses a name the round
        defines, directly or through unchanged callees (`calls_into`). A ruling judged the code without that
        change, so `rule` does not apply it. A delta, or a place, git cannot read reaches, fail closed."""
        if words is None:
            return ["code that did not read"]
        sources: dict[str, list[str] | None] = {}
        found = []
        for path, line in self.locations(row):
            at = f"{path}:{line}" if line else path
            if self.called_from(path, line, head, sources, words[0]):
                found.append(f"a caller of {at}")
            elif self.calls_into(path, line, head, sources, words[1]):
                found.append(f"a name {at} uses")
        return found

    def round_mark(self) -> dict | None:
        """The last blocking round as one record names it: its `ROUND_HEAD` row and head; None when it does not
        read. Two rounds at one commit are two marks (review of sd:10913)."""
        found = self.db.execute("SELECT id FROM state WHERE kind = 'checkpoint' AND key = ? ORDER BY id DESC "
                                "LIMIT 1", (f"{ROUND_HEAD}{self.row['build']}",)).fetchone()
        head = self.round_head()
        return None if found is None or head is None else {"round": found[0], "head": head}

    def round_head(self) -> str | None:
        """The head the last blocking round, whose blockers the ruling round ruled, read, as `blocked_round`
        kept it for the build, whichever run of it found them; None when it does not read."""
        found = self.db.execute("SELECT body FROM state WHERE kind = 'checkpoint' AND key = ? ORDER BY id DESC "
                                "LIMIT 1", (f"{ROUND_HEAD}{self.row['build']}",)).fetchone()
        try:
            head = json.loads(found[0]) if found else None
        except (TypeError, ValueError):
            return None
        return head if isinstance(head, str) and re.fullmatch(r"[0-9a-f]{40,64}", head) else None

    def place(self, row: dict) -> str:
        """A blocker as a ruling clears its repeat: the claim itself, no folded copy (class pass on sd:10286).
        Its file, as the worktree spells it, and its line, words, class, instances and evidence as recorded,
        types included: a finding that differs in any is another claim and blocks, fail closed."""
        return json.dumps([self.locations(row)[0][0], *(row.get(key) for key in (
            "line", "summary", "family", "instances", "evidence"))], sort_keys=True, default=str)

    def settled(self, answer: dict, head: str) -> dict:
        """The review after the ruling round, less each blocker that repeats one ruled REJECT or FILE at `head`
        (lead ruling on sd:10286): a repeat that cites evidence blocks past its rebuttal in `sd-review`, so the
        ruling clears it here. A repeat is the same file and summary at any line: the round's fixes move lines.
        The ruled blockers come from the checkpoints `rule` wrote with each ruling note, never the round's
        file: a replay after the review rewrote it would shift a number onto another blocker. A repeat is the
        same record (`place`): the same words at another line, or other words, instances or evidence at the
        same line, are another claim, and a fix that moved the line parks the run, fail closed. A FIX ruling,
        an unruled blocker or a new one still blocks."""
        key = f"{RULED}{self.ident}:{head}:"
        ruled: set[str] = set()
        twins: dict[str, set[str]] = {}
        for (body,) in self.db.execute("SELECT body FROM state WHERE kind = 'checkpoint' AND substr(key, 1, ?) = ?",
                                       (len(key), key)):
            try:
                row = json.loads(body)
            except (TypeError, ValueError):
                continue
            if isinstance(row, dict) and ruleable(row):
                ruled.add(self.place(row))
                said = " ".join(str(row.get("summary") or "").split()).casefold()
                twins.setdefault(said, set()).add(self.place(row))
        # The lane holds back only the newest record with a ruling's folded words at any place it shares
        # (`recorded_at`), its instances among them, so two rulings with those words clear neither repeat
        # here: the run parks, fail closed (night triage).
        ruled -= {place for places in twins.values() if len(places) > 1 for place in places}
        left = [row for row in answer["blockers"] if self.place(row) not in ruled]
        if len(left) == len(answer["blockers"]):
            return answer
        cleared = [row for row in answer["blockers"] if row not in left]
        self.once(f"settled:{head}", lambda: self.note(
            self.lead, f"Build run {self.ident}: the review at {head[:12]} repeated {len(cleared)} blocker(s) "
                       f"the ruling round rejected or filed, cleared by its ruling: {self.summary(cleared)}"))
        return dict(answer, blockers=left) if left else dict(answer, status="advisory", blockers=[])

    def rule(self, number: int, row: dict, ruling: str, reason: str, head: str, repository: str,
             changed: Collection[str] | None = (), moved: Collection[str] | None = (),
             functions: Collection[str] | None = (), reached: Collection[str] = ()) -> None:
        """One ruling's writes in one transaction: the ruling note, a filed item, the rebuttal (sd:10286).

        A reject or file judged the code at the reviewed head. `moved` is what the round's own commits changed
        since: one that changed a file the blocker names can make it reachable, so that ruling is noted and
        not applied (no clearing, no rebuttal), as when `moved` does not read (None): the review finds the
        blocker again and the run parks, fail closed (class pass 3). A lapsed FILE ruling still files its
        item: a review that omits the blocker delivers the build, and the defect must not be lost.

        The note's opening names the run, the blocker's number and the head: a supervisor that walks this step
        again without its marks (a crash before the rulings file went) finds it and writes nothing twice."""
        said = " ".join(self.summary([row]).split())
        finding = row.get("line") != "-"
        # A file the finding or its evidence names: a fixed caller its repro runs through (lead ruling).
        # Or a function the round changed that its words name as code (`forward()`): a fixed caller by name.
        touched = (sorted({path for path, _ in self.locations(row)} & set(moved) | set(names_in(finding_words(row), moved))
                          | callable_words(finding_words(row)) & set(functions) | set(reached))
                   if moved is not None and functions is not None else None)
        lapsed = ("" if ruling not in ("reject", "file") or not finding else
                  f"{NOT_APPLIED}the review gate's own blocker, no code it judged" if not ruleable(row) else
                  # One rule with the lane (class pass 4): `settled` clears only what the rebuttal below holds
                  # back there, so no rebuttal (no GitHub origin, an unread branch, no words) is no ruling.
                  f"{NOT_APPLIED}no rebuttal the lane's review reads" if not (
                      repository and changed is not None and str(row.get("summary") or "").strip()) else
                  "" if touched == [] else
                  f"{NOT_APPLIED}the round changed " + ", ".join(touched) if touched else
                  f"{NOT_APPLIED}the round's own changes did not read")
        # A lapse skips the clearing and the rebuttal, never the follow-up: a review that omits the blocker
        # delivers the build, and the item is the one record of the ruling's defect (sd:10914 review).
        follow_up = ruling == "file" and finding
        finding = finding and not lapsed
        mark = f"Build run {self.ident} ruling {number} at {head[:12]}: "
        with transaction(self.db):
            # Any kind: a run from before sd:3008 applied here wrote this note as a decision.
            if self.db.execute("SELECT 1 FROM note WHERE item = ? AND substr(body, 1, ?) = ?",
                               (self.lead, len(mark), mark)).fetchone():
                return
            # A reason that starts `filed as sd:N` is that filing: a second is a duplicate (sd:14780).
            cited = cited_item(self.db, reason, {self.lead, *self.others}) if follow_up else None
            filed = self.filed_as(row, cited) if follow_up else None
            reason = reason[:REASON_MAX]  # after the cite: a cut can end inside it, as another item (sd:14822)
            if cited:
                add_note(self.db, cited, "comment", f"Build run {self.ident}'s ruling round ruled this review "
                                                    f"blocker filed here ({reason}{lapsed}): "
                                                    f"{self.summary([row], None)}")
            elif filed:
                add_note(self.db, filed, "comment", f"Build run {self.ident}'s ruling round filed this review "
                                                    f"blocker, not caused by its change ({reason}{lapsed}): "
                                                    f"{self.summary([row], None)}")
            # A comment: a note the library writes is never a decision, whoever ruled (sd:3008).
            add_note(self.db, self.lead, "comment",
                     (f"{mark}{ruling.upper()}{f' as sd:{filed}' if filed else ''}, {reason}{lapsed}. Blocker: {said}"
                      )[:build.FINDING_MAX])
            if ruling in ("reject", "file") and finding:  # the blocker itself, for `settled`
                record_state(self.db, "checkpoint", key=f"{RULED}{self.ident}:{head}:{number}", body=row)
            # Each file the branch changes is an instance too, as for a follow-up: a later change to a caller
            # there lapses the rebuttal in the lane. A branch that does not read takes none (fail closed).
            # Its evidence too: the lane holds back a cited repeat of that evidence alone, never a fresh one.
            if ruling in ("reject", "file") and finding:
                raw = {"path": self.locations(row)[0][0], "summary": row.get("summary"), "line": row.get("line"),
                       "evidence": row.get("evidence"),
                       "instances": [str(entry) for entry in row.get("instances") or []] + sorted(changed or ())}
                record_state(self.db, "checkpoint", key=f"ship-adjudication:build-run:{self.ident}:ruling:{head}:{number}",
                             body={"decision": "accepted", "proposal": {
                                 "bindings": {"repository": repository, "branch": self.row["branch"], "head": head},
                                 # `ruled`: the lane's `sd-review` holds back its repeat with this evidence
                                 # too, as `settled` does here; else the run enqueues what the lane blocks.
                                 "findings": [{"raw_finding": raw, "response_disposition": "rebutted", "ruled": True,
                                               "reason": f"filed as follow-up sd:{filed}: {reason}" if filed else reason}]}})

    def own_checks(self, head: str, merging: Callable[[], object] = lambda: None) -> list[dict] | dict | str:
        """Run the checks `sd-review` did not at `head`, each in a gate slot; a blocker per failure: a managed
        repository's gate (`sd gate check`), an unmanaged one's own entrypoints.

        No check found is noted on the lead item and passes: a repository with none did not fail one.
        Entrypoints that do not read are a configuration fault, no code blocker: the run's blocked end (a
        dict), not a paid fix round; a `git` that gave no answer raises `Unread` in `checks`. A gate whose
        `sd-check` could not run is `not_run`'s: that end, or "reviewing" once it merged the base, `merging`
        called first.
        """
        if self.checks is None:
            return []
        # A managed repository has a gate: the pass runs that gate itself, in its clean tree at `head`, its
        # environment and its test recipe, never a copy of its commands that can differ (class pass, sd:10286).
        managed = not build.unmanaged(self.db, self.row["repo"])
        try:
            commands = ([[*self.tools.check, "--base", self.base().removeprefix("origin/")]] if managed
                        else self.checks(self.work))
        except ValueError as error:
            return self.finish("blocked", f"the repository's check entrypoints did not read, a configuration "
                                          f"fault no fix round can mend: {error}")
        if not commands:
            self.note(self.lead, f"Build run {self.ident}: no check entrypoint found in the repository; "
                                 f"no tests ran at {head[:12]}")
            return []
        passed = []
        for argv in commands:
            said = shlex.join(argv)
            for name in ("checks", "checks.err"):
                self.empty(self.out(name), "checks")
            code = self.child([*self.tools.gate, "--label", f"build {self.row['branch']} checks", "--", *argv],
                              cwd=self.work, name="checks", descendants=True,
                              env=self.env if managed else _checks_environ(self.env))  # the gate takes no PAT
            if code == 125 and self.refused():  # the gate started nothing: unknown, never a failure of the code
                raise Unread(f"sd gate run did not start `{said}`; see {self.out('checks.err')}")
            if code != 0:
                out, err = (path.read_text(encoding="utf-8", errors="replace") if path.exists() else ""
                            for path in (self.out("checks"), self.out("checks.err")))
                tail = out + err
                if managed and code == 1 and not tail.lstrip().startswith("{"):
                    # `sd gate check` refused (no worktree, no commit): it printed no result, so no check ran.
                    raise Unread(f"sd gate check gave no result at {head[:12]}: {tail.strip()[-500:]}")
                if managed and code == 1:
                    # sd:15028: the gate's slot-wait lines on stderr filled the tail and hid what failed, so a
                    # failed test read as a busy gate. Its summary says what failed; a run with no slot ran nothing.
                    summary, timed_out = _gate_said(out)
                    if timed_out:
                        raise Unread(f"sd gate check ran no check at {head[:12]}: no gate slot came free in its bound")
                    refusal = _not_run(out)
                    if refusal is not None:  # sd-check ran no check (exit 2): no code blocker, no round (sd:15203)
                        return self.not_run(refusal, head, merging)
                    tail = summary or tail
                return [{"path": said, "line": "-", "summary": f"exit {code}: {tail.strip()[-1500:]}"}]
            # A check that rewrote a tracked file tested a tree `head` does not hold; an unread status raises Unread.
            changed = _read([*self.tools.git, "-C", str(self.work), "-c", "core.quotePath=false", "status",
                             "--porcelain", "--untracked-files=no"], env=self.env)
            if changed.strip():
                paths = ", ".join(line[3:] for line in changed.splitlines() if line.strip())
                return [{"path": said, "line": "-", "summary": f"exit 0, but it changed tracked files: {paths}; "
                         "commit or undo them, so the checked tree is the pushed head"}]
            passed.append(f"`{said}`")
        self.note(self.lead, f"Build run {self.ident}: {', '.join(passed)} passed at {head[:12]}")
        return []

    def not_run(self, refusal: str, head: str, merging: Callable[[], object]) -> dict | str:
        """`sd-check` refused to run at `head` (exit 2, no report): for `SchemaTooNew`, the base merged in once a
        run and the review step again, at the merged head; else the run's blocked end with the refusal as its
        reason. Neither charges a review round or asks a round-cap question (sd:15203)."""
        reason = f"sd-check ran no check at {head[:12]} (exit 2): {refusal.strip()[-500:]}"
        if "SchemaTooNew" not in refusal or any(mark.startswith(SCHEMA_MERGE) for mark in self.marks):
            return self.finish("blocked", reason)
        base = self.base()
        merging()
        # Marked before the merge: a replay that finds it merges no second time, and ends on the refusal. After
        # `merging`: one that failed in it runs it again, its writes once each.
        self.once(f"{SCHEMA_MERGE}{head}", lambda: self.note(self.lead, f"Build run {self.ident}: {reason}; merging {base} and "
                                                     f"checking again, once"))
        git = [*self.tools.git, "-C", str(self.work)]
        if self.child([*git, "fetch", "-q", "--no-tags", "origin",
                       f"+refs/heads/{base.removeprefix('origin/')}:refs/remotes/{base}"],
                      cwd=self.work, name="worktree") != 0:  # no merge ran, so none to abort (sd:15540)
            return self.finish("blocked", f"{reason}; fetching {base} failed, see {self.out('worktree.err')}")
        if self.child([*git, "-c", "commit.gpgsign=false", "merge", "-q", "--no-edit",
                       "--no-overwrite-ignore", base], cwd=self.work, name="worktree") != 0:
            self.child([*git, "merge", "--abort"], cwd=self.work, name="worktree")
            return self.finish("blocked", f"{reason}; merging {base} did not complete, see {self.out('worktree')}")
        if self.head() == head:
            return self.finish("blocked", f"{reason}; {base} is merged already, so a newer pack must land first")
        return "reviewing"

    def refused(self) -> bool:
        """The gate's own refusal ends `checks.err`; a check that exits 125 itself prints no such line."""
        said = self.out("checks.err").read_text(encoding="utf-8", errors="replace").splitlines()
        return bool(said) and said[-1] == GATE_NOT_STARTED

    def prechecked(self, head: str) -> list[str]:
        try:
            title, body = (path.read_text(encoding="utf-8") if path.exists() else "" for path in (self.title, self.body))
        except ValueError:  # not UTF-8: the builder rewrites it, as for any other refusal
            return [f"the title at {self.title} or the body at {self.body} is not UTF-8 text"]
        refused = self.checked(self.work, self.base(), head, title.strip(), body) if self.checked else []
        # sd:13230: the body lint, a prose step of the brief that blocked 41 runs at enqueue in 30 days, is an
        # assert of the builder's report: a refusal is a fix round before any review is spent.
        linted = self.body_lint() if body else None
        return (refused + ([linted] if linted else []) + self.untabled(head, body) + self.undesigned(head, body)
                + self.unplanned(head, body) + self.unkeyed(head, body))

    def lead_pass(self, head: str, status: str) -> None:
        """Record the review at `head` this run settled to a pass (every blocker ruled or deferred) as the lead
        pass lane prepare reuses at the same head (sd:10919, pack sd:5988), in the record `sd-review` writes
        for a pass of its own (`sd_lib.lead_review_key`, `record_lead_review`). The lane checks the binding,
        the fork and the head itself, so a report that lacks one records nothing: the lane reviews in full. The record
        covers `head` alone: the lane carries no ruled pass across a merge (review of sd:10919)."""
        try:
            report = json.loads(self.out("review").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(report, dict):
            return
        subject, base, binding = report.get("subject"), report.get("covers_from"), report.get("binding")
        copilot = ((report.get("remote_reviews") or {}).get("copilot") or {}) if isinstance(
            report.get("remote_reviews"), dict) else {}
        repository = self.github()
        if not (isinstance(subject, dict) and subject.get("head") == head and isinstance(base, str)
                and isinstance(binding, dict) and repository and isinstance(copilot, dict)):
            return
        record_state(self.db, "checkpoint", key=f"review:v1:{repository}:{self.row['branch']}", body={
            "repository": repository, "branch": self.row["branch"], "head": head, "base": base, "status": status,
            "binding": binding, "reviewed_by": report.get("reviewed_by", []), "challenge": False,
            "copilot_automatic": copilot.get("automatic"), "settled_by": f"build run {self.ident}",
            **({"lens": report["lens"]} if report.get("lens") else {}),  # the review kind it stands for (sd:13401)
            # Its rulings judged the tree at `head`: a catch-up merge may add the caller one said was missing.
            "head_only": True})

    @staticmethod
    def rate_limited(out: Path) -> bool:
        """Whether the review's answer is the provider's quota, which a wait outlasts (sd:9882)."""
        try:
            answer = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        return isinstance(answer, dict) and answer.get("status") == "rate_limited"

    @staticmethod
    def refused_empty(out: Path) -> bool:
        """Whether `sd-review` refused the subject as `subject_empty`: a branch that changes no file."""
        try:
            answer = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        readiness = answer.get("readiness") if isinstance(answer, dict) else None
        blockers = readiness.get("blockers") if isinstance(readiness, dict) else None
        return answer.get("status") == "refused" and isinstance(blockers, list) and any(
            isinstance(row, dict) and row.get("code") == "subject_empty" for row in blockers)

    def review_answer(self, out: Path, head: str) -> dict | None:
        """The review's `status` and blockers, for this head; None for an unknown answer."""
        try:
            answer = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(answer, dict):
            return None
        subject = answer.get("subject")
        if isinstance(subject, dict) and subject.get("head") and subject["head"] != head:
            return None
        status = answer.get("status")
        findings = answer.get("findings")
        findings = findings if isinstance(findings, list) else []
        # A route skip (a docs-only change) is the router's deliberate answer; any other skip stays unknown (pack sd:8291).
        complete = 1 <= int(answer.get("requested_reviews") or 0) <= int(answer.get("completed_reviews") or 0) \
            and not answer.get("review_shortfall")
        if status in ("clean", "advisory") or status == "skipped" and (answer.get("route") or {}).get("tier") == "skip":
            # A repeat `sd-review` held back under a ruling or rebuttal: it passes only in a whole report (sd:10286).
            held = [row for row in findings if isinstance(row, dict) and isinstance(row.get("summary"), str)
                    and row["summary"].rstrip().endswith(HELD_NOTES)]
            return {"status": status, "blockers": [], "held": held, "complete": complete,
                    "covers": bool(answer.get("covers_from"))}
        if status == "blocking":
            return {"status": status, "blockers": open_blockers(answer), "complete": complete,
                    "covers": bool(answer.get("covers_from"))}
        if status == "gate_failed":  # the review cleared and the repository's gate failed: the builder fixes it
            checks = (answer.get("check") or {}).get("checks") or []
            return {"status": status, "blockers": [
                {"path": " ".join(map(str, row.get("command") or ["gate"])), "line": "-",
                 "summary": "; ".join(map(str, row.get("failed_steps") or [])) + ": "
                 + str(row.get("failure") or "")[-1500:]}
                for row in checks if isinstance(row, dict) and row.get("exit_code")] or [
                {"path": "gate", "line": "-", "summary": "the repository gate failed; see the review output"}]}
        return None

    @staticmethod
    def summary(blockers: list[dict], limit: int | None = 3) -> str:
        # `summary` is the text of an `sd-review --json` finding record.
        lines = [f"{row.get('path', '?')}:{row.get('line', '?')} {row.get('summary') or ''}".strip()
                 + (f" (class {row.get('family')}; instances: {', '.join(map(str, row['instances']))})"
                    if isinstance(row.get("instances"), list) and row["instances"] else "") for row in blockers]
        return "; ".join(lines[:limit]) if limit else "\n".join(f"- {line}" for line in lines)


def _not_run(out: str) -> str | None:
    """What `sd-check` said when `sd gate check`'s result is its exit 2 with no report, a check that did not run
    (a configuration fault, `SchemaTooNew`); None for any other result, or one that is not JSON (sd:15203)."""
    try:
        said = json.loads(out)
    except ValueError:
        return None
    if not isinstance(said, dict) or said.get("exit_code") != 2 or said.get("report") is not None:
        return None
    return " ".join(str(said.get(key) or "") for key in ("summary", "stderr")).strip() or "no reason given"


def _gate_said(out: str) -> tuple[str, bool]:
    """`sd gate check`'s JSON result on stdout: its `summary` ("" when it names none), and whether its gate
    waited out the slot bound and ran no check (`report.gate_slot.timed_out`, pack sd:7412). Not JSON: ("", False)."""
    try:
        said = json.loads(out)
    except ValueError:
        return "", False
    if not isinstance(said, dict):
        return "", False
    report = said.get("report")
    slot = report.get("gate_slot") if isinstance(report, dict) else None
    summary = said.get("summary")
    return (summary if isinstance(summary, str) else "",
            isinstance(slot, dict) and slot.get("timed_out") is True)
