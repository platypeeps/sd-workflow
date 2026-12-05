"""Move a linked Jira ticket when its sd item changes status (sd:8117)."""

from __future__ import annotations

import copy
import email.message
import http.client
import io
import json
import os
import socket
import sqlite3
import ssl
import tempfile
import unittest
import urllib.error
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from sd_db import (
    connect,
    jira_moves,
    priority_sweep,
    progress,
    shadow_jira,
    workflow,
    writes,
)
from sd_db.migrate import initialise
from sd_db.shadow_jira import _http, settings
from sd_db.shadow_sync import sync
from sd_db.writes import create_item, transition

from .test_shadow_jira import JIRA_ENV, RawServer, jira_transport

FIELDS = "?fields=status,assignee"
STATUS = {"To Do": "new", "In Progress": "indeterminate", "Done": "done", "Won't Do": "done",
          "Awaiting Release": "indeterminate", "Released to STAGE": "indeterminate",
          "Ready for Prod Release": "indeterminate"}


def refused(code: int, reason: str = "Refused", headers=None, body: bytes | None = None) -> urllib.error.HTTPError:
    fp = io.BytesIO(body) if body is not None else None
    return urllib.error.HTTPError("https://jira.example.test/x", code, reason, headers, fp)


def redirected() -> urllib.error.HTTPError:
    headers = email.message.Message()
    headers["Location"] = "https://portal.example.test/login"
    return refused(302, "Found", headers)


def certificate_error() -> ssl.SSLCertVerificationError:
    return ssl.SSLCertVerificationError(1, "certificate verify failed")


def sentence(exception: BaseException) -> str:
    """The error the real transport gives for `exception`: its classification is what these tests rest on."""
    opener = MagicMock()
    opener.open.side_effect = exception
    with patch("sd_db.shadow_jira.urllib.request.build_opener", return_value=opener):
        payload, error = _http("https://jira.example.test/rest/api/3/issue/ABC-7", {}, None)
    assert payload is None and error
    return error


def sentence_for_body(body: bytes) -> str:
    """The error the real transport gives when Jira answers 200 with `body`."""
    opener = MagicMock()
    opener.open.return_value.__enter__.return_value.read.return_value = body
    with patch("sd_db.shadow_jira.urllib.request.build_opener", return_value=opener):
        payload, error = _http("https://jira.example.test/rest/api/3/issue/ABC-7", {}, None)
    assert payload is None and error
    return error


class FakeJira:
    """A Jira of tickets by key: answers the status read, the transition list and the transition."""

    def __init__(self, tickets: dict[str, str], *, fail=None, malformed: dict[tuple[str, str], Any] | None = None):
        self.tickets = dict(tickets)
        self.fail = fail
        #: (key, "status" or "transitions") -> the answer that replaces Jira's own.
        self.malformed = malformed or {}
        self.posted: list[tuple[str, str]] = []
        #: key -> the error every request about that ticket gets.
        self.down: dict[str, str] = {}
        #: The answer to `/myself`, the account check a 404 asks for.
        self.myself: tuple[Any, str] = ({"accountId": "acct-1"}, "")
        #: key -> the ticket's assignee account; a key not here has a person on it.
        self.assignees: dict[str, str | None] = {}
        #: (key, account) for each assignment, and the error an assignment gets.
        self.assigned: list[tuple[str, str]] = []
        self.refuse_assign = ""

    def __call__(self, url, headers, body, method=None):
        if url.endswith("/rest/api/3/myself"):
            return self.myself
        key = url.split("/issue/")[1].split("/")[0].split("?")[0]
        if key in self.down:
            return None, self.down[key]
        if self.fail:
            return None, self.fail
        if url.endswith("/assignee"):
            assert method == "PUT", method
            if self.refuse_assign:
                return None, self.refuse_assign
            self.assigned.append((key, body["accountId"]))
            self.assignees[key] = body["accountId"]
            return {}, ""
        which = "status" if url.endswith(FIELDS) else "transitions" if body is None else ""
        if (key, which) in self.malformed:
            return self.malformed[key, which], ""
        if url.endswith(FIELDS):
            name = self.tickets[key]
            who = self.assignees.get(key, "acct-person")
            return {"fields": {"status": {"name": name, "statusCategory": {"key": STATUS[name]}},
                               "assignee": {"accountId": who} if who else None}}, ""
        if body is None:
            return {"transitions": [
                {"id": "11", "to": {"name": "To Do", "statusCategory": {"key": "new"}}},
                {"id": "21", "to": {"name": "In Progress", "statusCategory": {"key": "indeterminate"}}},
                {"id": "41", "to": {"name": "Won't Do", "statusCategory": {"key": "done"}}},
                {"id": "31", "to": {"name": "Done", "statusCategory": {"key": "done"}}}]}, ""
        names = {"11": "To Do", "21": "In Progress", "31": "Done", "41": "Won't Do"}
        listed = self.malformed.get((key, "transitions"))
        if isinstance(listed, dict) and isinstance(listed.get("transitions"), list):
            names.update({offer["id"]: offer["to"]["name"] for offer in listed["transitions"]
                          if isinstance(offer, dict) and isinstance(offer.get("to"), dict)})
        name = names[body["transition"]["id"]]
        if STATUS.get(name) == "done" and self.assignees.get(key, "acct-person") is None:
            # Jira refuses Done on an unassigned ticket (sd:8473: LOG-25093, LOG-25094).
            return None, "Jira returned 400 Bad Request"
        self.posted.append((key, name))
        self.tickets[key] = name
        return {}, ""


