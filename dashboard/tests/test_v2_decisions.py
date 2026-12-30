"""Today's Decisions section (sd:3012): a pending decision with one button per option.

What this slice promises: a decision is a `question` note with one `Option: <text>`
line per choice; `/api/decide/decisions` lists each unresolved one, with the item's
revision; a click posts `/api/decisions/answer` with the item and note, which writes a `decision`
note through `workflow.add_item_note` and resolves the question through
`workflow.resolve_item_note`, in one transaction under the revision the page
read, so a stale page writes nothing (409). The ruling reads back from
`workflow.item_state`, the document `sd task show` prints. An old prose
"Decision needed" comment and a resolved question list nothing. A question
with fewer than two options (sd:5064) lists with a text box, and its words
are the ruling, as `sd task note N ... --kind decision --answers <note>` writes.

`decisions.js` runs under JavaScriptCore (osascript), as `test_v2_tasks` runs
`tasks.js`, against the same stand-in page and shell. The browser half -- the
look at 375 px, focus order -- is a manual check recorded on the pull request.
"""

from __future__ import annotations

import json
import re
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from sd_dashboard import decisions, pack_library, places, v2
from sd_dashboard.v2 import pages as registry
from sd_dashboard.v2.pages import Area, Page, Read
from sd_db import draft, records, workflow, writes
from sd_db.errors import SdDbError
from sd_db.writes import create_build
from support import NOW, ScreenCase, before_5648, with_built_ins
from test_v2_tasks import MARKUP_JS, SHELL, STAND_IN
from test_v2_today import OSASCRIPT
from test_workflow_actions import BrowserSession

V2 = Path(v2.__file__).resolve().parent
#: Decide is a built-in plugin (sd:16357): its page serves once `sd plugin list` names it.
PLUGIN = pack_library().parent / "plugins" / "decide" / "pages"
PAGE_JS = (PLUGIN / "static" / "decisions.js").read_text(encoding="utf-8")

ASKED = "Which store holds quick notes?\nThe page keeps them for the visit today.\nOption: A pack store kind\nOption: Workflow database rows"


def seed(case):
    """One item with a decision, a resolved one, a one-option question and an old prose comment; one done item,
    whose question still waits: closing an item answers none (pack sd:6329)."""
    item = case.item("Notes quick capture", repo=case.repo())
    ids = {"item": item,
           "asked": case.note(item, ASKED, kind="question"),
           "settled": case.note(item, "Pick a colour\nOption: Red\nOption: Blue", kind="question"),
           "single": case.note(item, "Approve it?\nOption: Approve", kind="question"),
           "free": case.note(item, "Which name fits the quick notes page?", kind="question"),
           "prose": case.note(item, "Decision needed: (a) a store kind, or (b) database rows?", kind="comment")}
    case.connection.execute("UPDATE note SET resolved_at = ? WHERE id = ?", ("2026-09-06T11:00:00Z", ids["settled"]))
    case.connection.commit()
    closed = case.item("Closed work", status="done")
    ids["closed"] = case.note(closed, "Ship it?\nOption: Yes\nOption: No", kind="question")
    return ids


class TheFormat(unittest.TestCase):
    def test_option_lines_are_the_choices_and_the_rest_is_the_question(self):
        self.assertEqual(decisions.parse(ASKED), ("Which store holds quick notes?\nThe page keeps them for the visit today.",
                                                  ["A pack store kind", "Workflow database rows"]))

    def test_only_a_line_that_starts_with_option_counts_and_a_repeat_counts_once(self):
        body = "Keep it?\n  Option:   Keep  \nOption: Drop\nOption: Keep\nOption:\nThe Option: inline is prose\noption: lower"
        self.assertEqual(decisions.parse(body), ("Keep it?\nThe Option: inline is prose\noption: lower", ["Keep", "Drop"]))

    def test_prose_options_are_not_parsed(self):
        self.assertEqual(decisions.parse("Decision needed: (a) one, or (b) the other?")[1], [])


class TheRecommendation(ScreenCase):
    """sd:5306: `recommended` is the index of the option a note recommends, in the three forms live notes use."""

    def recommended(self, body):
        item = self.item("Recommends", repo=self.repo())
        self.note(item, body, kind="question")
        return decisions.document(self.connection)["decisions"][0]["recommended"]

    def test_an_option_that_ends_recommended(self):
        self.assertEqual(self.recommended("Which?\nOption: Leave it\nOption: Map it to its report (Recommended)"), 1)

    def test_an_option_that_starts_recommended(self):
        self.assertEqual(self.recommended("Which?\nOption: Leave it\nOption: Recommended: map it\nOption: Drop it"), 1)
        self.assertEqual(decisions.recommended("", ["(Recommended) Keep it", "Drop it"]), 0)

    def test_a_recommendation_line_that_names_an_option(self):
        self.assertEqual(self.recommended("Which?\nRecommendation: Rows and a cache, as the read is hot.\n"
                                          "Option: Rows\nOption: Rows and a cache"), 1)
        self.assertIsNone(decisions.recommended("Recommendation: something else", ["Rows", "Cache"]))

    def test_a_conditional_two_marks_or_none_recommend_nothing(self):
        for body, options in (("", ["Key on the seed (Recommended only if seed variation is wanted)", "Keep it"]),
                              ("", ["A (Recommended)", "B (Recommended)"]),
                              ("", ["A", "B"]),
                              ("Recommendation: Notes", [])):
            with self.subTest(options=options):
                self.assertIsNone(decisions.recommended(body, options))
        self.assertIsNone(self.recommended("Which?\nOption: A (Recommended only if it is cheap)\nOption: B"))


class TheDocument(ScreenCase):
    def test_every_unresolved_question_on_an_open_or_done_item_is_listed_free_text_ones_too(self):
        ids = seed(self)
        doc = decisions.document(self.connection)
        self.assertEqual([row["note"] for row in doc["decisions"]], [ids["asked"], ids["single"], ids["free"], ids["closed"]])
        self.assertEqual([row["options"] for row in doc["decisions"][1:]], [["Approve"], [], ["Yes", "No"]])
        self.assertEqual(doc["decisions"][2]["question"], "Which name fits the quick notes page?")
        row = doc["decisions"][0]
        self.assertEqual((row["item"], row["title"], row["repo"]), (ids["item"], "Notes quick capture", "/repos/system"))
        self.assertEqual(row["question"], "Which store holds quick notes?\nThe page keeps them for the visit today.")
        self.assertEqual(row["options"], ["A pack store kind", "Workflow database rows"])
        self.assertEqual(row["revision"], workflow.item_state(self.connection, ids["item"])["revision"])
        self.assertTrue(row["asked"])

    def test_a_done_items_question_lists_past_the_open_cap(self):
        """Pack sd:6338: `open_notes` caps at 200 oldest first; older open-item questions hid a done item's."""
        item = self.item("Asks a lot")
        for number in range(201):
            self.note(item, f"Question {number}?\nOption: Yes\nOption: No", kind="question")
        closed = self.item("Closed work", status="done")
        late = self.note(closed, "Ship it?\nOption: Yes\nOption: No", kind="question")
        listed = [row["note"] for row in decisions.document(self.connection)["decisions"]]
        self.assertEqual(len(listed), 202)
        self.assertIn(late, listed)

    def test_a_scheduled_occurrence_asks_nothing_until_it_opens(self):
        """sd:5670: Decisions lists questions on the items Tasks lists, so a scheduled occurrence (pack sd:5648) waits
        until it opens. A pack before sd:5648 lists its questions as before."""
        ids = seed(self)
        self.schedule(ids["item"], "2026-09-09")
        self.assertEqual([row["note"] for row in decisions.document(self.connection, now=NOW)["decisions"]], [ids["closed"]])
        with before_5648():
            self.assertEqual(len(decisions.document(self.connection, now=NOW)["decisions"]), 4)

    def test_no_decisions_is_an_empty_list(self):
        self.assertEqual(decisions.document(self.connection)["decisions"], [])


