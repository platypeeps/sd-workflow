"""Real HTTP mutations on disposable state, including refused-request readback."""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request
from unittest.mock import patch

from sd_dashboard import server
from sd_db import (
    database,
    reads,
    set_item_fields,
    upsert_repo,
    upsert_shadow,
    workflow,
    writes,
)
from sd_db.testing import patience
from support import ScreenCase


class BrowserSession(ScreenCase):
    #: Seconds one request waits for the in-process server on a quiet machine; a class whose server runs real
    #: subprocesses sets more. `patience` scales it by the load at the request (sd:6158). The server may wait out
    #: one lock for `BUSY_TIMEOUT` before it answers, so the client waits that and 10 s more: at 5 s, requests that
    #: take 0.16 s idle timed out in gates whose one-minute load read about one per core (sd:7289).
    http_timeout = database.BUSY_TIMEOUT / 1000 + 10

    def setUp(self):
        super().setUp()
        self.listening = server.build(self.path, port=0, operations_backend=getattr(self, "backend", None),
                                      fleet_backend=getattr(self, "fleet_backend", None),
                                      metrics_backend=getattr(self, "metrics_backend", None),
                                      usage_backend=getattr(self, "usage_backend", None))
        thread = threading.Thread(target=self.listening.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.listening.server_close)
        self.addCleanup(self.listening.shutdown)
        host, port = self.listening.server_address[:2]
        self.base = f"http://{host}:{port}"
        status, headers, body = self.request("/")
        self.assertEqual(status, 200)
        self.cookie = headers["Set-Cookie"].split(";", 1)[0]
        self.csrf = re.search(r'name="sd-csrf" content="([a-f0-9]+)"', body).group(1)

    def request(self, path, payload=None, *, headers=None, method=None):
        request = urllib.request.Request(self.base + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers=headers or {}, method=method)
        try:
            answer = urllib.request.urlopen(request, timeout=patience(self.http_timeout))
        except urllib.error.HTTPError as error:
            answer = error
        with answer:
            return answer.status, answer.headers, answer.read().decode()

    def post(self, path, payload, **headers):
        defaults = {"Content-Type": "application/json", "Origin": self.base,
                    "Cookie": self.cookie, "X-SD-CSRF": self.csrf,
                    "Sec-Fetch-Site": "same-origin"}
        defaults.update(headers)
        status, response_headers, body = self.request(path, payload, headers=defaults)
        return status, response_headers, json.loads(body)

    def snapshot(self):
        return tuple(self.connection.iterdump())

    def unjournalled(self):
        """The snapshot less the execution journal's holder item and the records on it (sd:5541): what a command that
        failed in the POST leaves of its own."""
        from sd_dashboard import command_journal

        db = self.connection
        db.execute("SAVEPOINT unjournalled")
        try:
            held = db.execute("SELECT id FROM item WHERE source=? AND external_id=?", command_journal.HOLDER).fetchone()
            if held:
                db.execute("DELETE FROM note WHERE item=?", held)
                db.execute("DELETE FROM item WHERE id=?", held)
            return tuple(db.iterdump())
        finally:
            db.execute("ROLLBACK TO unjournalled")
            db.execute("RELEASE unjournalled")

    def journalled(self):
        """The execution journal's records, oldest first, as (command, exit code)."""
        return [tuple(row) for row in self.connection.execute(
            "SELECT json_extract(body, '$.command'), exit_code FROM note WHERE kind='exec' ORDER BY id")]