class TheMoves(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        database = Path(tmp.name) / "sd.db"
        initialise(database)
        self.db = connect(database)
        self.addCleanup(self.db.close)
        self.item = create_item(self.db, kind="task", title="linked", source="task-ref", external_id="jira:ABC-7")
        self.other = create_item(self.db, kind="task", title="not linked")

    def notes(self, item):
        return [row["body"] for row in self.db.execute(
            "SELECT body FROM note WHERE item = ? AND kind = 'comment'", (item,))]

    def test_a_status_change_moves_the_linked_ticket_once(self):
        jira = FakeJira({"ABC-7": "To Do"})
        first = jira_moves.run(self.db, jira, JIRA_ENV)
        self.assertIn("account check passed", first[0])
        self.assertEqual(jira.posted, [])
        transition(self.db, self.item, "in_progress", who="operator")
        transition(self.db, self.other, "in_progress", who="operator")
        transition(self.db, self.item, "done", who="operator")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: moved to Done"])
        # The done-category transition named Done, not the first one offered.
        self.assertEqual(jira.posted, [("ABC-7", "Done")])
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), [])

    def test_a_park_and_its_unpark_move_no_ticket(self):
        """Lead review of build/sd-3003: Unpark wrote a status note the sync read as a change, so a ticket moved
        back to To Do in Jira was moved again with no change to the work. Base parks wrote comments only."""
        jira = FakeJira({"ABC-7": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        transition(self.db, self.item, "in_progress", who="operator")
        jira_moves.run(self.db, jira, JIRA_ENV)
        jira.posted.clear()
        jira.tickets["ABC-7"] = "To Do"  # moved back by a person in Jira
        writes.park(self.db, self.item, who="operator")
        writes.unpark(self.db, self.item, who="operator")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), [])
        self.assertEqual(jira.posted, [])

    def test_a_parked_item_marked_done_moves_its_ticket_to_done(self):
        """Lead review of build/sd-3003, round 2: the park filter dropped `parked -> done`, a real close."""
        jira = FakeJira({"ABC-7": "In Progress"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        transition(self.db, self.item, "in_progress", who="operator")
        jira_moves.run(self.db, jira, JIRA_ENV)
        writes.park(self.db, self.item, who="operator")
        transition(self.db, self.item, "done", who="operator", reason="shipped -> parked by mistake")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: moved to Done"])

    def test_a_change_parked_before_the_sync_still_moves_the_ticket(self):
        """Lead review of build/sd-3003, round 2: a parked item passed `parked` to the move, which skipped it."""
        jira = FakeJira({"ABC-7": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        transition(self.db, self.item, "in_progress", who="operator")
        writes.park(self.db, self.item, who="operator")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: moved to In Progress"])

    def test_an_undo_that_restores_a_park_moves_the_ticket_back(self):
        """Lead review of build/sd-3003, round 3: Undo of a move out of a park ends in `-> parked`, a real change."""
        jira = FakeJira({"ABC-7": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        transition(self.db, self.item, "in_progress", who="operator")
        writes.park(self.db, self.item, who="operator")
        jira_moves.run(self.db, jira, JIRA_ENV)
        left = json.loads(self.db.execute("SELECT fields FROM item WHERE id=?", (self.item,)).fetchone()[0])["park"]
        transition(self.db, self.item, "planning", who="operator", unpark=True)
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: moved to To Do"])
        writes.park(self.db, self.item, who="operator", restore=left)
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: moved to In Progress"])

    def test_unparking_a_migrated_park_moves_no_ticket(self):
        """Lead review of build/sd-3003, round 3: migration 057 parks with no note, so its Unpark is no change."""
        jira = FakeJira({"ABC-7": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        transition(self.db, self.item, "in_progress", who="operator")
        jira_moves.run(self.db, jira, JIRA_ENV)
        self.db.execute("UPDATE item SET status='parked', fields=? WHERE id=?",
                        (json.dumps({"park": {"from": "in_progress", "at": "2026-11-01T00:00:00Z"}}), self.item))
        self.db.commit()
        jira.tickets["ABC-7"] = "Done"  # a teammate closed it in Jira
        jira.posted.clear()
        writes.unpark(self.db, self.item, who="operator")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), [])
        self.assertEqual(jira.posted, [])

    def test_linking_a_ticket_to_a_new_item_moves_nothing(self):
        jira = FakeJira({"ABC-7": "To Do", "ABC-9": "Done"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        create_item(self.db, kind="task", title="filed later", source="task-ref", external_id="jira:ABC-9")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), [])
        self.assertEqual(jira.posted, [])

    def test_a_ticket_already_there_and_a_blocked_item_move_nothing(self):
        jira = FakeJira({"ABC-7": "In Progress"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        transition(self.db, self.item, "in_progress", who="operator")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: already In Progress, left as it is"])
        transition(self.db, self.item, "blocked", who="operator")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: blocked moves nothing"])
        self.assertEqual(jira.posted, [])

    def test_a_ticket_in_a_release_status_is_left_when_its_item_goes_done(self):
        """sd:8215: Awaiting Release went to Done, skipping the team's release step."""
        for number, name in enumerate(("Awaiting Release", "Released to STAGE", "Ready for Prod Release"), 20):
            with self.subTest(name):
                key = f"ABC-{number}"
                item = create_item(self.db, kind="task", title=name, source="task-ref", external_id=f"jira:{key}")
                jira = FakeJira({key: name})
                self.db.execute("DELETE FROM state WHERE key = ?", (jira_moves.CURSOR,))
                jira_moves.run(self.db, jira, JIRA_ENV)
                transition(self.db, item, "done", who="operator")
                self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV),
                                 [f"jira moves: {key}: in {name}, a release status, left as it is"])
                self.assertEqual(jira.posted, [])
                self.assertEqual(self.notes(item), [])

    def test_a_ticket_in_progress_still_moves_to_done(self):
        jira = FakeJira({"ABC-7": "In Progress"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        transition(self.db, self.item, "done", who="operator")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: moved to Done"])

    def test_a_failure_is_one_note_on_the_item_and_the_cursor_moves_on(self):
        jira = FakeJira({"ABC-7": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        jira.fail = "Jira returned 400 Bad Request"
        transition(self.db, self.item, "done", who="operator")
        jira_moves.run(self.db, jira, JIRA_ENV)
        self.assertEqual(self.notes(self.item),
                         ["Jira ticket ABC-7 was not moved to match done: Jira returned 400 Bad Request"])
        jira_moves.run(self.db, jira, JIRA_ENV)
        self.assertEqual(len(self.notes(self.item)), 1)

    def test_an_unassigned_ticket_is_assigned_to_the_sync_then_moved(self):
        jira = FakeJira({"ABC-7": "To Do"})
        jira.assignees["ABC-7"] = None
        jira_moves.run(self.db, jira, JIRA_ENV)
        transition(self.db, self.item, "done", who="operator")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV),
                         ["jira moves: ABC-7: assigned to the sync's account, moved to Done"])
        self.assertEqual(jira.assigned, [("ABC-7", "acct-1")])
        self.assertEqual(jira.posted, [("ABC-7", "Done")])

    def test_an_assigned_ticket_keeps_its_assignee(self):
        jira = FakeJira({"ABC-7": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        transition(self.db, self.item, "done", who="operator")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: moved to Done"])
        self.assertEqual(jira.assigned, [])
        self.assertEqual(jira.assignees.get("ABC-7", "acct-person"), "acct-person")

    def test_a_refused_assignment_is_a_failed_move_naming_jiras_reason(self):
        jira = FakeJira({"ABC-7": "To Do"})
        jira.assignees["ABC-7"] = None
        jira.refuse_assign = sentence(refused(400, "Bad Request", body=(
            b'{"errorMessages": [], "errors": {"assignee": "User cannot be assigned issues."}}')))
        jira_moves.run(self.db, jira, JIRA_ENV)
        transition(self.db, self.item, "done", who="operator")
        jira_moves.run(self.db, jira, JIRA_ENV)
        self.assertEqual(self.notes(self.item), [
            "Jira ticket ABC-7 was not moved to match done: assigning it to the sync's account failed: "
            "Jira returned 400 Bad Request: User cannot be assigned issues."])
        self.assertEqual(jira.posted, [])

    def held_by_the_account_lookup(self, *answers):
        """sd:8293 lane round 2: the assignment's `/myself` lookup says nothing about the ticket, so every
        failure of it holds the cursor, names the assignment step, and the next run moves the ticket."""
        jira = FakeJira({"ABC-7": "To Do"})
        jira.assignees["ABC-7"] = None
        jira_moves.run(self.db, jira, JIRA_ENV)
        held = jira_moves.read_cursor(self.db)
        transition(self.db, self.item, "done", who="operator")
        queue = list(answers)

        def transport(url, headers, body, method=None):
            if url.endswith("/rest/api/3/myself") and queue:
                return queue.pop(0)
            return jira(url, headers, body, method)

        lines = jira_moves.run(self.db, transport, JIRA_ENV)
        self.assertEqual((jira_moves.read_cursor(self.db), self.notes(self.item)), (held, []))
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("jira moves: ABC-7: not moved, cursor held for the next run: "
                                            "assigning it to the sync's account: the account check failed: "),
                        lines[0])
        self.assertEqual((jira.assigned, jira.posted), ([], []))
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV),
                         ["jira moves: ABC-7: assigned to the sync's account, moved to Done"])

    def test_a_malformed_account_answer_holds_an_assignment(self):
        self.held_by_the_account_lookup(({"accountId": 3}, ""))

    def test_a_400_from_the_account_check_holds_an_assignment(self):
        self.held_by_the_account_lookup((None, sentence(refused(400, "Bad Request"))))

    def test_a_404_from_the_account_check_holds_an_assignment_though_a_reprobe_passes(self):
        self.held_by_the_account_lookup((None, sentence(refused(404, "Not Found"))))

    def test_a_503_from_the_account_check_names_the_assignment_step(self):
        self.held_by_the_account_lookup((None, sentence(refused(503, "Service Unavailable"))))

    def test_a_503_on_the_assignment_holds_the_cursor_and_names_the_step(self):
        jira = FakeJira({"ABC-7": "To Do"})
        jira.assignees["ABC-7"] = None
        jira_moves.run(self.db, jira, JIRA_ENV)
        held = jira_moves.read_cursor(self.db)
        transition(self.db, self.item, "done", who="operator")
        jira.refuse_assign = sentence(refused(503, "Service Unavailable"))
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), [
            "jira moves: ABC-7: not moved, cursor held for the next run: assigning it to the sync's account: "
            "Jira returned 503 Service Unavailable"])
        self.assertEqual((jira_moves.read_cursor(self.db), self.notes(self.item), jira.posted), (held, [], []))
        jira.refuse_assign = ""
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV),
                         ["jira moves: ABC-7: assigned to the sync's account, moved to Done"])

    def linked(self, *keys):
        return [create_item(self.db, kind="task", title=key, source="task-ref", external_id=f"jira:{key}") for key in keys]

    def held_then_moved_once(self, exception=None, *, error=None):
        jira = FakeJira({"ABC-7": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        held = jira_moves.read_cursor(self.db)
        transition(self.db, self.item, "done", who="operator")
        jira.fail = error or sentence(exception)
        lines = jira_moves.run(self.db, jira, JIRA_ENV)
        self.assertEqual(jira_moves.read_cursor(self.db), held, "a transient failure holds the cursor")
        self.assertEqual(self.notes(self.item), [], "a transient failure writes no note on the item")
        self.assertEqual(lines, [f"jira moves: ABC-7: not moved, cursor held for the next run: {jira.fail}"])
        jira.fail = None
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: moved to Done"])
        self.assertEqual(jira.posted, [("ABC-7", "Done")])
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), [])

    def test_a_503_holds_the_cursor_and_a_rerun_moves_the_ticket_once(self):
        self.held_then_moved_once(refused(503, "Service Unavailable"))

    def test_a_timeout_holds_the_cursor_and_a_rerun_moves_the_ticket_once(self):
        self.held_then_moved_once(TimeoutError("timed out"))

    def test_a_refused_connection_holds_the_cursor_and_a_rerun_moves_the_ticket_once(self):
        self.held_then_moved_once(urllib.error.URLError(ConnectionRefusedError(61, "Connection refused")))

    def test_a_dropped_connection_holds_the_cursor_and_a_rerun_moves_the_ticket_once(self):
        self.held_then_moved_once(http.client.RemoteDisconnected("closed"))

    def test_a_certificate_error_holds_the_cursor_and_a_rerun_moves_the_ticket_once(self):
        self.held_then_moved_once(urllib.error.URLError(certificate_error()))

    def test_a_refused_redirect_holds_the_cursor_and_a_rerun_moves_the_ticket_once(self):
        self.held_then_moved_once(redirected())

    def test_a_200_html_body_holds_the_cursor_and_a_rerun_moves_the_ticket_once(self):
        self.held_then_moved_once(error=sentence_for_body(b"<html>sign in to the portal</html>"))

    def test_an_expired_token_holds_the_cursor_and_a_rerun_moves_the_ticket_once(self):
        self.held_then_moved_once(refused(401, "Unauthorized"))

    def test_a_forbidden_token_holds_the_cursor_and_a_rerun_moves_the_ticket_once(self):
        self.held_then_moved_once(refused(403, "Forbidden"))

    def test_a_429_midway_keeps_the_earlier_move_and_resumes_at_the_failed_entry(self):
        jira = FakeJira({"ABC-7": "To Do", "ABC-8": "To Do", "ABC-9": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        eight, nine = self.linked("ABC-8", "ABC-9")
        for item in (self.item, eight, nine):
            transition(self.db, item, "done", who="operator")
        limit = sentence(refused(429, "Too Many Requests"))
        jira.down["ABC-8"] = limit
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV),
                         ["jira moves: ABC-7: moved to Done",
                          f"jira moves: ABC-8: not moved, cursor held for the next run: {limit}"])
        self.assertEqual(jira.posted, [("ABC-7", "Done")], "the batch stops at the failure")
        jira.down.clear()
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV),
                         ["jira moves: ABC-8: moved to Done", "jira moves: ABC-9: moved to Done"])
        self.assertEqual(jira.posted, [("ABC-7", "Done"), ("ABC-8", "Done"), ("ABC-9", "Done")])

    def test_an_item_changed_on_both_sides_of_another_item_is_handled_once(self):
        jira = FakeJira({"ABC-7": "To Do", "ABC-8": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        [eight] = self.linked("ABC-8")
        transition(self.db, self.item, "in_progress", who="operator")
        transition(self.db, eight, "done", who="operator")
        transition(self.db, self.item, "done", who="operator")
        jira.down["ABC-7"] = sentence(refused(503))
        jira_moves.run(self.db, jira, JIRA_ENV)
        self.assertEqual(jira.posted, [("ABC-8", "Done")], "entries run in the order of the note that decides them")
        jira.down.clear()
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: moved to Done"])
        self.assertEqual(jira.posted, [("ABC-8", "Done"), ("ABC-7", "Done")])

    def test_a_timed_out_transition_that_landed_is_not_posted_again(self):
        jira = FakeJira({"ABC-7": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        transition(self.db, self.item, "done", who="operator")
        timeout = sentence(TimeoutError("timed out"))

        def landed(url, headers, body):
            answer = jira(url, headers, body)
            return (None, timeout) if body is not None else answer

        jira_moves.run(self.db, landed, JIRA_ENV)
        self.assertEqual(jira.posted, [("ABC-7", "Done")])
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: already Done, left as it is"])
        self.assertEqual(jira.posted, [("ABC-7", "Done")])

    def test_a_permanent_failure_still_passes_and_notes_once(self):
        for what, error in (("400", sentence(refused(400, "Bad Request"))),
                            ("409", sentence(refused(409, "Conflict")))):
            with self.subTest(what):
                [item] = self.linked("ABC-8")
                self.addCleanup(self.db.execute, "DELETE FROM note WHERE item = ?", (item,))
                jira = FakeJira({"ABC-7": "To Do", "ABC-8": "To Do"})
                jira_moves.run(self.db, jira, JIRA_ENV)
                jira.down["ABC-8"] = error
                transition(self.db, item, "done", who="operator")
                jira_moves.run(self.db, jira, JIRA_ENV)
                self.assertEqual(self.notes(item), [f"Jira ticket ABC-8 was not moved to match done: {error}"])
                self.assertEqual(jira_moves.read_cursor(self.db),
                                 self.db.execute("SELECT MAX(id) FROM note").fetchone()[0] - 1,
                                 "the cursor passes the failure, up to the status note before this comment")
                jira_moves.run(self.db, jira, JIRA_ENV)
                self.assertEqual(len(self.notes(item)), 1)
                self.db.execute("UPDATE item SET external_id = 'jira:ABC-0' || id WHERE id = ?", (item,))

    def test_no_matching_transition_still_passes_and_notes(self):
        jira = FakeJira({"ABC-7": "To Do"}, malformed={("ABC-7", "transitions"): {"transitions": []}})
        jira_moves.run(self.db, FakeJira({"ABC-7": "To Do"}), JIRA_ENV)
        transition(self.db, self.item, "done", who="operator")
        jira_moves.run(self.db, jira, JIRA_ENV)
        self.assertEqual(self.notes(self.item),
                         ["Jira ticket ABC-7 was not moved to match done: no transition into Done is offered from To Do"])
        jira_moves.run(self.db, jira, JIRA_ENV)
        self.assertEqual(len(self.notes(self.item)), 1)

    def offering(self, *names: str) -> FakeJira:
        """A Jira whose ABC-7, in To Do, offers only these done-category destinations, ids 51 on."""
        offers = [{"id": str(51 + n), "to": {"name": name, "statusCategory": {"key": "done"}}}
                  for n, name in enumerate(names)]
        jira = FakeJira({"ABC-7": "To Do"}, malformed={("ABC-7", "transitions"): {"transitions": offers}})
        jira_moves.run(self.db, jira, JIRA_ENV)
        transition(self.db, self.item, "done", who="operator")
        return jira

    def test_wont_do_then_closed_moves_nothing_and_notes_the_offers(self):
        """Round 6 (#49630): a status category is no outcome; Won't Do must not stand in for Done."""
        jira = self.offering("Won't Do", "Closed")
        jira_moves.run(self.db, jira, JIRA_ENV)
        self.assertEqual(jira.posted, [])
        self.assertEqual(self.notes(self.item), [
            "Jira ticket ABC-7 was not moved to match done: no transition named Done is offered "
            "from To Do, and the done offers are Won't Do, Closed"])

    def test_a_lone_wont_do_moves_nothing(self):
        for name in ("Won't Do", "cancelled", "Canceled", "Rejected", "Declined", "Duplicate",
                     # Review of 525472a69: a curly apostrophe or stray spaces slipped past `lower()`.
                     "Won\u2019t Do", "Won't Do ", "  won\u2018t\u00a0 DO", "Won`t Do", " Duplicate\t"):
            with self.subTest(name):
                self.db.execute("DELETE FROM state WHERE key = ?", (jira_moves.CURSOR,))
                self.db.execute("DELETE FROM note WHERE item = ? AND kind = 'comment'", (self.item,))
                transition(self.db, self.item, "ready", who="operator")
                jira = self.offering(name)
                jira_moves.run(self.db, jira, JIRA_ENV)
                self.assertEqual(jira.posted, [])
                self.assertEqual(len(self.notes(self.item)), 1)

    def test_a_lone_completion_destination_is_chosen(self):
        jira = self.offering("Closed")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: moved to Closed"])

    def test_done_among_the_offers_is_chosen(self):
        jira = self.offering("Won't Do", "Closed", "DONE")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: moved to DONE"])

    def test_a_target_name_with_stray_spaces_is_still_the_target(self):
        jira = self.offering("Won\u2019t Do", " done ")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: moved to  done "])

    def test_a_ticket_already_wont_do_is_left_and_never_said_moved(self):
        jira = FakeJira({"ABC-7": "Won't Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        transition(self.db, self.item, "done", who="operator")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV),
                         ["jira moves: ABC-7: already Won't Do, left as it is"])
        self.assertEqual(jira.posted, [])

    def test_a_transient_failure_repeats_no_note_written_before_it(self):
        jira = FakeJira({"ABC-7": "To Do", "ABC-8": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        [eight] = self.linked("ABC-8")
        transition(self.db, self.item, "done", who="operator")
        transition(self.db, eight, "done", who="operator")
        jira.down.update({"ABC-7": sentence(refused(400, "Bad Request")), "ABC-8": sentence(refused(503))})
        jira_moves.run(self.db, jira, JIRA_ENV)
        self.assertEqual(len(self.notes(self.item)), 1)
        del jira.down["ABC-8"]
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-8: moved to Done"])
        self.assertEqual(len(self.notes(self.item)), 1, "the note before the held cursor is not written again")

    def test_a_crash_midway_repeats_no_note_written_before_it(self):
        jira = FakeJira({"ABC-7": "To Do", "ABC-8": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        [eight] = self.linked("ABC-8")
        transition(self.db, self.item, "done", who="operator")
        transition(self.db, eight, "done", who="operator")
        jira.fail = "Jira returned 400 Bad Request"
        real = workflow.add_item_note

        def fails_on_the_second(connection, item, **options):
            if item == eight:
                raise sqlite3.OperationalError("database is locked")
            return real(connection, item, **options)

        with patch.object(workflow, "add_item_note", side_effect=fails_on_the_second):
            with self.assertRaises(sqlite3.OperationalError):
                jira_moves.run(self.db, jira, JIRA_ENV)
        jira_moves.run(self.db, jira, JIRA_ENV)
        self.assertEqual((len(self.notes(self.item)), len(self.notes(eight))), (1, 1))

    def test_a_failed_account_check_holds_the_first_run(self):
        jira = FakeJira({"ABC-7": "To Do"})
        jira.myself = (None, "Jira rejected the credentials (401 Unauthorized)")
        lines = jira_moves.run(self.db, jira, JIRA_ENV)
        self.assertIn("account check failed, cursor held", lines[0])
        self.assertIsNone(jira_moves.read_cursor(self.db))

    def test_a_deleted_newest_ticket_does_not_hold_the_first_run(self):
        # Ruling #49745: the first run asks `/myself`, not one ticket, so a 404 there decides nothing.
        healthy = create_item(self.db, kind="task", title="old", source="task-ref", external_id="jira:ABC-8")
        create_item(self.db, kind="task", title="gone", source="task-ref", external_id="jira:ABC-9")
        jira = FakeJira({"ABC-7": "To Do", "ABC-8": "To Do"})
        jira.down["ABC-9"] = sentence(refused(404, "Not Found"))
        self.assertIn("account check passed", jira_moves.run(self.db, jira, JIRA_ENV)[0])
        self.assertIsNotNone(jira_moves.read_cursor(self.db))
        transition(self.db, healthy, "done", who="operator")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-8: moved to Done"])

    def test_an_unconfigured_jira_moves_nothing(self):
        self.assertEqual(jira_moves.run(self.db, FakeJira({}), {}), [])
        self.assertIsNone(jira_moves.read_cursor(self.db))

    def test_the_hourly_jira_sync_runs_the_moves(self):
        collect = jira_transport([{"issues": [], "isLast": True}])
        jira = FakeJira({"ABC-7": "To Do"})

        def transport(url, headers, body):
            return jira(url, headers, body) if "/issue/" in url else collect(url, headers, body)

        now = datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc)
        with patch.dict(os.environ, {**os.environ, **JIRA_ENV}, clear=True):
            sync(self.db, tracker="jira", now=now, runner=transport)
            transition(self.db, self.item, "done", who="operator")
            result = sync(self.db, tracker="jira", now=now, runner=transport)
        self.assertIn("shadow sync: jira moves: ABC-7: moved to Done", result.report())


    def test_a_deleted_ticket_with_a_working_token_notes_once_and_later_tickets_move(self):
        # Ruling #49587: a 404 while `/myself` answers is that one ticket's; it must not hold the rest.
        healthy, = self.linked("ABC-8")
        jira = FakeJira({"ABC-7": "To Do", "ABC-8": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        transition(self.db, self.item, "done", who="operator")
        transition(self.db, healthy, "done", who="operator")
        jira.down["ABC-7"] = sentence(refused(404, "Not Found"))
        lines = jira_moves.run(self.db, jira, JIRA_ENV)
        self.assertEqual(lines, [f"jira moves: item {self.item}: Jira ticket ABC-7 was not moved to match done: "
                                 "Jira returned 404 Not Found", "jira moves: ABC-8: moved to Done"])
        self.assertEqual(jira.posted, [("ABC-8", "Done")])
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), [])
        self.assertEqual(self.notes(self.item),
                         ["Jira ticket ABC-7 was not moved to match done: Jira returned 404 Not Found"])

    def test_a_404_with_a_failing_account_check_holds_the_cursor(self):
        jira = FakeJira({"ABC-7": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        held = jira_moves.read_cursor(self.db)
        transition(self.db, self.item, "done", who="operator")
        jira.down["ABC-7"] = sentence(refused(404, "Not Found"))
        malformed = "Jira accepted the request but named no account"
        for answer, probe in ((None, sentence(refused(503, "Service Unavailable"))),
                              (None, sentence(refused(404, "Not Found"))), ({"accountId": 3}, malformed)):
            with self.subTest(probe):
                jira.myself = (answer, "" if answer else probe)
                lines = jira_moves.run(self.db, jira, JIRA_ENV)
                self.assertEqual(lines, ["jira moves: ABC-7: not moved, cursor held for the next run: "
                                         f"Jira returned 404 Not Found; the account check failed: {probe}"])
                self.assertEqual((jira_moves.read_cursor(self.db), self.notes(self.item)), (held, []))
        del jira.down["ABC-7"]
        jira.myself = ({"accountId": "acct-1"}, "")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: moved to Done"])

    def test_a_malformed_account_answer_is_an_error_not_a_crash(self):
        for payload in ([1], 7, {"accountId": 3}):
            with self.subTest(payload):
                self.assertEqual(shadow_jira.account_id(settings(JIRA_ENV), lambda *a, answer=payload: (answer, "")),
                                 ("", "Jira accepted the request but named no account"))

    def test_a_failed_collect_runs_no_moves(self):
        jira = FakeJira({"ABC-7": "To Do"})
        broken = [False]

        def transport(url, headers, body):
            if "/issue/" in url or url.endswith("/myself"):
                return jira(url, headers, body)
            if broken[0]:
                return None, "Jira returned 404 Not Found"
            return {"issues": [], "isLast": True}, ""

        now = datetime(2026, 11, 8, 12, 0, tzinfo=timezone.utc)
        with patch.dict(os.environ, {**os.environ, **JIRA_ENV}, clear=True):
            sync(self.db, tracker="jira", now=now, runner=transport)
            held = jira_moves.read_cursor(self.db)
            transition(self.db, self.item, "done", who="operator")
            broken[0] = True
            result = sync(self.db, tracker="jira", now=now, runner=transport)
        self.assertIn("shadow sync: jira moves: not run, the collect failed; cursor held", result.report())
        self.assertEqual((jira_moves.read_cursor(self.db), jira.posted), (held, []))

    def test_a_cancelled_item_leaves_its_ticket_alone(self):
        jira = FakeJira({"ABC-7": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        progress.cancel_work(self.db, self.item, reason="nobody needs it", who="operator", guard=progress.task_guard)
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: cancelled; ticket left as it is"])
        self.assertEqual(jira.posted, [])

    def test_a_priority_sweep_closure_leaves_its_ticket_alone(self):
        jira = FakeJira({"ABC-7": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        now = datetime(2026, 11, 8, tzinfo=timezone.utc)
        self.db.execute("UPDATE item SET created_at = ? WHERE id = ?",
                        ((now - timedelta(days=priority_sweep.CLOSE_DAYS + 1)).isoformat(), self.item))
        self.db.commit()
        priority_sweep.sweep(self.db, who="sweep", now=now)
        self.assertEqual(self.db.execute("SELECT status FROM item WHERE id = ?", (self.item,)).fetchone()[0], "done")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV),
                         ["jira moves: ABC-7: closed by the priority sweep; ticket left as it is"])
        self.assertEqual(jira.posted, [])

    def test_a_reopened_cancel_moves_again_when_finished(self):
        jira = FakeJira({"ABC-7": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        progress.cancel_work(self.db, self.item, reason="nobody needs it", who="operator", guard=progress.task_guard)
        jira_moves.run(self.db, jira, JIRA_ENV)
        workflow.change_status(self.db, self.item, "in_progress", who="operator")
        workflow.change_status(self.db, self.item, "done", who="operator")
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: moved to Done"])

    def test_a_done_item_whose_fields_cannot_be_read_moves_nothing(self):
        for raw in ("{not json", "[1]", "[" * 200000):
            with self.subTest(raw=raw[:9]):
                jira = FakeJira({"ABC-7": "To Do"})
                self.db.execute("DELETE FROM state WHERE key = ?", (jira_moves.CURSOR,))
                self.db.execute("DELETE FROM note WHERE item = ? AND kind = 'comment'", (self.item,))
                self.db.execute("UPDATE item SET fields = NULL WHERE id = ?", (self.item,))
                self.db.commit()
                # A reset through `transition`, as any real move: the sync reads the last status from the notes.
                transition(self.db, self.item, "planning", who="operator")
                jira_moves.run(self.db, jira, JIRA_ENV)
                transition(self.db, self.item, "done", who="operator")
                self.db.execute("UPDATE item SET fields = ? WHERE id = ?", (raw, self.item))
                self.db.commit()
                self.assertIn("its stored fields cannot be read", jira_moves.run(self.db, jira, JIRA_ENV)[0])
                self.assertEqual(jira.posted, [])
                self.assertEqual(len(self.notes(self.item)), 1)

    def test_a_malformed_answer_fails_that_item_and_the_next_still_moves(self):
        ticket = {"name": "To Do", "statusCategory": {"key": "new"}}
        moved = {"id": "31", "to": {"name": "Done", "statusCategory": {"key": "done"}}}
        cases: list[tuple[str, Any]] = [
            ("status", [1]), ("status", None), ("status", {}), ("status", {"fields": [1]}), ("status", {"fields": "x"}),
            ("status", {"fields": {}}), ("status", {"fields": {"status": [1]}}),
            ("status", {"fields": {"status": {**ticket, "statusCategory": [1]}}}),
            ("status", {"fields": {"status": {**ticket, "statusCategory": {"key": 3}}}}),
            ("status", {"fields": {"status": {**ticket, "statusCategory": {"key": ""}}}}),
            ("status", {"fields": {"status": {"statusCategory": {"key": "new"}}}}),
            ("transitions", [1]), ("transitions", None), ("transitions", {}), ("transitions", {"transitions": 5}),
            ("transitions", {"transitions": "abc"}), ("transitions", {"transitions": [1]}),
            ("transitions", {"transitions": [{"id": "31"}]}), ("transitions", {"transitions": [{"id": "31", "to": 1}]}),
            ("transitions", {"transitions": [{"id": "31", "to": {"name": "Done", "statusCategory": [1]}}]}),
            ("transitions", {"transitions": [{"id": "31", "to": {"name": None, "statusCategory": {"key": "done"}}}]}),
            ("transitions", {"transitions": [{"to": moved["to"]}]}),
            ("transitions", {"transitions": [{"id": None, "to": moved["to"]}]}),
            ("transitions", {"transitions": [moved, 1]}),
        ]
        healthy = create_item(self.db, kind="task", title="linked too", source="task-ref", external_id="jira:ABC-8")
        for which, answer in cases:
            with self.subTest(which=which, answer=answer):
                jira = FakeJira({"ABC-7": "To Do", "ABC-8": "To Do"}, malformed={("ABC-7", which): answer})
                self.db.execute("DELETE FROM state WHERE key = ?", (jira_moves.CURSOR,))
                self.db.execute("DELETE FROM note WHERE item = ? AND kind = 'comment'", (self.item,))
                self.db.commit()
                for each in (self.item, healthy):
                    transition(self.db, each, "planning", who="operator")
                jira_moves.run(self.db, jira, JIRA_ENV)
                held = jira_moves.read_cursor(self.db)
                transition(self.db, self.item, "done", who="operator")
                transition(self.db, healthy, "done", who="operator")
                lines = jira_moves.run(self.db, jira, JIRA_ENV)
                self.assertEqual(jira.posted, [("ABC-8", "Done")])
                self.assertEqual(lines[-1], "jira moves: ABC-8: moved to Done")
                self.assertEqual(len(self.notes(self.item)), 1)
                self.assertGreater(jira_moves.read_cursor(self.db), held)

    def test_a_malformed_account_answer_holds_the_first_run(self):
        for answer in ([1], None, {}, {"accountId": 3}, {"accountId": ""}):
            with self.subTest(answer=answer):
                jira = FakeJira({"ABC-7": "To Do"})
                jira.myself = (answer, "")
                lines = jira_moves.run(self.db, jira, JIRA_ENV)
                self.assertIn("account check failed, cursor held", lines[0])
                self.assertIsNone(jira_moves.read_cursor(self.db))

    def test_a_crash_before_the_cursor_write_moves_no_ticket_twice(self):
        jira = FakeJira({"ABC-7": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        transition(self.db, self.item, "done", who="operator")
        with patch.object(jira_moves, "_write_cursor", side_effect=sqlite3.OperationalError("disk I/O error")):
            with self.assertRaises(sqlite3.OperationalError):
                jira_moves.run(self.db, jira, JIRA_ENV)
        self.assertEqual(jira.posted, [("ABC-7", "Done")])
        self.assertEqual(jira_moves.run(self.db, jira, JIRA_ENV), ["jira moves: ABC-7: already Done, left as it is"])
        self.assertEqual(jira.posted, [("ABC-7", "Done")])

    def test_a_failed_note_write_holds_the_cursor_and_the_next_run_says_it(self):
        jira = FakeJira({"ABC-7": "To Do"})
        jira_moves.run(self.db, jira, JIRA_ENV)
        held = jira_moves.read_cursor(self.db)
        jira.fail = "Jira returned 400 Bad Request"
        transition(self.db, self.item, "done", who="operator")
        with patch.object(workflow, "add_item_note", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                jira_moves.run(self.db, jira, JIRA_ENV)
        self.assertEqual(jira_moves.read_cursor(self.db), held)
        jira_moves.run(self.db, jira, JIRA_ENV)
        self.assertEqual(len(self.notes(self.item)), 1)


#: Every shape a JSON value can take, at its extremes, and a Python nest deeper than any answer.
JUNK: list[Any] = [None, True, False, 0, -1, 2**70, 1e308, float("inf"), float("nan"), 5e-324, "", "x", [], [1], [[]],
                   {}, {"a": 1}, {"statusCategory": 1}, {"key": []}]
DEEP: list[Any] = []
for _ in range(200):
    DEEP = [DEEP]
JUNK.append(DEEP)
STATUS_ANSWER: dict[str, Any] = {"fields": {"status": {"name": "To Do", "statusCategory": {"key": "new"}},
                                            "assignee": {"accountId": "acct-person"}}}
TRANSITIONS_ANSWER: dict[str, Any] = {"transitions": [
    {"id": "11", "to": {"name": "To Do", "statusCategory": {"key": "new"}}},
    {"id": "31", "to": {"name": "Done", "statusCategory": {"key": "done"}}}]}


def paths(node: Any, at: tuple = ()) -> Iterator[tuple]:
    """Every position in a JSON tree, the root included."""
    yield at
    if isinstance(node, dict):
        for key, value in node.items():
            yield from paths(value, (*at, key))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from paths(value, (*at, index))


def replaced(tree: Any, at: tuple, value: Any) -> Any:
    if not at:
        return value
    tree = copy.deepcopy(tree)
    node = tree
    for step in at[:-1]:
        node = node[step]
    node[at[-1]] = value
    return tree


def scripted(answers: dict[str, Any], posted: list[dict]):
    """A transport that gives `answers` and records each transition body it is sent."""

    def transport(url, headers, body, method=None):
        if url.endswith("/rest/api/3/myself"):
            return {"accountId": "acct-1"}, ""
        if url.endswith("/assignee"):
            return {}, ""
        if body is not None:
            posted.append(body)
            return {}, ""
        return answers["status" if url.endswith(FIELDS) else "transitions"], ""

    return transport


class ThePropertyOfTheAnswers(unittest.TestCase):
    def test_junk_at_any_position_is_a_result_or_a_value_error(self):
        config = settings(JIRA_ENV)
        for status in ("done", "planning", "in_progress"):
            for which, tree in (("status", STATUS_ANSWER), ("transitions", TRANSITIONS_ANSWER)):
                for at in paths(tree):
                    for junk in JUNK:
                        answers = {"status": STATUS_ANSWER, "transitions": TRANSITIONS_ANSWER, which: replaced(tree, at, junk)}
                        posted: list[dict] = []
                        transport = scripted(answers, posted)
                        with self.subTest(status=status, which=which, at=at, junk=repr(junk)[:20]):
                            try:
                                said = jira_moves.move(config, "ABC-7", status, transport)
                            except ValueError:
                                self.assertEqual(posted, [])
                            else:
                                self.assertIsInstance(said, str)
                                for body in posted:
                                    self.assertRegex(body["transition"]["id"], r"\S")


class TheFailureClasses(unittest.TestCase):
    def test_the_transport_marks_what_a_later_run_can_retry(self):
        transient = [redirected(), refused(300), refused(304), certificate_error(), ssl.SSLError(1, "handshake failed"),
                     urllib.error.URLError(certificate_error()), urllib.error.URLError(ssl.SSLError(1, "handshake failed")),
                     http.client.InvalidURL("bad"), urllib.error.URLError(http.client.InvalidURL("bad")),
                     urllib.error.URLError(ValueError("bad")), ValueError("before any answer"), RecursionError(),
                     refused(401), refused(403), refused(429), refused(500), refused(502), refused(503), refused(504), refused(404), TimeoutError("timed out"),
                     socket.gaierror(8, "no such host"), ConnectionResetError(54, "reset"),
                     urllib.error.URLError(ConnectionRefusedError(61, "refused")), urllib.error.URLError("timed out"),
                     http.client.RemoteDisconnected("closed"), http.client.IncompleteRead(b""),
                     http.client.BadStatusLine("x"), urllib.error.URLError(http.client.RemoteDisconnected("closed"))]
        permanent = [refused(400), refused(409), refused(422)]
        for exception, wanted in [(e, True) for e in transient] + [(e, False) for e in permanent]:
            with self.subTest(repr(exception)):
                self.assertIs(isinstance(sentence(exception), shadow_jira.Transient), wanted)

    def test_a_400_names_jiras_reason(self):
        body = (b'{"errorMessages": ["Transition failed."],'
                b' "errors": {"assignee": "Field Assignee is required"}}')
        said = sentence(refused(400, "Bad Request", body=body))
        self.assertEqual(said, "Jira returned 400 Bad Request: Transition failed.; Field Assignee is required")
        self.assertNotIsInstance(said, shadow_jira.Transient)

    def test_a_400_whose_body_is_not_jira_json_names_the_code_alone(self):
        for body in (b"<html>no</html>", b"[1]", b'{"errors": 5}', b"", b"[" * 200000):
            with self.subTest(body[:12]):
                self.assertEqual(sentence(refused(400, "Bad Request", body=body)), "Jira returned 400 Bad Request")

    def test_a_404_is_marked_as_not_found(self):
        # `jira_moves` asks for the account check on this mark alone, never on the text.
        self.assertIsInstance(sentence(refused(404, "Not Found")), shadow_jira.NotFound)
        for exception in (refused(403), refused(429), refused(503)):
            with self.subTest(repr(exception)):
                self.assertNotIsInstance(sentence(exception), shadow_jira.NotFound)

    def test_a_body_that_is_not_json_says_nothing_about_one_ticket(self):
        for body in (b"<html>not json</html>", b"\xff\xfe", b"[" * 200000):
            with self.subTest(body[:12]):
                self.assertIsInstance(sentence_for_body(body), shadow_jira.Transient)

    def test_json_of_the_wrong_shape_is_an_answer_and_not_a_failed_request(self):
        for body, wanted in ((b"[]", []), (b"7", 7), (b'{"a": 1}', {"a": 1})):
            with self.subTest(body):
                opener = MagicMock()
                opener.open.return_value.__enter__.return_value.read.return_value = body
                with patch("sd_db.shadow_jira.urllib.request.build_opener", return_value=opener):
                    self.assertEqual(_http("https://jira.example.test/x", {}, None), (wanted, ""))


class TheEmptyAnswer(unittest.TestCase):
    def test_a_204_with_no_body_is_an_empty_payload(self):
        server = RawServer(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n")
        self.addCleanup(server.close)
        self.assertEqual(_http(server.url + "/rest/api/3/issue/ABC-7/transitions", {}, {"transition": {}}), ({}, ""))

    def test_an_empty_body_where_json_is_required_is_a_transient_failure(self):
        # Review: only the transition's 204 may be empty; an empty 200 to a read is no answer, so it holds the cursor.
        cases = [(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n", None),
                 (b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\n \r\n", None),
                 (b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\n\r\n", None),
                 (b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n", {"transition": {}})]
        for reply, body in cases:
            with self.subTest(reply=reply[:16], post=body is not None):
                server = RawServer(reply)
                self.addCleanup(server.close)
                payload, error = _http(server.url + "/rest/api/3/issue/ABC-7/transitions", {}, body)
                self.assertIsNone(payload)
                self.assertIsInstance(error, shadow_jira.Transient)

    def test_a_nest_too_deep_to_parse_is_a_failed_request(self):
        deep = b"[" * 200000
        server = RawServer(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(deep) + deep)
        self.addCleanup(server.close)
        self.assertEqual(_http(server.url + "/rest/api/3/issue/ABC-7", {}, None),
                         (None, "the request to Jira failed: RecursionError"))


if __name__ == "__main__":
    unittest.main()