class TheDrafts(ScreenCase):
    """Pack sd:6361: a planning item whose newest draft build is done lists with its spec and open questions."""

    def drafted(self, item, status="done", ended="2026-10-26T20:00:00Z"):
        build = create_build(self.connection, role="author", status=status, item=item)
        self.connection.execute("UPDATE build SET scope = ?, ended = ? WHERE id = ?", (draft.SCOPE, ended, build))
        self.connection.commit()
        return build

    def test_a_drafted_planning_item_lists_with_its_spec_and_open_draft_questions(self):
        item = self.item("Drafted <work>", repo=self.repo(), status="planning")
        self.drafted(item)
        self.note(item, "Draft spec:\n\n## Problem\nCaptures wait <b>.", kind="comment", session="draft:9")
        self.note(item, "Which?\nOption: A\nOption: B", kind="question", session="draft:9")
        settled = self.note(item, "Done?\nOption: Yes\nOption: No", kind="question", session="draft:9")
        self.connection.execute("UPDATE note SET resolved_at = ? WHERE id = ?", ("2026-10-26T21:00:00Z", settled))
        self.note(item, "The operator's own?\nOption: A\nOption: B", kind="question")
        self.connection.commit()
        doc = decisions.document(self.connection)
        self.assertEqual(doc["drafts"], [{
            "item": item, "title": "Drafted <work>", "repo": "/repos/system", "drafted": "2026-10-26T20:00:00Z",
            "spec": "## Problem\nCaptures wait <b>.", "questions": 1,
            "revision": workflow.item_state(self.connection, item)["revision"]}])

    def test_only_a_planning_item_whose_newest_draft_is_done_lists(self):
        ready = self.item("Ready already", status="ready")
        self.drafted(ready)
        retried = self.item("Drafted, then blocked", status="planning")
        self.drafted(retried)
        self.drafted(retried, status="blocked")
        running = self.item("Drafting now", status="planning")
        self.drafted(running, status="running", ended=None)
        plain = self.item("Never drafted", status="planning")
        self.note(plain, "Draft spec:\n\nnot from a draft run", kind="comment")
        self.assertEqual(decisions.document(self.connection)["drafts"], [])


class TheAnswer(ScreenCase):
    def setUp(self):
        super().setUp()
        self.ids = seed(self)
        self.revision = workflow.item_state(self.connection, self.ids["item"])["revision"]

    def notes(self):
        return {note["id"]: note for note in workflow.item_state(self.connection, self.ids["item"])["notes"]}

    def test_a_choice_writes_a_decision_note_and_resolves_the_question(self):
        state = decisions.answer(self.connection, self.ids["item"], self.ids["asked"], "Workflow database rows",
                                 expected_revision=self.revision, who="dashboard")
        ruling = state["ruling"]
        self.assertEqual((ruling["kind"], ruling["body"], ruling["session"]),
                         ("decision", f"Ruling on note #{self.ids['asked']}: Workflow database rows", "dashboard"))
        notes = self.notes()
        self.assertIsNotNone(notes[self.ids["asked"]]["resolved_at"])
        self.assertEqual(notes[ruling["id"]]["body"], ruling["body"])
        self.assertEqual(state["revision"], workflow.item_state(self.connection, self.ids["item"])["revision"])
        self.assertEqual([row["note"] for row in decisions.document(self.connection)["decisions"]], [self.ids["single"], self.ids["free"], self.ids["closed"]])

    def test_the_ruling_reads_back_as_sd_task_show_prints_it(self):
        decisions.answer(self.connection, self.ids["item"], self.ids["asked"], "A pack store kind", expected_revision=self.revision, who="dashboard")
        # The pack's `sd task show` prints each note of `item_state` as `note #<id> · <kind>[ (resolved)]: <body>`.
        lines = [f"note #{n['id']} · {n['kind']}: {n['body']}" for n in self.notes().values() if n["kind"] == "decision"]
        self.assertEqual(lines, [f"note #{max(self.notes())} · decision: Ruling on note #{self.ids['asked']}: A pack store kind"])

    def test_a_stale_revision_writes_nothing(self):
        workflow.add_item_note(self.connection, self.ids["item"], body="a later comment", who="cli")
        before = tuple(self.connection.iterdump())
        with self.assertRaises(workflow.StaleItem):
            decisions.answer(self.connection, self.ids["item"], self.ids["asked"], "A pack store kind", expected_revision=self.revision, who="dashboard")
        self.assertEqual(tuple(self.connection.iterdump()), before)

    def test_a_choice_the_note_does_not_offer_and_a_note_that_is_no_decision_are_refused(self):
        before = tuple(self.connection.iterdump())
        for note, option in ((self.ids["asked"], "Something else"), (self.ids["settled"], "Red"),
                             (self.ids["prose"], "(a) a store kind")):
            with self.subTest(note=note), self.assertRaises(workflow.WorkflowError) as refused:
                decisions.answer(self.connection, self.ids["item"], note, option, expected_revision=self.revision, who="dashboard")
            self.assertNotIsInstance(refused.exception, workflow.StaleItem)
        for note in (999999, self.ids["closed"]):
            with self.subTest(note=note), self.assertRaises(workflow.MissingNote):
                decisions.answer(self.connection, self.ids["item"], note, "Yes", expected_revision=self.revision, who="dashboard")
        self.assertEqual(tuple(self.connection.iterdump()), before)


    def test_a_free_text_question_takes_its_words_as_the_ruling_and_resolves(self):
        # sd:5064: decisions.py:66 dropped a question with fewer than two Option: lines and answer() refused it.
        for note, words in ((self.ids["free"], "  Call it Notes  "), (self.ids["single"], "Approve, with a dry run first")):
            with self.subTest(note=note):
                revision = workflow.item_state(self.connection, self.ids["item"])["revision"]
                state = decisions.answer(self.connection, self.ids["item"], note, words, expected_revision=revision, who="dashboard")
                self.assertEqual((state["ruling"]["kind"], state["ruling"]["body"]), ("decision", f"Ruling on note #{note}: {words.strip()}"))
                self.assertIsNotNone(self.notes()[note]["resolved_at"])
        self.assertEqual([row["note"] for row in decisions.document(self.connection)["decisions"]],
                         [self.ids["asked"], self.ids["closed"]])

    CAP = ("Build run " + "a" * 32 + ": past the cap of 3 blocking review rounds per item (sd:1 4), so no fix round "
           "runs.\n1. a.py:1 one\n2. a.py:2 two\nOption: Fix each blocker in the next build (Recommended)\n"
           "Option: Reject each blocker and deliver")

    def test_a_round_cap_question_takes_a_mixed_ruling_in_words(self):
        """Pack sd:13858: Decisions offered a cap question only its two whole-answer buttons, so a mixed ruling
        needed the CLI. It takes one `N: fix|file|reject - reason` line per blocker in its box (operator ruling,
        pack sd:13655), refused in any other form with an example, and shows those lines as the placeholder."""
        note = self.note(self.ids["item"], self.CAP, kind="question")
        row = next(row for row in decisions.document(self.connection)["decisions"] if row["note"] == note)
        self.assertTrue(row["free"])
        self.assertEqual(row["form"], "1: fix - <reason>\n2: fix - <reason>")
        revision = workflow.item_state(self.connection, self.ids["item"])["revision"]
        for words, why in (("1: fix - a", r"blocker\(s\) 2 have no line"),
                           ("FIX 1; REJECT 2, the pin is checked", r"for example: 1: fix - <reason> / 2: fix")):
            with self.assertRaisesRegex(workflow.WorkflowError, why):
                decisions.answer(self.connection, self.ids["item"], note, words, expected_revision=revision,
                                 who="dashboard")
        state = decisions.answer(self.connection, self.ids["item"], note, "1: fix - a\n2: reject - the pin is checked",
                                 expected_revision=revision, who="dashboard")
        self.assertEqual(state["ruling"]["body"], f"Ruling on note #{note}: 1: fix - a\n2: reject - the pin is checked")
        self.assertIsNotNone(self.notes()[note]["resolved_at"])

    def test_a_round_cap_button_writes_one_line_per_blocker(self):
        """A button answer is in the one form too, so it stands (pack sd:13655)."""
        note = self.note(self.ids["item"], self.CAP, kind="question")
        revision = workflow.item_state(self.connection, self.ids["item"])["revision"]
        state = decisions.answer(self.connection, self.ids["item"], note, "Reject each blocker and deliver",
                                 expected_revision=revision, who="dashboard")
        self.assertEqual(state["ruling"]["body"], f"Ruling on note #{note}: 1: reject - Reject each blocker and "
                                                  f"deliver\n2: reject - Reject each blocker and deliver")

    def test_a_reopened_round_cap_question_says_why_its_older_answer_rules_nothing(self):
        """Lead review at bd0266331: a run reopens a cap question whose saved answer does not read (pack
        sd:13655). Decisions lists it with the reason and the lines to write, and takes the new answer."""
        from sd_db.writes import reopen_note, resolve_note
        note = self.note(self.ids["item"], self.CAP, kind="question")
        ruling = self.note(self.ids["item"], f"Ruling on note #{note}: FIX 1; REJECT 2", kind="decision")
        resolve_note(self.connection, note)
        self.assertNotIn(note, [row["note"] for row in decisions.document(self.connection)["decisions"]])
        reopen_note(self.connection, note)
        row = next(row for row in decisions.document(self.connection)["decisions"] if row["note"] == note)
        self.assertIn(f"its ruling #{ruling} rules nothing: the line 'FIX 1; REJECT 2' is not", row["question"])
        self.assertIn("for example: 1: fix - <reason> / 2: fix - <reason>", row["question"])
        decisions.answer(self.connection, self.ids["item"], note, "1: fix - a\n2: reject - b",
                         expected_revision=row["revision"], who="dashboard")
        self.assertIsNotNone(self.notes()[note]["resolved_at"])

    def test_a_round_cap_question_on_an_item_its_build_parked_lists_and_takes_an_answer(self):
        """Pack sd:13655: a blocked build parks its item and Decisions listed no parked item, so a cap question
        was hidden from the page that rules it (seen live on pack sd:14043). A park by hand still hides it.
        Sd:14276: a blocked build's park hid the item's other open questions too; they list."""
        from sd_db import today
        from sd_db.writes import park
        built, set_aside, other = (self.item(title, status="blocked") for title in ("Capped", "Set aside", "Other"))
        asked = self.note(built, self.CAP, kind="question")
        plain = self.note(other, "Which?\nOption: Yes\nOption: No", kind="question")
        hidden = [self.note(set_aside, self.CAP, kind="question"),
                  self.note(set_aside, "Where?\nOption: Here\nOption: There", kind="question")]
        for item in (built, other):
            park(self.connection, item, who="build")
        workflow.edit_item(self.connection, set_aside, {"parked": True}, who="operator",
                           expected_revision=workflow.item_state(self.connection, set_aside)["revision"])
        self.assertEqual([workflow.item_state(self.connection, item)["item"]["status"]
                          for item in (built, set_aside, other)], ["parked"] * 3)
        rows = {row["note"]: row for row in decisions.document(self.connection)["decisions"]}
        self.assertIn(asked, rows)
        self.assertIn(plain, rows, "a blocked build's park hides no question (sd:14276)")
        self.assertFalse(rows.keys() & set(hidden))
        counted = {row["note"] for row in today.decisions(self.connection)}
        self.assertIn(asked, counted, "Today counts what Decisions lists")
        self.assertIn(plain, counted, "Today lists a blocked build's parked question (sd:14276)")
        self.assertFalse(counted & set(hidden))
        state = decisions.answer(self.connection, built, asked, "1: fix - a\n2: reject - b",
                                 expected_revision=rows[asked]["revision"], who="dashboard")
        self.assertIsNotNone(next(note for note in state["notes"] if note["id"] == asked)["resolved_at"])

    def test_a_question_on_an_item_a_build_parked_from_ready_lists(self):
        """sd:16447: the round-cap split, a Drop and a Retry each park an item from ready on its open question, and
        Decisions and Today hid it. A piece set aside keeps its question hidden: its park has no `hand`."""
        from sd_db import today
        split, piece = (self.item(title, status="ready") for title in ("Split", "Piece"))
        self.connection.execute("UPDATE item SET piece = 'example-piece' WHERE id = ?", (piece,))
        asked, hidden = (self.note(item, "Which design?\nOption: One\nOption: Two", kind="question")
                         for item in (split, piece))
        writes.park(self.connection, split, who="build")
        writes.park(self.connection, piece, who="operator")
        for listed in ({row["note"] for row in decisions.document(self.connection)["decisions"]},
                       {row["note"] for row in today.decisions(self.connection)}):
            self.assertIn(asked, listed)
            self.assertNotIn(hidden, listed)

    def test_a_watch_question_on_an_item_parked_by_hand_lists_and_takes_an_answer(self):
        """sd:15819: skill intake keeps its watch items parked by hand and files its questions on them, so Decisions
        and Today hid each one. An ordinary question on the same item stays hidden."""
        from sd_db import today
        watch = self.item("Watch example/skills: adopt, watch or untrack its changes", status="ready")
        options = "\nOption: watch (Recommended)\nOption: adopt\nOption: untrack"
        filed = [writes.add_note(self.connection, watch, "question", head + options, session="skill-intake-review")
                 for head in ("Studied at https://github.com/example/skills at " + "a" * 40 + " (main): read.",
                              "Watch review: https://github.com/example/skills at " + "b" * 40 + " (2 commits).")]
        ordinary = self.note(watch, "Where?\nOption: Here\nOption: There", kind="question")
        workflow.edit_item(self.connection, watch, {"parked": True}, who="operator",
                           expected_revision=workflow.item_state(self.connection, watch)["revision"])
        rows = {row["note"]: row for row in decisions.document(self.connection)["decisions"]}
        counted = {row["note"] for row in today.decisions(self.connection)}
        for listed in (rows.keys(), counted):
            self.assertEqual([note in listed for note in (*filed, ordinary)], [True, True, False])
        state = decisions.answer(self.connection, watch, filed[0], rows[filed[0]]["options"][0],
                                 expected_revision=rows[filed[0]]["revision"], who="dashboard")
        self.assertIsNotNone(next(note for note in state["notes"] if note["id"] == filed[0])["resolved_at"])
        self.assertEqual(state["item"]["status"], "parked")

    def test_another_question_with_options_still_takes_only_them(self):
        row = next(row for row in decisions.document(self.connection)["decisions"] if row["note"] == self.ids["asked"])
        self.assertFalse(row["free"])