class BrowserActions(BrowserSession):
    def test_local_health_reports_actual_schema_without_writing(self):
        import os

        from sd_db.schema import SCHEMA_VERSION

        before = self.snapshot()
        status, headers, body = self.request("/health")
        self.assertEqual(status, 200)
        result = json.loads(body)
        self.assertEqual(result["service"], "sd-dashboard")
        self.assertEqual(result["schema"], SCHEMA_VERSION)
        self.assertTrue(result["ok"])
        self.assertEqual(result["pid"], os.getpid())
        self.assertNotIn("Set-Cookie", headers)
        self.assertEqual(self.snapshot(), before)

    def test_complete_task_round_trip_has_no_external_or_repository_work(self):
        with patch("subprocess.run", side_effect=AssertionError("ordinary task called a process")):
            status, _, state = self.post("/api/items", {"title": "Book the review"})
            self.assertEqual(status, 201)
            item = state["item"]["id"]
            self.assertEqual(state["item"]["kind"], "task")
            self.assertIsNone(state["item"]["repo"])
            status, _, state = self.post(f"/api/items/{item}", {
                "revision": state["revision"], "priority": 1, "due": "2026-09-06",
                "body": "Discuss the **results**"})
            self.assertEqual(status, 200)
            status, _, state = self.post(f"/api/items/{item}/status", {
                "revision": state["revision"], "status": "in_progress"})
            self.assertEqual(status, 200)
            self.assertIn(item, [row["id"] for row in reads.today_items(self.connection, now=self.now)])
            status, _, state = self.post(f"/api/items/{item}/notes", {
                "revision": state["revision"], "body": "Bring results", "kind": "action"})
            self.assertEqual(status, 200)
            note = state["note"]["id"]
            status, _, state = self.post(f"/api/notes/{note}/resolve", {"revision": state["revision"]})
            self.assertEqual(status, 200)
            self.assertTrue(state["note"]["resolved_at"])
            status, _, state = self.post(f"/api/items/{item}/status", {
                "revision": state["revision"], "status": "done"})
            self.assertEqual(status, 200)
            self.assertEqual(reads.item_by_id(self.connection, item)["status"], "done")
            self.assertNotIn(item, [row["id"] for row in reads.today_items(self.connection, now=self.now)])
            status, _, body = self.request(f"/api/tasks/{item}", headers={"Cookie": self.cookie})
            self.assertEqual(status, 200)
            details = json.loads(body)
            self.assertEqual(details["item"]["status"], "done")
            self.assertEqual([bool(one["resolved"]) for one in details["notes"] if one["id"] == note], [True])

    def test_the_note_routes_take_and_resolve_every_kind_a_person_writes(self):
        # sd:13654: Details' Add note and Resolve post these two routes for each kind the v1 item page's forms
        # took. An open action holds Done until it is resolved; no other kind does. A question needs its
        # `Option:` lines, one per line, so the form is a textarea. A resolve sent again with the first
        # revision is refused as stale, so a replay closes nothing more.
        status, _, state = self.post("/api/items", {"title": "Hold the review"})
        item = state["item"]["id"]
        for kind in workflow.NOTE_KINDS:
            with self.subTest(kind=kind):
                text = f"A <b>{kind}</b> ünïcode?\nOption: Rows (Recommended)\nOption: Files"
                status, _, state = self.post(f"/api/items/{item}/notes", {
                    "revision": state["revision"], "body": text, "kind": kind})
                self.assertEqual((status, state["note"]["kind"], state["note"]["body"], state["note"]["resolved_at"]),
                                 (200, kind, text, None))
                note, held = state["note"]["id"], state["revision"]
                status, _, moved = self.post(f"/api/items/{item}/status", {"revision": held, "status": "done"})
                self.assertEqual(status == 400 and "has open actions" in moved["error"], kind == "action", moved)
                if status == 200:
                    status, _, moved = self.post(f"/api/items/{item}/status", {"revision": moved["revision"], "status": "ready"})
                    self.assertEqual(status, 200, moved)
                    held = moved["revision"]
                status, _, state = self.post(f"/api/notes/{note}/resolve", {"revision": held})
                self.assertEqual(status, 200, state)
                self.assertTrue(state["note"]["resolved_at"])
                status, _, again = self.post(f"/api/notes/{note}/resolve", {"revision": held})
                self.assertEqual(status, 409, again)
        for kind, body, why in (("question", "Which store?", writes.QUESTION_SHAPE),
                                ("status_change", "x", "note kind must be one of comment, action, question, decision, proposal"),
                                ("comment", " \n ", "body must not be blank")):
            with self.subTest(refused=kind):
                status, _, refused = self.post(f"/api/items/{item}/notes", {"revision": state["revision"], "body": body, "kind": kind})
                self.assertEqual((status, refused["error"]), (400, why))
        self.assertEqual(workflow.item_state(self.connection, item)["revision"], state["revision"], "a refused note wrote")

    def test_the_undo_of_a_reopen_returns_a_converted_rows_delivery(self):
        # sd:13589 review: Undo of done -> planning posts the reopen's mark back,
        # so the delivered receipt reads as proof again.
        from sd_db.progress import completion_record
        from sd_db.reads import item_by_id
        upsert_repo(self.connection, "/repos/work")
        item = self.item("A converted work row", repo="/repos/work")
        state = workflow.change_status(self.connection, item, "done", who="operator")
        shipped = "2026-01-02T03:04:05+00:00"
        delivered = {"outcome": "delivered", "item": item, "repo": "/repos/work", "at": shipped,
                     "who": "operator", "commit": "a" * 40, "verified_tip": "b" * 40,
                     "verified_ref": "refs/heads/main", "shipped_at": shipped}
        with workflow.transaction(self.connection):
            set_item_fields(self.connection, item, fields={"completion": delivered}, shipped_at=shipped)
        state = workflow.item_state(self.connection, item)
        status, _, moved = self.post(f"/api/items/{item}/status", {"revision": state["revision"], "status": "planning"})
        self.assertEqual(status, 200)
        status, _, back = self.post(f"/api/items/{item}/status", {
            "revision": moved["revision"], "status": "done", "restore": moved["left_receipt"]})
        self.assertEqual((status, back["item"]["status"]), (200, "done"))
        self.assertEqual(completion_record(item_by_id(self.connection, item)), delivered)

    def test_the_undo_of_a_move_out_of_a_park_returns_the_park_and_unpark_the_blocked_status(self):
        # sd:11275, lead review: park a blocked task, move it to Ready, Undo, Unpark. The move answers with the
        # park it left; the Undo posts it back as `restore`, so Unpark returns blocked, not ready.
        state = workflow.capture_task(self.connection, title="Wait on the vendor", who="operator")
        item = state["item"]["id"]
        status, _, state = self.post(f"/api/items/{item}/status", {"revision": state["revision"], "status": "blocked"})
        self.assertEqual(status, 200)
        status, _, state = self.post(f"/api/items/{item}", {"revision": state["revision"], "parked": True})
        self.assertEqual((status, state["item"]["status"]), (200, "parked"))
        status, _, moved = self.post(f"/api/items/{item}/status", {"revision": state["revision"], "status": "ready"})
        self.assertEqual((status, moved["item"]["status"], moved["left_park"]["from"]), (200, "ready", "blocked"))
        status, _, back = self.post(f"/api/items/{item}/status", {
            "revision": moved["revision"], "status": "parked", "restore": moved["left_park"]})
        self.assertEqual((status, back["item"]["status"]), (200, "parked"))
        self.assertNotIn("left_park", back)
        status, _, state = self.post(f"/api/items/{item}", {"revision": back["revision"], "parked": False})
        self.assertEqual((status, state["item"]["status"]), (200, "blocked"))
        status, _, refused = self.post(f"/api/items/{item}/status", {
            "revision": state["revision"], "status": "parked", "restore": {"from": "parked", "at": "t"}})
        self.assertEqual(status, 400)
        self.assertEqual(reads.item_by_id(self.connection, item)["status"], "blocked")

    def test_the_undo_of_a_done_move_from_a_park_reopens_it_parked(self):
        # sd:12301: park a task, move it to Done, Undo. Done keeps a closed park, and the Undo posts `parked`
        # from done; it must reopen the task into the park it left, not refuse that only an open item parks.
        state = workflow.capture_task(self.connection, title="Wait on the vendor", who="operator")
        item = state["item"]["id"]
        status, _, state = self.post(f"/api/items/{item}/status", {"revision": state["revision"], "status": "blocked"})
        status, _, state = self.post(f"/api/items/{item}", {"revision": state["revision"], "parked": True})
        self.assertEqual((status, state["item"]["status"]), (200, "parked"))
        status, _, closed = self.post(f"/api/items/{item}/status", {"revision": state["revision"], "status": "done"})
        self.assertEqual((status, closed["item"]["status"], closed["left_park"]["from"]), (200, "done", "blocked"))
        status, _, back = self.post(f"/api/items/{item}/status", {
            "revision": closed["revision"], "status": "parked", "restore": closed["left_park"]})
        self.assertEqual(status, 200, back)
        self.assertEqual(back["item"]["status"], "parked")
        status, _, state = self.post(f"/api/items/{item}", {"revision": back["revision"], "parked": False})
        self.assertEqual((status, state["item"]["status"]), (200, "blocked"))

    def test_completing_a_recurring_task_here_creates_its_next_occurrence(self):
        # sd:1099. The recurrence hook sits in `workflow.change_status`, and
        # this route is one of its two callers; if the route ever reaches
        # `transition` directly, this is the test that notices.
        state = workflow.capture_task(self.connection, title="Annual report", due="2026-04-30",
                                      recurrence="FREQ=YEARLY", who="operator")
        item = state["item"]["id"]
        status, _, state = self.post(f"/api/items/{item}/status", {
            "revision": state["revision"], "status": "done"})
        self.assertEqual(status, 200)
        spawned = reads.item_by_id(self.connection, state["next_occurrence"])
        self.assertEqual((spawned["due"], spawned["status"], spawned["recurrence"]),
                         ("2027-04-30", "planning", "FREQ=YEARLY"))
        self.assertIsNone(reads.item_by_id(self.connection, item)["recurrence"])

    def test_done_on_a_branch_item_with_no_merge_is_refused_by_name_and_a_reason_closes_it(self):
        # sd:2570. The library refuses the close (sd:1990's rule); the route
        # answers 400 with the sentence, not a 500, and the row stays open.
        state = workflow.capture_task(self.connection, title="Fleet work", who="operator")
        item = state["item"]["id"]
        self.connection.execute("UPDATE item SET branch = 'fleet/fixture-sd1' WHERE id = ?", (item,))
        self.connection.commit()
        revision = workflow.item_state(self.connection, item)["revision"]
        status, _, body = self.post(f"/api/items/{item}/status", {"revision": revision, "status": "done"})
        self.assertEqual(status, 400)
        self.assertIn("worked on branch fleet/fixture-sd1, and no merge of it is recorded", body["error"])
        self.assertEqual(reads.item_by_id(self.connection, item)["status"], "planning")
        status, _, state = self.post(f"/api/items/{item}/status", {
            "revision": revision, "status": "done", "reason": "superseded by another merge"})
        self.assertEqual(status, 200)
        self.assertEqual(state["item"]["status"], "done")

    def test_stale_browser_does_not_overwrite_a_newer_edit(self):
        state = workflow.capture_task(self.connection, title="Original", who="operator")
        item = state["item"]["id"]
        workflow.edit_item(self.connection, item, {"title": "From the CLI"},
                           expected_revision=state["revision"], who="operator")
        before = self.snapshot()
        status, _, result = self.post(f"/api/items/{item}", {
            "revision": state["revision"], "title": "Old tab"})
        self.assertEqual(status, 409)
        self.assertTrue(result["reload"])
        self.assertEqual(self.snapshot(), before)

    def test_each_security_failure_refuses_without_a_write(self):
        before = self.snapshot()
        for override in ({"Origin": "https://evil.invalid"}, {"Origin": ""},
                         {"Cookie": ""}, {"Cookie": "sd_session=broken"},
                         {"X-SD-CSRF": "0" * 64}, {"X-SD-CSRF": "é"},
                         {"Sec-Fetch-Site": "cross-site"},
                         {"Host": "attacker.invalid"}):
            with self.subTest(override=override):
                status, headers, _ = self.post("/api/items", {"title": "Forbidden"}, **override)
                self.assertEqual(status, 403)
                self.assertEqual(headers["Content-Security-Policy"], server.CSP)
                self.assertEqual(self.snapshot(), before)

    def test_another_apps_cookie_beside_the_session_does_not_end_it(self):
        """sd:15861: `SimpleCookie` stops at the first cookie it cannot read, and cookies ignore the port, so one cookie
        of another local app ahead of the session's read as no session: every read and save answered 403, and a reload
        did not help."""
        brace, space, name = 'other={"a":1}', "tok=a b", "bad[name]=1"
        for header in (f"{brace}; {self.cookie}", f"{space}; {self.cookie}", f"{name}; {self.cookie}",    # the session last
                       f"{self.cookie}; {brace}", f"{self.cookie}; {space}",                               # first
                       f"plain=1;{self.cookie};{brace}", f"plain=1 ;  {self.cookie} ; {space}", self.cookie):
            with self.subTest(header=header):
                self.assertEqual(self.request("/api/tasks", headers={"Cookie": header})[0], 200)
        self.assertEqual(self.post("/api/items", {"title": "Kept"}, Cookie=f"{brace}; {space}; {self.cookie}")[0], 201)
        before = self.snapshot()
        value = self.cookie.split("=", 1)[1]
        for header in (brace, space, f"{brace}; {space}", f"x{self.cookie}", f"{self.cookie}0", f"{self.cookie}.0",
                       f"other={value}", f'other="{self.cookie}"', f"{brace}; sd_session=broken", f"sd_session = {value}"):
            with self.subTest(header=header):
                self.assertEqual(self.request("/api/tasks", headers={"Cookie": header})[0], 403)
                self.assertEqual(self.post("/api/items", {"title": "Forbidden"}, Cookie=header)[0], 403)
        self.assertEqual(self.snapshot(), before)

    def test_a_session_of_another_scope_ahead_of_this_one_does_not_hide_it(self):
        """Two cookies of the session's name: the one this dashboard signed answers, wherever it sits."""
        stale = f"{server.SESSION_COOKIE}=1.{'a' * 48}.{'b' * 64}"
        for header in (f"{stale}; {self.cookie}", f"{self.cookie}; {stale}"):
            self.assertEqual(self.request("/api/tasks", headers={"Cookie": header})[0], 200, header)
        self.assertEqual(self.request("/api/tasks", headers={"Cookie": stale})[0], 403)

    def test_token_is_bound_to_the_session_not_just_a_random_header(self):
        _, headers, body = self.request("/")
        second_cookie = headers["Set-Cookie"].split(";", 1)[0]
        second_token = re.search(r'name="sd-csrf" content="([a-f0-9]+)"', body).group(1)
        self.assertNotEqual(second_token, self.csrf)
        self.assertEqual(self.post("/api/items", {"title": "Forbidden"}, Cookie=second_cookie)[0], 403)

    def test_expired_session_is_refused(self):
        with patch("sd_dashboard.server.time.time", return_value=0):
            _, headers, body = self.request("/")
        cookie = headers["Set-Cookie"].split(";", 1)[0]
        token = re.search(r'name="sd-csrf" content="([a-f0-9]+)"', body).group(1)
        self.assertEqual(self.post("/api/items", {"title": "Forbidden"},
                                  Cookie=cookie, **{"X-SD-CSRF": token})[0], 403)

    def test_invalid_fields_and_missing_revisions_leave_state_unchanged(self):
        state = workflow.capture_task(self.connection, title="Keep", who="operator")
        item = state["item"]["id"]
        before = self.snapshot()
        for path, payload in (
            ("/api/items", {"title": "x", "command": "rm -rf"}),
            ("/api/items", {"title": ""}),
            ("/api/items", {"title": "x", "priority": True}),
            (f"/api/items/{item}", {"title": "missing revision"}),
            (f"/api/items/{item}", {"revision": state["revision"], "status": "done"}),
            (f"/api/items/{item}/status", {"revision": state["revision"], "status": "made_up"}),
        ):
            self.assertEqual(self.post(path, payload)[0], 400, (path, payload))
            self.assertEqual(self.snapshot(), before)

    def test_get_action_and_other_write_verbs_do_not_write(self):
        before = self.snapshot()
        self.assertEqual(self.request("/api/items?title=must-not-create")[0], 404)
        self.assertEqual(self.request("/api/items", method="DELETE")[0], 501)
        self.assertEqual(self.snapshot(), before)

    def test_non_loopback_bind_is_refused(self):
        with self.assertRaises(ValueError):
            server.build(self.path, port=0, host="0.0.0.0")

    def test_the_item_page_holds_no_stored_text_and_sets_a_private_session(self):
        # The v2 item page is a static file its script fills from /api/tasks/<id> (sd:13654): no stored text reaches it.
        state = workflow.capture_task(self.connection, title="<script>bad</script>", body="<img onerror=bad>", who="operator")
        item = state["item"]["id"]
        status, headers, body = self.request(f"/items/{item}")
        self.assertEqual(status, 200)
        self.assertNotIn("<script>bad", body)
        self.assertNotIn("<img onerror", body)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        identifiers = re.findall(r'\bid="([^"]+)"', body)
        self.assertEqual(len(identifiers), len(set(identifiers)))

    def test_the_work_routes_are_gone_and_cancel_takes_a_writing_piece_alone(self):
        """sd:11977: `relink` went with the `work` kind, and `/cancel` is `sd work cancel`, a writing piece's."""
        upsert_repo(self.connection, "/repos/system")
        item = self.item("Work to stop", repo="/repos/system", path="original.md",
                         source="docs/work", external_id="/repos/system::docs/work/x/prd.md")
        state = workflow.item_state(self.connection, item)
        self.assertEqual(self.post(f"/api/items/{item}/relink", {
            "revision": state["revision"], "path": "archived.md"})[0], 404)
        status, _, answer = self.post(f"/api/items/{item}/cancel", {
            "revision": state["revision"], "reason": "No longer needed"})
        self.assertEqual(status, 400)
        self.assertIn("cancel is for writing pieces", answer["error"])
        self.assertEqual(workflow.item_state(self.connection, item), state)
        self.assertEqual(self.post(f"/api/items/{item}/deliver", {"revision": state["revision"]})[0], 404)

    def test_cancel_task_closes_a_task_with_its_reason_under_its_revision(self):
        # sd:3012: the Tasks page's Close is `sd task cancel`: cancel_work with task_guard, the row's revision and a reason.
        task, work = self.item("Nobody will do this", kind="task"), self.item("A report", kind="report")
        old = workflow.item_state(self.connection, task)["revision"]
        self.assertEqual(self.post(f"/api/items/{task}/cancel-task", {"revision": old})[0], 400)
        status, _, state = self.post(f"/api/items/{task}/cancel-task", {"revision": old, "reason": "Superseded"})
        self.assertEqual(status, 200)
        self.assertEqual(state["item"]["status"], "done")
        completion = json.loads(state["item"]["fields"])["completion"]
        self.assertEqual((completion["outcome"], completion["reason"]), ("cancelled", "Superseded"))
        followup = self.item("A followup", kind="followup")
        before = workflow.item_state(self.connection, followup)["revision"]
        workflow.edit_item(self.connection, followup, {"priority": 1}, who="elsewhere")
        status, _, answer = self.post(f"/api/items/{followup}/cancel-task", {"revision": before, "reason": "Stale"})
        self.assertEqual((status, answer.get("reload")), (409, True))
        self.assertEqual(workflow.item_state(self.connection, followup)["item"]["status"], "planning")
        revision = workflow.item_state(self.connection, work)["revision"]
        self.assertEqual(self.post(f"/api/items/{work}/cancel-task", {"revision": revision, "reason": "No"})[0], 400)

    def test_external_state_and_unsafe_links_do_not_control_local_progress(self):
        state = workflow.capture_task(self.connection, title="Local task", who="operator")
        item = state["item"]["id"]
        set_item_fields(self.connection, item, source="github", external_id="javascript:bad()")
        upsert_shadow(self.connection, tracker="github", url="javascript:bad()", state="open")
        external = json.loads(self.request(f"/api/tasks/{item}", headers={"Cookie": self.cookie})[2])["external"]
        self.assertEqual((external["tracker"], external["state"]), ("github", "open"))
        self.assertIn("last_success_at", external["freshness"])
        state = workflow.item_state(self.connection, item)
        status, _, state = self.post(f"/api/items/{item}/status", {
            "revision": state["revision"], "status": "done"})
        self.assertEqual(status, 200)
        self.assertEqual(state["item"]["status"], "done")
        self.assertEqual(reads.item_shadow(self.connection, item)["state"], "open")

    def test_title_only_edit_preserves_existing_priority(self):
        upsert_repo(self.connection, "/repos/system")
        item = self.item("Original", repo="/repos/system", priority=0)
        state = workflow.item_state(self.connection, item)
        status, _, state = self.post(f"/api/items/{item}", {
            "revision": state["revision"], "title": "Changed title"})
        self.assertEqual(status, 200)
        self.assertEqual(state["item"]["priority"], 0)