class TheSweepWaitAnswer(ScreenCase):
    """sd:13023 round 8, class: each option the sweep's wait question offers (`workflow.SWEEP_WAIT_QUESTION`) acts on
    the followup it asks about. `Close it` resolved the question and left the followup open, and the next sweep
    skips an asked wait, so it never closed. Each test posts the page's body through the handler's `request`."""

    def setUp(self):
        super().setUp()
        self.wait = self.item("Reply from the landlord", kind="followup", status="ready",
                              external_id="personal-sweep:gmail-m1", fields={"owed_by": "others"})
        self.asked = self.note(self.wait, workflow.SWEEP_WAIT_QUESTION.format(realm="personal"), kind="question")

    def post(self, option, note=None, item=None):
        item = item or self.wait
        revision = workflow.item_state(self.connection, item)["revision"]
        payload = {"item": item, "note": note or self.asked, "revision": revision, "option": option}
        return decisions.request(payload)(self.connection)

    def status(self, item=None):
        return workflow.item_state(self.connection, item or self.wait)["item"]["status"]

    def question(self):
        return next(n for n in workflow.item_state(self.connection, self.wait)["notes"] if n["id"] == self.asked)

    def test_close_it_closes_the_followup_with_a_reason_naming_the_reply(self):
        state = self.post("Close it (Recommended)")
        self.assertEqual(self.status(), "done")
        self.assertIsNotNone(self.question()["resolved_at"])
        reason = next(n["body"] for n in reversed(workflow.item_state(self.connection, self.wait)["notes"])
                      if n["kind"] == "status_change")
        self.assertIn("reply", reason)
        self.assertIn(f"#{state['ruling']['id']}", reason)

    def test_keep_waiting_records_the_ruling_and_leaves_the_followup_open(self):
        self.post("Keep waiting")
        self.assertEqual(self.status(), "ready")
        self.assertIsNotNone(self.question()["resolved_at"])

    def test_close_it_on_a_question_that_is_not_the_sweeps_closes_nothing(self):
        other = self.note(self.wait, "Close the landlord thread?\nOption: Close it (Recommended)\nOption: Not yet",
                          kind="question")
        self.post("Close it (Recommended)", note=other)
        self.assertEqual(self.status(), "ready")
        task = self.item("A task", kind="task", status="ready")
        asked = self.note(task, workflow.SWEEP_WAIT_QUESTION.format(realm="work"), kind="question")
        self.post("Close it (Recommended)", note=asked, item=task)
        self.assertEqual(self.status(task), "ready")

    def test_a_close_the_followup_refuses_writes_nothing(self):
        self.note(self.wait, "Chase the landlord", kind="action")
        before = tuple(self.connection.iterdump())
        with self.assertRaises(SdDbError):
            self.post("Close it (Recommended)")
        self.assertEqual(tuple(self.connection.iterdump()), before)

    def test_reversing_close_it_reopens_the_question_and_leaves_the_status(self):
        # A forced reopen undid a later cancel or park (sd:13023 rounds 9-10): the operator reopens by hand.
        ruling = self.post("Close it (Recommended)")["ruling"]["id"]
        revision = workflow.item_state(self.connection, self.wait)["revision"]
        decisions.reverse(self.connection, self.wait, ruling, expected_revision=revision, who="dashboard")
        self.assertEqual(self.status(), "done")
        self.assertIsNone(self.question()["resolved_at"])

    def test_reversing_keep_waiting_leaves_the_status(self):
        ruling = self.post("Keep waiting")["ruling"]["id"]
        revision = workflow.item_state(self.connection, self.wait)["revision"]
        decisions.reverse(self.connection, self.wait, ruling, expected_revision=revision, who="dashboard")
        self.assertEqual(self.status(), "ready")
        self.assertIsNone(self.question()["resolved_at"])


class TheRulings(ScreenCase):
    """Pack sd:6015: the last week's rulings, one group per session, each with its item, state and question; Reverse
    reopens the question a ruling answered (operator ruling, grill Q36)."""

    def setUp(self):
        super().setUp()
        self.ids = seed(self)

    def rule(self, note, option, session):
        revision = workflow.item_state(self.connection, self.ids["item"])["revision"]
        return decisions.answer(self.connection, self.ids["item"], note, option, expected_revision=revision,
                                who=session)["ruling"]["id"]

    def test_rulings_group_by_session_with_item_state_and_question(self):
        first = self.rule(self.ids["asked"], "A pack store kind", "grill-session")
        second = self.rule(self.ids["free"], "Notes", "grill-session")
        other = self.rule(self.ids["single"], "Approve", "other-session")
        bare = self.note(self.ids["item"], "Operator ruling (grill Q36).", kind="decision", session="grill-session")
        groups = decisions.document(self.connection)["rulings"]
        self.assertEqual({group["session"]: [r["note"] for r in group["rulings"]] for group in groups},
                         {"grill-session": [first, second, bare], "other-session": [other]})
        ruling = next(group for group in groups if group["session"] == "grill-session")["rulings"][0]
        self.assertEqual((ruling["item"], ruling["title"], ruling["state"], ruling["ruling"], ruling["answers"]),
                         (self.ids["item"], "Notes quick capture", "planning", "A pack store kind", self.ids["asked"]))
        self.assertEqual(ruling["question"], "Which store holds quick notes?\nThe page keeps them for the visit today.")
        self.assertEqual(ruling["revision"], workflow.item_state(self.connection, self.ids["item"])["revision"])
        unlinked = next(group for group in groups if group["session"] == "grill-session")["rulings"][2]
        self.assertEqual((unlinked["ruling"], unlinked["answers"], unlinked["question"]),
                         ("Operator ruling (grill Q36).", None, None))

    def test_the_first_read_holds_the_newest_sessions_and_counts_the_rest(self):
        """sd:15863: a week held 1,352 rulings in 99 sessions, 1.1 MB on every visit to Decide."""
        for n in range(decisions.RULINGS_SESSIONS + 2):
            self.note(self.ids["item"], f"Ruling {n}.", kind="decision", session=f"session-{n:02d}")
        first, every = decisions.document(self.connection), decisions.document(self.connection, sessions=None)
        self.assertEqual((len(first["rulings"]), first["rulings_more"]),
                         (decisions.RULINGS_SESSIONS, {"sessions": 2, "rulings": 2}))
        self.assertEqual((len(every["rulings"]), every["rulings_more"]),
                         (decisions.RULINGS_SESSIONS + 2, {"sessions": 0, "rulings": 0}))
        self.assertEqual(first["rulings"], every["rulings"][:decisions.RULINGS_SESSIONS])

    def test_reverse_notes_the_reversal_and_the_question_waits_again(self):
        ruling = self.rule(self.ids["asked"], "A pack store kind", "grill-session")
        revision = workflow.item_state(self.connection, self.ids["item"])["revision"]
        state = decisions.reverse(self.connection, self.ids["item"], ruling, expected_revision=revision, who="dashboard")
        self.assertEqual(state["reversal"]["body"], f"Reversed ruling #{ruling}: question #{self.ids['asked']} asks again.")
        doc = decisions.document(self.connection)
        self.assertIn(self.ids["asked"], [row["note"] for row in doc["decisions"]])
        [group] = [group for group in doc["rulings"] if group["session"] == "grill-session"]
        self.assertEqual([(r["note"], r["reversed"]) for r in group["rulings"]], [(ruling, True)])

    def test_a_taken_unasked_ruling_reverses_and_reopens_its_question(self):
        """sd:15856. A step a session takes unasked is a question and its answer, as `sd task note N "Taken unasked:
        ..." --kind decision --answers Q` writes them (`workflow.rule_question`). Decide lists the ruling under its
        session with those first words, and Reverse puts the question back in Decisions."""
        item = self.ids["item"]
        asked = self.note(item, "Move the merged draft to the archive?\nOption: Move it (Recommended)\nOption: Leave it",
                          kind="question")
        said = "Taken unasked: Move it. Reason: the draft merged. Cost if wrong: one moved file. Undo: git revert abc1234"
        revision = workflow.item_state(self.connection, item)["revision"]
        ruling = workflow.rule_question(self.connection, item, asked, said, who="cli", expected_revision=revision,
                                        session="a-session")["ruling"]["id"]
        [group] = [group for group in decisions.document(self.connection)["rulings"] if group["session"] == "a-session"]
        self.assertEqual([(r["note"], r["answers"], r["ruling"], r["reversed"]) for r in group["rulings"]],
                         [(ruling, asked, said, False)])
        revision = workflow.item_state(self.connection, item)["revision"]
        decisions.reverse(self.connection, item, ruling, expected_revision=revision, who="dashboard")
        doc = decisions.document(self.connection)
        self.assertIn(asked, [row["note"] for row in doc["decisions"]])
        [group] = [group for group in doc["rulings"] if group["session"] == "a-session"]
        self.assertEqual([(r["note"], r["reversed"]) for r in group["rulings"]], [(ruling, True)])

    def test_reverse_refuses_a_stale_page_a_ruling_with_no_question_and_an_open_question(self):
        ruling = self.rule(self.ids["asked"], "A pack store kind", "grill-session")
        bare = self.note(self.ids["item"], "Operator ruling (grill Q36).", kind="decision")
        old = workflow.item_state(self.connection, self.ids["item"])["revision"]
        workflow.add_item_note(self.connection, self.ids["item"], body="a later comment", who="cli")
        before = tuple(self.connection.iterdump())
        with self.assertRaises(workflow.StaleItem):
            decisions.reverse(self.connection, self.ids["item"], ruling, expected_revision=old, who="dashboard")
        revision = workflow.item_state(self.connection, self.ids["item"])["revision"]
        with self.assertRaises(workflow.WorkflowError) as refused:
            decisions.reverse(self.connection, self.ids["item"], bare, expected_revision=revision, who="dashboard")
        self.assertIn("answered no question", str(refused.exception))
        self.connection.execute("UPDATE note SET resolved_at = NULL WHERE id = ?", (self.ids["asked"],))
        self.connection.commit()
        before = tuple(self.connection.iterdump())
        revision = workflow.item_state(self.connection, self.ids["item"])["revision"]
        with self.assertRaises(workflow.WorkflowError) as refused:
            decisions.reverse(self.connection, self.ids["item"], ruling, expected_revision=revision, who="dashboard")
        self.assertIn("is open already", str(refused.exception))
        self.assertEqual(tuple(self.connection.iterdump()), before)

    def test_a_ruling_of_a_done_item_reverses_and_its_question_lists_again(self):
        """Pack sd:6329: Decisions lists a done item's open question, so its ruling reverses (sd:6281 refused it)."""
        ruling = self.rule(self.ids["asked"], "A pack store kind", "grill-session")
        self.connection.execute("UPDATE item SET status = 'done' WHERE id = ?", (self.ids["item"],))
        self.connection.commit()
        revision = workflow.item_state(self.connection, self.ids["item"])["revision"]
        state = decisions.reverse(self.connection, self.ids["item"], ruling, expected_revision=revision, who="dashboard")
        self.assertIsNone(next(n for n in state["notes"] if n["id"] == self.ids["asked"])["resolved_at"])
        self.assertIn(self.ids["asked"], [row["note"] for row in decisions.document(self.connection)["decisions"]])