class Unparking(BrowserSession):
    """sd:3007: an item the nightly prune parked unparks under its revision."""

    def parked(self, **columns):
        item = self.item("Old idea", priority=4, **columns)
        writes.park(self.connection, item, who="retention")
        self.connection.commit()
        return workflow.item_state(self.connection, item)

    def details(self, item):
        status, _, body = self.request(f"/api/tasks/{item}", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def test_a_parked_item_reads_parked_with_its_revision(self):
        # The v2 Details offers Unpark on a row that reads parked (task-details.js, item.unpark).
        for kind in ("task", "idea"):
            with self.subTest(kind=kind):
                state = self.parked(kind=kind)
                details = self.details(state["item"]["id"])
                self.assertEqual(details["item"]["status"], "parked")
                self.assertEqual(details["revision"], state["revision"])

    def test_an_empty_piece_is_still_a_writing_piece(self):
        """pack sd:9324: `writing.list_pieces` reads `piece IS NOT NULL`; an idea whose piece is '' is a writing
        piece, so the edit that Unpark posts refuses: it would revive the piece without moving its file."""
        upsert_repo(self.connection, "/repos/system")
        item = self.parked(kind="idea", repo="/repos/system")["item"]["id"]
        self.connection.execute("UPDATE item SET piece = '', stage = 'drafting' WHERE id = ?", (item,))
        self.connection.commit()
        status, _, _ = self.post(f"/api/items/{item}", {
            "revision": workflow.item_state(self.connection, item)["revision"], "parked": False})
        self.assertNotEqual(status, 200)
        self.assertEqual(workflow.item_state(self.connection, item)["item"]["status"], "parked")

    def test_a_repo_less_empty_piece_still_opens_its_page(self):
        """Bundle review round 2: since sd:9324 an idea whose piece is '' reaches `writing.piece_state`, whose repo
        lookup raised before its own error handler, so the page answered 500. The v2 Details read must answer too."""
        for piece in ("", "2026/loose"):
            with self.subTest(piece=piece):
                item = self.item("Loose idea", kind="idea")
                self.connection.execute("UPDATE item SET piece = ?, stage = 'drafting' WHERE id = ?", (piece, item))
                self.connection.commit()
                self.assertEqual(self.details(item)["item"]["id"], item)

    def test_the_post_unparks_and_a_stale_revision_writes_nothing(self):
        state = self.parked(kind="task")
        item = state["item"]["id"]
        workflow.add_item_note(self.connection, item, body="Touched elsewhere", who="operator")
        before = self.snapshot()
        status, _, result = self.post(f"/api/items/{item}", {"revision": state["revision"], "parked": False})
        self.assertEqual((status, result["reload"]), (409, True))
        self.assertEqual(self.snapshot(), before)
        fresh = workflow.item_state(self.connection, item)
        status, _, result = self.post(f"/api/items/{item}", {"revision": fresh["revision"], "parked": False})
        self.assertEqual(status, 200)
        self.assertNotEqual(workflow.item_state(self.connection, item)["item"]["status"], "parked")
        self.assertIn(item, [row["id"] for row in reads.backlog_items(self.connection, now="2026-10-09T12:00:00Z")])


class TheWaitBudget(BrowserSession):
    def test_a_request_waits_longer_on_a_loaded_machine(self):
        """sd:6158: a fixed 5 s timed requests out at gate load 49-99; the budget grows with the load per core."""
        seen = []
        real = urllib.request.urlopen

        def urlopen(request, timeout):
            seen.append(timeout)
            return real(request, timeout=timeout)

        with patch("os.getloadavg", return_value=(80.0, 80.0, 80.0)), patch("os.cpu_count", return_value=16), \
                patch.object(urllib.request, "urlopen", urlopen):
            self.assertEqual(self.request("/health")[0], 200)
        self.assertEqual(seen, [self.http_timeout * 5])

    def test_a_request_outwaits_one_lock_the_server_waits_out(self):
        """sd:7289: a server statement may wait `BUSY_TIMEOUT` for a lock and still answer; on a machine whose
        load reads quiet, the client waits for that answer instead of timing out first."""
        held = database.BUSY_TIMEOUT / 1000 + 1

        def slow(*_, **__):
            def action(connection):
                time.sleep(held)
                return {"ok": True}
            return action

        with patch("os.getloadavg", return_value=(0.0, 0.0, 0.0)), patch.object(server, "action_route", slow):
            status, _, answer = self.post("/api/items", {"title": "held"})
        self.assertEqual((status, answer), (201, {"ok": True}))
        self.assertGreater(self.http_timeout, held)


class SettingAnArea(BrowserSession):
    """pack sd:8021: Task Details' Area select posts `{area}` to the item edit route, as `sd task edit
    --area` and `--clear-area` do; the Tasks rows then carry the item's own area and `area_set`."""

    def row(self, item):
        status, _, body = self.request("/api/tasks", headers={"Cookie": self.cookie, "Sec-Fetch-Site": "same-origin"})
        self.assertEqual(status, 200)
        return next(r for r in json.loads(body)["rows"] if r["id"] == item)

    def test_the_route_sets_and_clears_the_area_and_the_tasks_row_shows_it(self):
        item = self.item("Clean the gutters", kind="task")
        self.connection.commit()
        self.assertFalse(self.row(item)["area_set"])
        for area in ("home", "hoa", None):
            with self.subTest(area=area):
                state = workflow.item_state(self.connection, item)
                status, _, result = self.post(f"/api/items/{item}", {"revision": state["revision"], "area": area})
                self.assertEqual(status, 200, result)
                row = self.row(item)
                self.assertEqual(row["area_set"], area is not None)
                if area:
                    self.assertEqual(row["area"], area)
        state = workflow.item_state(self.connection, item)
        # sd:15785: any area id is taken, a plugin's too; a value that is no area id is refused.
        status, _, result = self.post(f"/api/items/{item}", {"revision": state["revision"], "area": "The Garage"})
        self.assertEqual(status, 400, result)


class AnswerRoute(BrowserSession):
    """Lead review of build/sd-13732-only at 6c84a9a99: Acknowledge posts /api/notes/N/answer, which the router's
    pattern did not take, so it answered NotFound; the page test mocked the response and missed it (sd:13740)."""

    def test_the_answer_route_acknowledges_a_closed_contribution_followup(self):
        from sd_db import contributions, workflow
        from sd_db.writes import resolve_note

        pull = "https://github.com/example/project/pull/7"
        key = "github:" + pull
        item = contributions.capture(self.connection, title="Filed", changes={"pull_url": pull}, who="operator")["item"]["id"]
        observation = {
            "complete": True, "observed_at": "2026-09-09T01:00:00+00:00",
            "operator": {"id": "1", "login": "operator"}, "author": {"id": "1", "login": "operator"},
            "repo": "example/project", "title": "Filed", "state": "open", "head": "a" * 40, "base": "b" * 40,
            "draft": False, "mergeable": "mergeable", "ci": "success", "ci_head": "a" * 40,
            "ci_ids": ["check-run:10"], "why": ["author"], "blocking_labels": [],
            "reviews": [{"id": "review:5", "actor_id": "2", "state": "CHANGES_REQUESTED",
                         "at": "2026-09-09T00:30:00+00:00"}], "events": []}
        state = contributions.observe_pull(self.connection, pull, observation,
                                           expected_revision=contributions.snapshot(self.connection, key)["revision"])
        note = state["notifications"]["review:review:5"]["note_id"]
        resolve_note(self.connection, note)
        self.connection.commit()
        revision = workflow.item_state(self.connection, item)["revision"]
        status, _, answered = self.post(f"/api/notes/{note}/answer", {"revision": revision})
        self.assertEqual(status, 200, answered)
        self.assertEqual(answered["item"]["id"], item)
        self.assertEqual(contributions.snapshot(self.connection, key)["attention"], [])

    def test_a_note_id_past_the_sqlite_range_answers_not_found(self):
        # The route's digit pattern took any length; SQLite holds 64-bit ids, so a longer one names no note.
        for number in ("9223372036854775808", "1" + "0" * 40):
            with self.subTest(number=number):
                status, _, answered = self.post(f"/api/notes/{number}/answer", {"revision": "a" * 64})
                self.assertEqual(status, 404, answered)