class TheApproval(ScreenCase):
    """`records.move_approved` takes this page's own answer, and not one Reverse took back (pack sd:14364)."""

    RULES = records.Rules(kind="tip", prefix="pp", driver="db", stages={"inbox": "planning", "declined": "done"},
                          fields=("status",), initial="inbox", transitions=None, human_only={"decline": "declined"},
                          protected=(), unique=(), floor={})

    def setUp(self):
        super().setUp()
        self.host = workflow.capture_task(self.connection, title="Clear the tips", who="agent-1")["item"]["id"]
        self.row = records.add_row(self.connection, self.RULES, title="Old tip", who="agent-1")["id"]
        read = workflow.item_state(self.connection, self.row)["revision"]
        self.asked = writes.add_note(self.connection, self.host, "question", "Decline it?\n"
                                     f"Move to declined: {self.row}@{read[:16]}\nOption: Approve (Recommended)\nOption: Leave it")

    def move(self):
        return records.move_approved(self.connection, [self.row], self.RULES, approval=self.asked, stage="declined",
                                     who="sd store", session="agent-1")

    def answered(self, option="Approve (Recommended)"):
        revision = workflow.item_state(self.connection, self.host)["revision"]
        return decisions.request({"item": self.host, "note": self.asked, "option": option,
                                  "revision": revision})(self.connection)

    def test_the_posted_approval_moves_the_row(self):
        self.answered()
        self.assertEqual(self.move(), [self.row])
        self.assertEqual(records.get_row(self.connection, self.row)["stage"], "declined")

    def test_a_reversed_approval_moves_nothing(self):
        state = self.answered()
        decisions.reverse_request({"item": self.host, "note": state["ruling"]["id"], "revision": state["revision"]})(
            self.connection)
        with self.assertRaisesRegex(records.RecordRefused, "has no answer"):
            self.move()
        workflow.resolve_item_note(self.connection, self.asked, who="agent-1")
        with self.assertRaisesRegex(records.RecordRefused, "was reversed"):
            self.move()


class TheRoutes(BrowserSession):
    def setUp(self):
        super().setUp()
        with_built_ins(self)

    def test_reverse_goes_through_the_server_and_a_second_tap_is_stale(self):
        """Pack sd:6015: /api/decide/decisions/reverse with the item revision the page read."""
        ids = seed(self)
        revision = workflow.item_state(self.connection, ids["item"])["revision"]
        ruling = decisions.answer(self.connection, ids["item"], ids["asked"], "A pack store kind",
                                  expected_revision=revision, who="cli")["ruling"]["id"]
        self.connection.commit()
        # sd:15863: the read takes `rulings=all` for every session, and no other query.
        self.assertEqual([self.request(f"/api/decide/decisions?{query}", headers={"Cookie": self.cookie})[0]
                          for query in ("rulings=all", "rulings=some", "other=1")], [200, 400, 400])
        status, _, body = self.request("/api/decide/decisions", headers={"Cookie": self.cookie})
        row = json.loads(body)["rulings"][0]["rulings"][0]
        payload = {"item": ids["item"], "note": ruling, "revision": row["revision"]}
        status, _, state = self.post("/api/decide/decisions/reverse", payload)
        self.assertEqual(status, 200, state)
        self.assertEqual(self.post("/api/decide/decisions/reverse", payload)[0], 409)
        for bad in ({**payload, "revision": "x"}, {k: v for k, v in payload.items() if k != "note"}, {**payload, "who": 1}):
            with self.subTest(payload=bad):
                self.assertEqual(self.post("/api/decide/decisions/reverse", bad)[0], 400)


    def test_the_list_and_the_answer_go_through_the_server_and_a_second_click_is_stale(self):
        ids = seed(self)
        status, _, body = self.request("/api/decide/decisions", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200)
        row = json.loads(body)["decisions"][0]
        payload = {"item": ids["item"], "note": ids["asked"], "revision": row["revision"], "option": row["options"][1]}
        status, _, state = self.post("/api/decisions/answer", payload)
        self.assertEqual(status, 200, state)
        self.assertEqual(state["ruling"]["body"], f"Ruling on note #{ids['asked']}: Workflow database rows")
        status, _, refused = self.post("/api/decisions/answer", payload)
        self.assertEqual(status, 409)
        self.assertTrue(refused["reload"])

    def test_a_body_without_a_revision_or_option_is_refused_before_the_database_opens(self):
        ids = seed(self)
        good = {"item": ids["item"], "note": ids["asked"], "revision": "a" * 64, "option": "Red"}
        for payload in ({k: v for k, v in good.items() if k != "item"}, {k: v for k, v in good.items() if k != "revision"},
                        {**good, "revision": "x"}, {**good, "option": ""}, {**good, "note": str(ids["asked"])},
                        {**good, "item": 0}, {**good, "note": 2 ** 63}, {**good, "who": "me"},
                        {**good, "option": "x" * (decisions.ANSWER_MAX + 1)}):
            with self.subTest(payload=payload):
                self.assertEqual(self.post("/api/decisions/answer", payload)[0], 400)


def decision_row(**changes):
    return {"note": 7, "item": 3012, "title": "Dashboard v2", "repo": "/repos/system", "asked": "2026-10-08T21:00:00Z",
            "question": "Which shape?\n<b>not markup</b>", "options": ["Option lines", "Free text <i>"],
            "revision": "a" * 64, **changes}


class TheScript(unittest.TestCase):
    """decisions.js against a stand-in page: the rows it draws and the posts a click makes."""

    def run_page(self, body, answer, prefix=""):
        script = (STAND_IN + MARKUP_JS + "\nconst mk = window.markup.html;\n" + SHELL
                  + "\nANSWER = " + answer + ";\n" + prefix + PAGE_JS
                  + "\nvar R = {};\nconst click = (note, i) => ELS.decisions.listeners.click[0]({ target: { closest: s => s === 'button[data-option]'"
                    " ? { dataset: { note: String(note), option: String(i) }, closest: () => null } : null } });\n"
                  + "(async () => { try {\n(DOC_LISTENERS.DOMContentLoaded || []).forEach(f => f());\nawait flush();\n"
                  + body + "\n} catch (e) { OUT.error = String(e) + ' ' + e.stack; } })();\n"
                  + "function run() { OUT.R = R; return JSON.stringify(OUT); }\n")
        result = subprocess.run([OSASCRIPT, "-l", "JavaScript", "-e", script],
                                capture_output=True, text=True, timeout=60, check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertIsNone(out["error"])
        return out

    def test_each_decision_is_a_row_with_one_button_per_option_and_values_stay_text(self):
        doc = json.dumps({"decisions": [decision_row()]})
        out = self.run_page("R.rows = ELS.decisions.html; R.tally = ELS['decisions-tally'].html;",
                            f"(path, body) => [200, {doc}]")
        self.assertEqual(out["gets"], ["/api/decide/decisions"])
        rows = out["R"]["rows"]
        self.assertEqual(rows.count('data-option="'), 2)
        self.assertIn('data-note="7" data-option="0"', rows)
        self.assertIn('data-note="7" data-option="1"', rows)
        self.assertIn("Free text &lt;i&gt;", rows)
        self.assertIn("&lt;b&gt;not markup&lt;/b&gt;", rows)
        self.assertIn('href="/items/3012"', rows)
        self.assertIn("1 waiting", out["R"]["tally"])

    def test_the_recommendation_is_a_line_and_a_filled_button_that_posts_the_option_as_written(self):
        # sd:5306: the server names the recommended option; the page says it under the question and picks it in one press.
        doc = json.dumps({"decisions": [decision_row(options=["Leave as is", "Map it to its report (Recommended)"],
                                                     recommended=1)]})
        out = self.run_page("R.rows = ELS.decisions.html; click(7, 1); await flush();",
                            f"""(path, body) => path === '/api/decide/decisions' ? [200, {doc}]
                                : [200, {{ revision: '{"b" * 64}', ruling: {{ id: 99, kind: 'decision', body: 'x' }} }}]""")
        rows = out["R"]["rows"]
        self.assertIn('<span class="advice">Recommended: Map it to its report</span>', rows)
        self.assertIn('class="btn sm" data-note="7" data-option="1" title="Map it to its report (Recommended)"><span>Choose recommended</span>', rows)
        self.assertLess(rows.index("Choose recommended"), rows.index('class="btn quiet sm" data-note="7" data-option="0"'))
        self.assertIn('class="btn quiet sm" data-note="7" data-option="1"', rows)
        self.assertNotIn('class="tag"', rows)
        self.assertNotIn("(Recommended)</span>", rows)
        self.assertEqual(out["posts"][0][1]["option"], "Map it to its report (Recommended)")

    def test_no_recommendation_says_so_and_draws_no_button(self):
        doc = json.dumps({"decisions": [decision_row(recommended=None)]})
        rows = self.run_page("R.rows = ELS.decisions.html;", f"(path, body) => [200, {doc}]")["R"]["rows"]
        self.assertIn('<span class="advice none">No recommendation</span>', rows)
        self.assertNotIn("Choose recommended", rows)
        self.assertEqual(rows.count('data-option="'), 2)

    def test_review_batch_questions_are_one_line_that_opens_scoring(self):
        # sd:3709: a review batch's questions are counted, not listed; a failed read draws no count.
        doc = json.dumps({"decisions": [decision_row()], "review": 292})
        out = self.run_page("R.line = ELS['decisions-review'].html; R.hidden = ELS['decisions-review'].hidden; R.rows = ELS.decisions.html;",
                            f"(path, body) => [200, {doc}]")
        self.assertIn('<a href="#view=scoring">292 questions wait on Scoring</a>', out["R"]["line"])
        self.assertFalse(out["R"]["hidden"])
        self.assertEqual(out["R"]["rows"].count("<tr data-item="), 1)
        none = self.run_page("R.hidden = ELS['decisions-review'].hidden;", "(path, body) => [200, { decisions: [] }]")
        self.assertTrue(none["R"]["hidden"])
        failed = self.run_page("R.hidden = ELS['decisions-review'].hidden;", "(path, body) => [500, { error: 'locked' }]")
        self.assertTrue(failed["R"]["hidden"])

    def test_no_decisions_says_so_and_a_failed_read_says_why(self):
        empty = self.run_page("R.rows = ELS.decisions.html;", "(path, body) => [200, { decisions: [] }]")
        self.assertIn("No decision waits on you", empty["R"]["rows"])
        failed = self.run_page("R.rows = ELS.decisions.html;", "(path, body) => [500, { error: 'database is locked' }]")
        self.assertIn("Decisions could not be read: database is locked", failed["R"]["rows"])

    def test_a_click_posts_the_option_and_revision_and_the_row_says_what_was_ruled(self):
        doc = json.dumps({"decisions": [decision_row(), decision_row(note=8, options=["Yes", "No"])]})
        out = self.run_page("click(7, 1); await flush(); R.rows = ELS.decisions.html;",
                            f"""(path, body) => path === '/api/decide/decisions' ? [200, {doc}]
                                : [200, {{ revision: '{"b" * 64}', ruling: {{ id: 99, kind: 'decision', body: 'Ruling on note #7: Free text <i>' }} }}]""")
        self.assertEqual(out["posts"], [["/api/decisions/answer", {"item": 3012, "note": 7, "revision": "a" * 64, "option": "Free text <i>"}, 64]])
        rows = out["R"]["rows"]
        self.assertIn("Ruled: Free text &lt;i&gt;", rows)
        self.assertIn("note #99", rows)
        # The other decision on the same item now carries the revision the answer returned, so its click is not stale.
        out = self.run_page("click(7, 1); await flush(); click(8, 0); await flush();",
                            f"""(path, body) => path === '/api/decide/decisions' ? [200, {doc}]
                                : [200, {{ revision: '{"b" * 64}', ruling: {{ id: 99, kind: 'decision', body: 'x' }} }}]""")
        self.assertEqual(out["posts"][1], ["/api/decisions/answer", {"item": 3012, "note": 8, "revision": "b" * 64, "option": "Yes"}, 64])

    def test_a_free_text_question_is_a_text_box_whose_words_post_as_the_option(self):
        # sd:5064: a question with fewer than two Option: lines had no row; now it has a box and an Answer button.
        doc = json.dumps({"decisions": [decision_row(options=[]), decision_row(note=8, options=["Approve"])]})
        submit = ("const submit = (note, value) => ELS.decisions.listeners.submit[0]({ preventDefault() {}, target: { closest: s => s === 'form.answer'"
                  " ? { dataset: { note: String(note) }, elements: { answer: { value } } } : null } });\n")
        out = self.run_page(submit + "R.rows = ELS.decisions.html; submit(7, '  '); await flush(); submit(7, ' Keep both <b> '); await flush(); R.after = ELS.decisions.html;",
                            f"""(path, body) => path === '/api/decide/decisions' ? [200, {doc}]
                                : [200, {{ revision: '{"b" * 64}', ruling: {{ id: 99, kind: 'decision', body: 'x' }} }}]""")
        rows = out["R"]["rows"]
        self.assertEqual(rows.count('<form class="answer" data-note="'), 2)
        self.assertNotIn("data-option=", rows)
        self.assertIn('placeholder="Approve"', rows)
        self.assertIn('<button type="submit" class="btn sm">Answer</button>', rows)
        self.assertEqual(out["posts"], [["/api/decisions/answer", {"item": 3012, "note": 7, "revision": "a" * 64, "option": "Keep both <b>"}, 64]])
        self.assertIn("Ruled: Keep both &lt;b&gt;", out["R"]["after"])

    def test_a_round_cap_question_draws_its_buttons_and_a_box_for_a_mixed_ruling(self):
        """Pack sd:13858: a `free` row with options keeps its buttons and adds the answer box; its words post."""
        doc = json.dumps({"decisions": [decision_row(free=True, form="1: fix - <reason>\n2: fix - <reason>")]})
        submit = ("const submit = (note, value) => ELS.decisions.listeners.submit[0]({ preventDefault() {}, target: { closest: s => s === 'form.answer'"
                  " ? { dataset: { note: String(note) }, elements: { answer: { value } } } : null } });\n")
        out = self.run_page(submit + "R.rows = ELS.decisions.html; submit(7, '1: fix - a\\n2: reject - why'); await flush();",
                            f"""(path, body) => path === '/api/decide/decisions' ? [200, {doc}]
                                : [200, {{ revision: '{"b" * 64}', ruling: {{ id: 99, kind: 'decision', body: 'x' }} }}]""")
        rows = out["R"]["rows"]
        self.assertEqual(rows.count('data-option="'), 2)
        self.assertEqual(rows.count('<form class="answer" data-note="7"'), 1)
        # One line per blocker (pack sd:13655): a multi-line box, its placeholder the question's own lines.
        self.assertIn('<textarea id="answer-7" name="answer"', rows)
        self.assertIn('rows="2" placeholder="1: fix - &lt;reason&gt;\n2: fix - &lt;reason&gt;"', rows)
        self.assertEqual(out["posts"], [["/api/decisions/answer", {"item": 3012, "note": 7, "revision": "a" * 64,
                                                                   "option": "1: fix - a\n2: reject - why"}, 64]])

    def test_a_stale_answer_reads_the_list_again_and_says_why(self):
        doc = json.dumps({"decisions": [decision_row()]})
        out = self.run_page("click(7, 0); await flush(); R.note = ELS['decisions-note'].textContent; R.hidden = ELS['decisions-note'].hidden;",
                            f"""(path, body) => path === '/api/decide/decisions' ? [200, {doc}]
                                : [409, {{ error: 'item 3012 changed; reload it before applying this change', reload: true }}]""")
        self.assertEqual(out["gets"], ["/api/decide/decisions", "/api/decide/decisions"])
        self.assertIn("Not recorded: item 3012 changed", out["R"]["note"])
        self.assertFalse(out["R"]["hidden"])

    def test_a_refused_answer_stays_in_its_row(self):
        doc = json.dumps({"decisions": [decision_row()]})
        out = self.run_page("click(7, 0); await flush(); R.rows = ELS.decisions.html;",
                            f"""(path, body) => path === '/api/decide/decisions' ? [200, {doc}]
                                : [400, {{ error: 'note 7 offers no option Option lines' }}]""")
        self.assertEqual(out["gets"], ["/api/decide/decisions"])
        self.assertIn("Not recorded: note 7 offers no option Option lines", out["R"]["rows"])
        self.assertEqual(out["R"]["rows"].count('data-option="'), 2)


def draft_row(**changes):
    return {"item": 6361, "title": "Lead drafts <specs>", "repo": "/repos/pack", "drafted": "2026-10-26T20:00:00Z",
            "spec": "## Problem\n<b>not markup</b>", "questions": 0, "revision": "a" * 64, **changes}


class TheDraftsScript(unittest.TestCase):
    """Pack sd:6361: Drafts above the questions, one row per drafted item; Mark ready posts the status and revision."""

    run_page = TheScript.run_page

    TAP = ("const tap = (item, disabled) => ELS.drafts.listeners.click[0]({ target: { closest: s => s === 'button[data-ready]'"
           " ? { dataset: { ready: String(item) }, disabled } : null } });\n")

    def test_a_drafted_items_mark_ready_posts_status_and_revision(self):
        doc = json.dumps({"decisions": [], "drafts": [draft_row()]})
        out = self.run_page(self.TAP + "R.rows = ELS.drafts.html; R.hidden = ELS['drafts-sec'].hidden; tap(6361, false); await flush();"
                            " R.after = ELS.drafts.html;",
                            f"""(path, body) => path === '/api/decide/decisions' ? [200, {doc}] : [200, {{ revision: '{"b" * 64}' }}]""")
        self.assertEqual(out["posts"], [["/api/items/6361/status", {"status": "ready", "revision": "a" * 64}, 64]])
        rows = out["R"]["rows"]
        self.assertFalse(out["R"]["hidden"])
        self.assertIn('<button type="button" class="btn sm" data-ready="6361">Mark ready</button>', rows)
        self.assertIn("&lt;b&gt;not markup&lt;/b&gt;", rows)
        self.assertIn("Lead drafts &lt;specs&gt;", rows)
        self.assertIn("Ready", out["R"]["after"])
        self.assertNotIn("data-ready=", out["R"]["after"])

    def test_mark_ready_is_off_while_a_draft_question_is_open(self):
        doc = json.dumps({"decisions": [], "drafts": [draft_row(questions=2)]})
        out = self.run_page(self.TAP + "R.rows = ELS.drafts.html; tap(6361, true); tap(6361, false); await flush();",
                            f"(path, body) => [200, {doc}]")
        self.assertIn('data-ready="6361" disabled>Mark ready</button>', out["R"]["rows"])
        self.assertIn("2 open questions: answer below", out["R"]["rows"])
        self.assertEqual(out["posts"], [])

    def test_a_stale_mark_ready_reads_again_and_a_refusal_stays_in_its_row(self):
        doc = json.dumps({"decisions": [], "drafts": [draft_row()]})
        stale = self.run_page(self.TAP + "tap(6361, false); await flush(); R.note = ELS['decisions-note'].textContent;",
                              f"""(path, body) => path === '/api/decide/decisions' ? [200, {doc}]
                                  : [409, {{ error: 'item 6361 changed; reload it', reload: true }}]""")
        self.assertEqual(stale["gets"], ["/api/decide/decisions", "/api/decide/decisions"])
        self.assertIn("Not marked ready: item 6361 changed", stale["R"]["note"])
        refused = self.run_page(self.TAP + "tap(6361, false); await flush(); R.rows = ELS.drafts.html;",
                                f"""(path, body) => path === '/api/decide/decisions' ? [200, {doc}]
                                    : [400, {{ error: 'item 6361 has 1 open draft question(s)' }}]""")
        self.assertEqual(refused["gets"], ["/api/decide/decisions"])
        self.assertIn("Not marked: item 6361 has 1 open draft question(s)", refused["R"]["rows"])

    def test_no_draft_hides_the_group(self):
        out = self.run_page("R.hidden = ELS['drafts-sec'].hidden;", "(path, body) => [200, { decisions: [] }]")
        self.assertTrue(out["R"]["hidden"])


def ruling_group(**changes):
    return {"session": "6668b6c0-2dbb-4a22-a0f7-9975ed7dba82", "at": "2026-10-24T21:00:00+00:00", "rulings": [
        {"note": 41, "item": 6015, "title": "Decisions groups <rulings>", "repo": "/repos/pack", "state": "ready",
         "at": "2026-10-24T20:00:00+00:00", "ruling": "Group by session", "answers": 40, "question": "Group how?",
         "reversed": False, "revision": "a" * 64},
        {"note": 43, "item": 6017, "title": "Phone layout", "repo": "/repos/pack", "state": "in_progress",
         "at": "2026-10-24T21:00:00+00:00", "ruling": "Operator ruling (grill Q38).", "answers": None,
         "question": None, "reversed": False, "revision": "b" * 64}], **changes}


class TheRulingsScript(TheScript):
    """Pack sd:6015: each session's rulings as one group under Decisions; Reverse posts in one tap."""

    def test_a_session_is_one_group_with_ruling_item_and_state(self):
        doc = json.dumps({"decisions": [], "rulings": [ruling_group()]})
        out = self.run_page("R.rulings = ELS.rulings.html;", f"(path, body) => [200, {doc}]")
        rulings = out["R"]["rulings"]
        self.assertIn("Session 6668b6c0 · 2 rulings", rulings)
        self.assertIn('aria-label="Rulings of session 6668b6c0"', rulings)
        self.assertIn("Decisions groups &lt;rulings&gt;", rulings)
        self.assertIn("Group how? → <b>Group by session</b>", rulings)
        self.assertIn("in_progress", rulings)
        self.assertEqual(rulings.count('data-reverse="'), 1)
        self.assertIn('data-reverse="41"', rulings)
        self.assertIn("answered no question", rulings)

    def test_each_session_is_a_fold_and_only_the_newest_opens(self):
        # Pack sd:6017: a week held 1071 rulings in 11 sessions; on a phone only the newest session shows its rows.
        doc = json.dumps({"decisions": [], "rulings": [ruling_group(), ruling_group(session="older", at="2026-10-20T00:00:00Z")]})
        out = self.run_page("R.rulings = ELS.rulings.html;", f"(path, body) => [200, {doc}]")
        folds = re.findall(r'<details class="ruling-group"( open)?><summary', out["R"]["rulings"])
        self.assertEqual(folds, [" open", ""])

    def test_older_sessions_wait_behind_show_more_which_asks_for_every_session(self):
        # sd:15863: the first read holds the newest sessions; one press reads the rest, and Read again keeps them.
        first = json.dumps({"decisions": [], "rulings": [ruling_group()], "rulings_more": {"sessions": 3, "rulings": 40}})
        every = json.dumps({"decisions": [], "rulings_more": {"sessions": 0, "rulings": 0},
                            "rulings": [ruling_group(), ruling_group(session="older", at="2026-10-20T00:00:00Z")]})
        out = self.run_page(
            "R.first = ELS.rulings.html; ELS.rulings.listeners.click[0]({ target: { closest: s => s === 'button[data-more]'"
            " ? { disabled: false } : null } }); await flush(); await flush(); R.every = ELS.rulings.html;",
            f"(path, body) => [200, path === '/api/decide/decisions' ? {first} : {every}]")
        self.assertIn('<button type="button" class="linkbtn" data-more>Show 3 older sessions · 40 rulings</button>',
                      out["R"]["first"])
        self.assertEqual(out["gets"], ["/api/decide/decisions", "/api/decide/decisions?rulings=all"])
        self.assertNotIn("data-more", out["R"]["every"])
        self.assertEqual(len(re.findall('<details class="ruling-group"', out["R"]["every"])), 2)

    def test_reverse_posts_the_ruling_and_reads_again(self):
        doc = json.dumps({"decisions": [], "rulings": [ruling_group()]})
        out = self.run_page(
            "ELS.rulings.listeners.click[0]({ target: { closest: s => s === 'button[data-reverse]'"
            " ? { dataset: { reverse: '41' }, disabled: false } : null } }); await flush(); await flush();",
            f"(path, body) => path === '/api/decide/decisions' ? [200, {doc}] : [200, {{ revision: 'c', reversal: {{ id: 50 }} }}]")
        self.assertEqual([post[:2] for post in out["posts"]],
                         [["/api/decide/decisions/reverse", {"item": 6015, "note": 41, "revision": "a" * 64}]])
        self.assertEqual(out["gets"], ["/api/decide/decisions", "/api/decide/decisions"])


class TheAreasScript(unittest.TestCase):
    """sd:15772 on the stand-in page: Decisions lists the questions, drafts and rulings of the area the shell's Area pick
    shows; the tally and the counts beside each area stay every area's."""

    run_page = TheScript.run_page

    #: The areas /ui/sections.js names, and Decisions as the view the shell shows: a pick fires shell:view for it.
    SETUP = ("window.SHELL_AREAS = [{ id: 'personal', label: 'Personal' }, { id: 'work', label: 'Work' }];\n"
             "window.shell.view.current = () => 'decisions';\n")
    READ = ("const read = k => { R[k] = { rows: ELS.decisions.html, tally: ELS['decisions-tally'].html, drafts: ELS.drafts.html,"
            " draftsHidden: ELS['drafts-sec'].hidden, draftsTally: ELS['drafts-tally'].html, rulings: ELS.rulings.html,"
            " rulingsTally: ELS['rulings-tally'].html, n: OUT.counts.decisions, areas: JSON.stringify(OUT.areaCounts.decisions) }; };\n"
            "const area = async id => { window.shell.view.areaSet(id); await flush(); };\n")

    def doc(self):
        group = ruling_group()
        group["rulings"][0]["area"], group["rulings"][1]["area"] = "work", "personal"
        older = ruling_group(session="older-session", at="2026-10-20T00:00:00Z")
        older["rulings"] = [{**ruling, "note": ruling["note"] + 100, "area": "personal"} for ruling in older["rulings"]]
        return {"decisions": [decision_row(area="work"),
                              decision_row(note=8, item=3013, title="Paint the fence", options=["Yes", "No"], area="personal"),
                              decision_row(note=9, item=3014, title="Order the gravel", options=["Yes", "No"], area="personal")],
                "drafts": [draft_row(area="work"), draft_row(item=6362, title="A home draft", area="personal")],
                "rulings": [group, older]}

    def page(self, body, answer=None):
        return self.run_page(self.READ + body, answer or f"(path, body) => [200, {json.dumps(self.doc())}]", prefix=self.SETUP)

    def test_the_area_pick_narrows_the_questions_the_drafts_and_the_rulings(self):
        out = self.page("read('all'); await area('work'); read('work'); await area('personal'); read('personal'); await area(''); read('back');")
        every, work, personal = out["R"]["all"], out["R"]["work"], out["R"]["personal"]
        items = r'<tr data-item="(\d+)"'
        self.assertEqual(sorted(re.findall(items, every["rows"])), ["3012", "3013", "3014"])
        self.assertEqual(re.findall(items, work["rows"]), ["3012"])
        self.assertEqual(sorted(re.findall(items, personal["rows"])), ["3013", "3014"])
        self.assertEqual(out["R"]["back"], every, "All areas picked again draws what the page opened on")
        ready = r'data-ready="(\d+)"'
        self.assertEqual((re.findall(ready, every["drafts"]), re.findall(ready, work["drafts"]), re.findall(ready, personal["drafts"])),
                         (["6361", "6362"], ["6361"], ["6362"]))
        self.assertIn("<span>1 drafted</span>", work["draftsTally"])
        # A session with no ruling of the area is no group; one with some keeps those alone.
        sessions = r"Session ([\w-]+) · (\d+ rulings?)"
        self.assertEqual(re.findall(sessions, every["rulings"]), [("6668b6c0", "2 rulings"), ("older", "2 rulings")])
        self.assertEqual(re.findall(sessions, work["rulings"]), [("6668b6c0", "1 ruling")])
        self.assertIn('data-reverse="41"', work["rulings"])
        self.assertNotIn("Phone layout", work["rulings"])
        self.assertIn("<span>1 in 1 session</span>", work["rulingsTally"])
        self.assertEqual(re.findall(sessions, personal["rulings"]), [("6668b6c0", "1 ruling"), ("older", "2 rulings")])
        self.assertEqual(out["gets"], ["/api/decide/decisions"], "a pick read the list again")

    def test_the_tally_and_each_areas_count_stay_every_areas(self):
        out = self.page("read('all'); await area('work'); read('work');")
        every, work = out["R"]["all"], out["R"]["work"]
        for drawn in (every, work):
            self.assertIn('<span class="g-caution">▲ 3 waiting</span>', drawn["tally"])
            self.assertEqual(json.loads(drawn["areas"]), {"all": 3, "work": 1, "personal": 2})
        # The view's own count, as shell.view.split gives it, is of the area shown.
        self.assertEqual((every["n"], work["n"]), (3, 1))

    def test_a_ruled_question_leaves_its_areas_count(self):
        answer = (f"(path, body) => path === '/api/decide/decisions' ? [200, {json.dumps(self.doc())}]"
                  f" : [200, {{ revision: '{'b' * 64}', ruling: {{ id: 99, kind: 'decision', body: 'Ruling on note #8: Yes' }} }}]")
        out = self.page("click(8, 0); await flush(); read('ruled');", answer)
        self.assertEqual(json.loads(out["R"]["ruled"]["areas"]), {"all": 2, "work": 1, "personal": 1})
        self.assertIn("▲ 2 waiting", out["R"]["ruled"]["tally"])

    def test_an_area_with_no_question_or_draft_says_none_waits_and_hides_drafts(self):
        doc = {"decisions": [decision_row(area="personal")], "drafts": [draft_row(area="personal")], "rulings": []}
        out = self.page("await area('work'); read('work');", f"(path, body) => [200, {json.dumps(doc)}]")
        work = out["R"]["work"]
        self.assertIn("No decision waits on you.", work["rows"])
        self.assertNotIn("<tr data-item=", work["rows"])
        self.assertTrue(work["draftsHidden"])
        self.assertIn("▲ 1 waiting", work["tally"], "the tally is every area's")

    def test_decide_asks_for_the_area_pick_on_each_view_with_areas(self):
        """sd:15783: the pick narrows Ideas and Followups too; Scoring's rows carry no area."""
        script = (PLUGIN / "static" / "decide.js").read_text(encoding="utf-8")
        self.assertRegex(script, r"(?m)^window\.PAGE_AREAS = \['decisions', 'ideas', 'followups'\];$")
        self.assertLess(script.index("window.PAGE_AREAS ="), script.index("window.PAGE_VIEWS ="))


class TheAreasRead(ScreenCase):
    """sd:15772: /api/decide/decisions gives each question, draft and ruling the area of its item's repo, for the Area pick."""

    def read(self, *pages):
        with_built_ins(self)
        _, route = v2.api("/api/decide/decisions")
        with mock.patch.object(registry, "PAGES", [*v2.CORE, *pages]), mock.patch.object(places, "plugin_repos", return_value={}):
            return route.read(Read(connection=self.connection, now=NOW, path="/api/decide/decisions"))

    def seeded(self):
        """A question and a ruling on a Work repo's item, a drafted item there, and a question on an item with no repo."""
        writes.set_setting(self.connection, "dashboard.realms", "realm|work|Work|/repos/sys*\n")
        work = self.item("Notes quick capture", repo=self.repo())
        self.note(work, ASKED, kind="question")
        settled = self.note(work, "Pick a colour\nOption: Red\nOption: Blue", kind="question")
        decisions.answer(self.connection, work, settled, "Red", expected_revision=workflow.item_state(self.connection, work)["revision"],
                         who="grill-session")
        drafted = self.item("Drafted work", repo=self.repo(), status="planning")
        TheDrafts.drafted(self, drafted)
        self.note(drafted, "Draft spec:\n\n## Problem\nCaptures wait.", kind="comment", session="draft:9")
        own = self.item("Paint the fence")
        self.note(own, "Which colour?\nOption: Red\nOption: Blue", kind="question")
        self.connection.commit()
        return Page(section="Work", routes=("/wk",), html="x.html", item="sd:15772", area=Area("box", realm="work"))

    def areas(self, doc):
        return ({row["title"]: row["area"] for row in doc["decisions"]}, [row["area"] for row in doc["drafts"]],
                [ruling["area"] for group in doc["rulings"] for ruling in group["rulings"]])

    def test_each_row_carries_the_area_of_its_items_repo_and_no_repo_is_personal(self):
        page = self.seeded()
        self.assertEqual(self.areas(self.read(page)),
                         ({"Notes quick capture": "work", "Paint the fence": "personal"}, ["work"], ["work"]))

    def test_a_realm_no_plugin_page_stands_for_is_personal(self):
        self.seeded()
        self.assertEqual(self.areas(self.read()),
                         ({"Notes quick capture": "personal", "Paint the fence": "personal"}, ["personal"], ["personal"]))

    def test_the_badge_counts_every_areas_questions(self):
        page = self.seeded()
        self.assertEqual(self.read(page)["attention"]["n"], 2)


if __name__ == "__main__":
    unittest.main()
