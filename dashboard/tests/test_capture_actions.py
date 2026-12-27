"""Capture context preserves identity, revision and the existing action boundary."""

import json
from unittest.mock import patch

from sd_db import reads, upsert_repo, workflow, writes
from test_workflow_actions import BrowserSession


class CaptureActions(BrowserSession):
    def test_context_is_read_only_and_exposes_only_selected_identity(self):
        first = workflow.capture_task(self.connection, title="Same title", body="Private details", who="operator")
        second = workflow.capture_task(self.connection, title="Same title", who="operator")
        first = workflow.add_item_note(self.connection, first["item"]["id"], body="Private note", who="operator")
        before = self.snapshot()
        status, headers, body = self.request(f"/api/items/{first['item']['id']}/capture-context")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        context = json.loads(body)
        self.assertEqual(set(context), {"item", "revision"})
        self.assertEqual(context["item"], {key: first["item"][key]
                         for key in ("id", "title", "kind", "status", "repo")})
        self.assertEqual(context["revision"], first["revision"])
        self.assertNotEqual(context["item"]["id"], second["item"]["id"])
        self.assertNotIn("Private", body)
        self.assertEqual(self.snapshot(), before)

    def test_the_capture_repo_list_names_every_registered_repo_and_writes_nothing(self):
        # sd:3521: the capture box's repo picker reads this list; a page's repo default resolves against it.
        upsert_repo(self.connection, "/repos/two")
        upsert_repo(self.connection, "/repos/one")
        before = self.snapshot()
        status, headers, body = self.request("/api/capture-repos")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(json.loads(body), {"repos": [{"path": "/repos/one", "name": "one"}, {"path": "/repos/two", "name": "two"}]})
        self.assertEqual(self.request("/api/capture-repos?all=1")[0], 404)
        self.assertEqual(self.snapshot(), before)

    def test_a_capture_files_its_repo_and_priority(self):
        upsert_repo(self.connection, "/repos/one")
        status, _, result = self.post("/api/items", {"title": "Here", "priority": 3, "repo": "/repos/one"})
        self.assertEqual(status, 201)
        self.assertEqual((result["item"]["priority"], result["item"]["repo"]), (3, "/repos/one"))

    def test_a_capture_with_an_area_files_the_item_as_that_areas_own(self):
        """A capture typed on an area's page with no repo is that area's, the row `sd task add --area` writes."""
        status, _, result = self.post("/api/items", {"title": "Clean the gutters", "area": "home"})
        self.assertEqual(status, 201)
        self.assertEqual((result["item"]["kind"], result["item"]["repo"], workflow.item_area(result["item"])), ("task", None, "home"))
        self.assertEqual(result, workflow.item_state(self.connection, result["item"]["id"]))
        parent = workflow.capture_task(self.connection, title="The parent", who="operator")["item"]["id"]
        status, _, result = self.post("/api/items", {"title": "Call the roofer", "kind": "followup", "followup_of": parent, "area": "home"})
        self.assertEqual(status, 201)
        self.assertEqual((result["item"]["kind"], json.loads(result["item"]["fields"])), ("followup", {"followup_of": parent, "area": "home"}))
        # No area, or a null one as a serialised optional field arrives: filed as before, with no area of its own.
        for payload in ({"title": "Plain"}, {"title": "Plain", "area": None}):
            with self.subTest(payload=payload):
                status, _, result = self.post("/api/items", payload)
                self.assertEqual((status, workflow.item_area(result["item"]), result["item"]["fields"]), (201, None, None))

    def test_an_area_that_is_no_area_id_or_rides_on_a_ref_is_refused_and_files_nothing(self):
        upsert_repo(self.connection, "/repos/one")
        before = self.snapshot()
        for payload, words in (
            ({"title": "x", "area": "all"}, "area must be an area id"),
            ({"title": "x", "area": "Home Chores"}, "area must be an area id"),
            ({"title": "x", "area": 7}, "area must be an area id"),
            ({"title": "x", "kind": "followup", "area": "all"}, "area must be an area id"),
            ({"title": "x", "area": "home", "ref": "github:example/project#12"}, "An area goes with a capture that names no ref."),
            ({"title": "x", "area": "home", "repo": "/repos/one", "ref": "broken:row", "build": True}, "Build on capture takes"),
        ):
            with self.subTest(payload=payload):
                status, _, result = self.post("/api/items", payload)
                self.assertEqual(status, 400)
                self.assertIn(words, result["error"])
        self.assertEqual(self.snapshot(), before)

    def test_a_capture_with_a_ref_files_it_as_sd_task_add_ref_does(self):
        """sd:4840: Today's issue intake files an item under `github:<owner>/<repo>#N`, the row `sd task add --ref` writes."""
        upsert_repo(self.connection, "/repos/one")
        status, _, result = self.post("/api/items", {"title": "Crash", "repo": "/repos/one",
                                                     "ref": "github:example/project#12"})
        self.assertEqual(status, 201)
        row = self.connection.execute("SELECT source, external_id, kind, repo FROM item WHERE id = ?",
                                      (result["item"]["id"],)).fetchone()
        self.assertEqual(tuple(row), ("task-ref", "github:example/project#12", "task", "/repos/one"))

    def test_a_ref_another_item_carries_is_refused_and_writes_nothing(self):
        upsert_repo(self.connection, "/repos/one")
        self.assertEqual(self.post("/api/items", {"title": "First", "ref": "github:example/project#12"})[0], 201)
        before = self.snapshot()
        status, _, result = self.post("/api/items", {"title": "Again", "ref": "github:example/project#12"})
        self.assertEqual(status, 400)
        self.assertIn("already carries", result["error"])
        self.assertEqual(self.snapshot(), before)

    def test_a_dependabot_ref_reuses_its_open_item_and_files_anew_after_done(self):
        """sd:6685: Health's Fix files `dependabot:<owner>/<repo>` once while that item is open, and queues no draft."""
        upsert_repo(self.connection, "/repos/one")
        body = {"title": "Dependabot: 2 open alerts", "repo": "/repos/one", "ref": "dependabot:example/project"}
        status, _, first = self.post("/api/items", body)
        self.assertEqual(status, 201)
        status, _, again = self.post("/api/items", body)
        self.assertEqual((status, again["item"]["id"]), (201, first["item"]["id"]))
        self.assertEqual(self.connection.execute("SELECT count(*) FROM build").fetchone()[0], 0)
        workflow.change_status(self.connection, first["item"]["id"], "done", who="operator",
                               expected_revision=again["revision"])
        status, _, later = self.post("/api/items", body)
        self.assertEqual(status, 201)
        self.assertNotEqual(later["item"]["id"], first["item"]["id"])
        self.assertEqual(writes.item_by_external(self.connection, "task-ref", "dependabot:example/project")["id"],
                         later["item"]["id"])

    def test_a_doctor_ref_files_in_the_system_repo_once_and_reuses_the_open_item(self):
        """pack sd:6684: Fix on a doctor row files its finding in the system repo, or reuses the open item that has it."""
        upsert_repo(self.connection, "/repos/system")
        with patch.dict("os.environ", {"SYSTEM_TOOLS_ROOT": "/repos/system"}):
            status, _, first = self.post("/api/items", {"title": "brew is old", "body": "Doctor: WARN brew is old",
                                                        "ref": "doctor:0123456789ab"})
            self.assertEqual(status, 201)
            row = self.connection.execute("SELECT source, external_id, repo FROM item WHERE id = ?",
                                          (first["item"]["id"],)).fetchone()
            self.assertEqual(tuple(row), ("task-ref", "doctor:0123456789ab", "/repos/system"))
            again = self.post("/api/items", {"title": "brew is old", "ref": "doctor:0123456789ab"})[2]
            self.assertEqual(again["item"]["id"], first["item"]["id"])
            # A done item does not hold the finding: the next Fix files a new one, which takes the ref.
            workflow.change_status(self.connection, first["item"]["id"], "done", who="operator")
            third = self.post("/api/items", {"title": "brew is old", "ref": "doctor:0123456789ab"})[2]
            self.assertNotEqual(third["item"]["id"], first["item"]["id"])
            self.assertEqual(writes.item_by_external(self.connection, "task-ref", "doctor:0123456789ab")["id"],
                             third["item"]["id"])

    def test_a_ref_that_is_not_a_github_issue_or_on_a_followup_is_refused(self):
        before = self.snapshot()
        for payload in ({"title": "x", "ref": "job:repo-sync:42"}, {"title": "x", "ref": "github:example/project#0"},
                        {"title": "x", "ref": "github:example#1"}, {"title": "x", "ref": 12},
                        {"title": "x", "ref": "github:example/project#1 "},
                        {"title": "x", "kind": "followup", "ref": "github:example/project#1"}):
            with self.subTest(payload=payload):
                self.assertEqual(self.post("/api/items", payload)[0], 400)
        self.assertEqual(self.snapshot(), before)

    def test_all_note_kinds_attach_to_selected_parent_without_creating_tasks(self):
        upsert_repo(self.connection, "/repos/one")
        upsert_repo(self.connection, "/repos/two")
        first = workflow.capture_task(self.connection, title="Same title", repo="/repos/one", who="operator")
        second = workflow.capture_task(self.connection, title="Same title", repo="/repos/two", who="operator")
        item = second["item"]["id"]
        count = self.connection.execute("SELECT count(*) FROM item").fetchone()[0]
        for kind in workflow.NOTE_KINDS:
            with self.subTest(kind=kind):
                status, _, body = self.request(f"/api/items/{item}/capture-context")
                self.assertEqual(status, 200)
                context = json.loads(body)
                body = f"Captured {kind}"
                if kind == "question":
                    status, _, result = self.post(f"/api/items/{item}/notes", {
                        "revision": context["revision"], "kind": kind, "body": body})
                    self.assertEqual(status, 400)
                    self.assertIn("Option:", result["error"])
                    body += "\nOption: Keep (Recommended)\nOption: Drop"
                status, _, result = self.post(f"/api/items/{item}/notes", {
                    "revision": context["revision"], "kind": kind, "body": body})
                self.assertEqual(status, 200)
                self.assertEqual(result["note"]["item"], item)
                self.assertEqual(result["note"]["kind"], kind)
                self.assertEqual(result["item"], second["item"])
        self.assertEqual(self.connection.execute("SELECT count(*) FROM item").fetchone()[0], count)
        self.assertEqual(workflow.item_state(self.connection, first["item"]["id"]), first)
        self.assertEqual([row["kind"] for row in reads.open_followups(self.connection)], ["action"])

    def test_changed_parent_or_note_refuses_captured_revision_without_writes(self):
        for change in ("title", "note"):
            with self.subTest(change=change):
                state = workflow.capture_task(self.connection, title="Original", who="operator")
                item = state["item"]["id"]
                status, _, body = self.request(f"/api/items/{item}/capture-context")
                self.assertEqual(status, 200)
                revision = json.loads(body)["revision"]
                if change == "title":
                    workflow.edit_item(self.connection, item, {"title": "Changed elsewhere"}, who="operator")
                else:
                    workflow.add_item_note(self.connection, item, body="Concurrent note", who="operator")
                before = self.snapshot()
                status, _, result = self.post(f"/api/items/{item}/notes", {
                    "revision": revision, "kind": "action", "body": "Old selection"})
                self.assertEqual(status, 409)
                self.assertTrue(result["reload"])
                self.assertEqual(self.snapshot(), before)

    def test_a_claim_note_is_held_to_the_check_the_command_makes(self):
        """sd:15882: the note route wrote a second `claimed:` note one minute after another session's, which
        `sd task note` refuses for 24 h."""
        item = workflow.capture_task(self.connection, title="Alert", who="operator")["item"]["id"]

        def claim():
            context = json.loads(self.request(f"/api/items/{item}/capture-context")[2])
            status, _, result = self.post(f"/api/items/{item}/notes", {
                "revision": context["revision"], "kind": "comment", "body": "Claimed: mine"})
            return status, result.get("error", "")

        workflow.add_item_note(self.connection, item, body="claimed: triaging", who="alex", session="session-first")
        before = self.snapshot()
        status, error = claim()
        self.assertEqual(status, 400)
        self.assertIn("session-first claimed it", error)
        self.assertEqual(self.snapshot(), before)
        self.connection.execute("UPDATE note SET timestamp = '2026-01-01T00:00:00+00:00' WHERE item = ?", (item,))
        self.assertEqual(claim(), (200, ""), "a claim past 24 h holds nothing")

    def test_note_does_not_reactivate_a_completed_parent(self):
        # A done item holds no park since sd:11275: done ends it.
        state = workflow.capture_task(self.connection, title="Archived context", who="operator")
        item = state["item"]["id"]
        self.connection.execute("UPDATE item SET status='done' WHERE id=?", (item,))
        state = workflow.item_state(self.connection, item)
        status, _, body = self.request(f"/api/items/{item}/capture-context")
        self.assertEqual(status, 200)
        context = json.loads(body)
        self.assertEqual(context["item"]["status"], "done")
        status, _, result = self.post(f"/api/items/{item}/notes", {
            "revision": context["revision"], "kind": "action", "body": "Retained for later"})
        self.assertEqual(status, 200)
        self.assertEqual(result["item"], state["item"])
        self.assertEqual(reads.open_followups(self.connection), [])

    def test_missing_invalid_contexts_and_notes_are_refused_without_writes(self):
        before = self.snapshot()
        for identity in ("999999", "0", "-1", "nope", "01", "9223372036854775808", "1" * 100):
            with self.subTest(identity=identity):
                self.assertEqual(self.request(f"/api/items/{identity}/capture-context")[0], 404)
        self.assertEqual(self.request("/api/items/1/capture-context?revision=fake")[0], 404)
        self.assertEqual(self.post("/api/items/999999/notes", {
            "revision": "0" * 64, "kind": "action", "body": "Missing"})[0], 404)
        self.assertEqual(self.post("/api/items/1/notes", {"kind": "action", "body": "No revision"})[0], 400)
        self.assertEqual(self.snapshot(), before)

    def test_context_uses_existing_host_boundary_and_notes_keep_csrf_boundary(self):
        state = workflow.capture_task(self.connection, title="Keep", who="operator")
        item = state["item"]["id"]
        before = self.snapshot()
        status, _, _ = self.request(f"/api/items/{item}/capture-context", headers={"Host": "evil.invalid"})
        self.assertEqual(status, 403)
        self.assertEqual(self.post(f"/api/items/{item}/notes", {
            "revision": state["revision"], "kind": "action", "body": "Denied"},
            **{"X-SD-CSRF": "0" * 64})[0], 403)
        self.assertEqual(self.snapshot(), before)


class FollowupItemCapture(BrowserSession):
    """sd:719 step 6a: the form files a followup ITEM through the write `sd task add --kind followup` makes.

    The pack's verb is `workflow.capture_task` and then the library's own
    `writes.set_item_fields(kind="followup")` inside one transaction
    (`lib/sd_pack/sd_work.py::_capture` at a7572f14); the control here calls the
    same two functions. The note-kind path is untouched: `followup` on
    `/api/items/<id>/notes` is still a note.
    """

    def test_a_followup_item_is_filed_with_the_cli_write_and_linked_to_its_parent(self):
        upsert_repo(self.connection, "/repos/one")
        parent = workflow.capture_task(self.connection, title="The parent", repo="/repos/one", who="operator")
        parent_id = parent["item"]["id"]
        notes = len(reads.item_notes(self.connection, parent_id))
        followups = list(reads.open_followups(self.connection))
        with patch("sd_db.writes.set_item_fields", wraps=writes.set_item_fields) as reclassify, \
                patch("sd_db.workflow.capture_task", wraps=workflow.capture_task) as capture:
            status, _, state = self.post("/api/items", {
                "title": "Chase the reviewer", "kind": "followup", "followup_of": parent_id})
        self.assertEqual(status, 201)
        capture.assert_called_once()
        reclassify.assert_called_once()
        self.assertEqual(reclassify.call_args.kwargs["kind"], "followup")
        child = state["item"]
        self.assertEqual(child["kind"], "followup")
        self.assertEqual(child["title"], "Chase the reviewer")
        self.assertEqual(child["status"], "planning")
        self.assertEqual(child["repo"], "/repos/one")
        self.assertEqual(json.loads(child["fields"]), {"followup_of": parent_id})
        self.assertEqual(state, workflow.item_state(self.connection, child["id"]))
        # The link is visible from the parent: one comment note naming the child.
        added = reads.item_notes(self.connection, parent_id)[notes:]
        self.assertEqual([(note["kind"], note["body"]) for note in added],
                         [("comment", f"Followup item #{child['id']} filed: Chase the reviewer")])
        # An item, not a note: Today's open followups did not grow.
        self.assertEqual(list(reads.open_followups(self.connection)), followups)
        self.assertIn(child["id"], [row["id"] for row in reads.backlog_items(self.connection)])

    def test_a_followup_posted_with_a_null_repo_still_takes_its_parents(self):
        # `"repo" not in values` read an explicit `null` as a choice, so a
        # caller serialising an optional field filed the child with no
        # repository under a parent that had one (PR #428 review). A named
        # repository still wins over the parent's.
        upsert_repo(self.connection, "/repos/one")
        upsert_repo(self.connection, "/repos/two")
        parent = workflow.capture_task(self.connection, title="The parent", repo="/repos/one", who="operator")["item"]["id"]
        status, _, state = self.post("/api/items", {
            "title": "Chase", "kind": "followup", "followup_of": parent, "repo": None})
        self.assertEqual((status, state["item"]["repo"]), (201, "/repos/one"))
        status, _, state = self.post("/api/items", {
            "title": "Chase elsewhere", "kind": "followup", "followup_of": parent, "repo": "/repos/two"})
        self.assertEqual((status, state["item"]["repo"]), (201, "/repos/two"))

    def test_a_followup_item_may_stand_alone(self):
        status, _, state = self.post("/api/items", {"title": "Ask about the budget", "kind": "followup"})
        self.assertEqual(status, 201)
        self.assertEqual(state["item"]["kind"], "followup")
        self.assertIsNone(state["item"]["repo"])
        self.assertIsNone(state["item"]["fields"])

    def test_the_note_kind_path_still_produces_a_note_and_no_item(self):
        parent = workflow.capture_task(self.connection, title="The parent", who="operator")
        count = self.connection.execute("SELECT count(*) FROM item").fetchone()[0]
        status, _, result = self.post(f"/api/items/{parent['item']['id']}/notes", {
            "revision": parent["revision"], "kind": "followup", "body": "Old word"})
        self.assertEqual(status, 400, "sd:11276: the note kind is `action`, with no alias")
        status, _, result = self.post(f"/api/items/{parent['item']['id']}/notes", {
            "revision": parent["revision"], "kind": "action", "body": "Still a note"})
        self.assertEqual(status, 200)
        self.assertEqual(result["note"]["kind"], "action")
        self.assertEqual(self.connection.execute("SELECT count(*) FROM item").fetchone()[0], count)
        self.assertEqual([row["body"] for row in reads.open_followups(self.connection)], ["Still a note"])

    def test_a_kind_the_form_does_not_offer_and_a_bad_parent_are_refused_without_writes(self):
        parent = workflow.capture_task(self.connection, title="The parent", who="operator")["item"]["id"]
        before = self.snapshot()
        for payload, expected in (
            ({"title": "x", "kind": "personal"}, 400),
            ({"title": "x", "kind": "task", "followup_of": parent}, 400),
            ({"title": "x", "kind": "followup", "followup_of": str(parent)}, 400),
            ({"title": "x", "kind": "followup", "followup_of": 0}, 400),
            ({"title": "x", "kind": "followup", "followup_of": parent + 1000}, 404),
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.post("/api/items", payload)[0], expected)
        self.assertEqual(self.snapshot(), before)


class CaptureDrafts(BrowserSession):
    """A task the capture box files in a managed hub repository queues its draft (pack sd:6361, ruling #31096)."""

    def drafts(self, item=None):
        rows = self.connection.execute("SELECT item, status, scope FROM build WHERE scope = 'draft'").fetchall()
        return [tuple(row) for row in rows if item is None or row["item"] == item]

    def test_a_capture_in_a_managed_repo_queues_its_draft(self):
        upsert_repo(self.connection, "/repos/one", remote="git@example.test:one.git", managed=1)
        for payload in ({"title": "Plain", "repo": "/repos/one"},
                        {"title": "Issue", "repo": "/repos/one", "ref": "github:example/project#7"}):
            with self.subTest(payload=payload):
                status, _, result = self.post("/api/items", payload)
                self.assertEqual(status, 201)
                item = result["item"]["id"]
                self.assertEqual(self.drafts(item), [(item, "queued", "draft")])
                self.assertEqual(result["revision"], workflow.item_state(self.connection, item)["revision"],
                                 "the answer's revision covers the draft's note")

    def test_capture_without_a_managed_repo_queues_no_draft(self):
        """Failure table, Capture: no managed repository with a remote on the hub's lane, no draft; the item files."""
        upsert_repo(self.connection, "/repos/off", remote="git@example.test:off.git", managed=0)
        upsert_repo(self.connection, "/repos/bare", managed=1)
        upsert_repo(self.connection, "/repos/sat", remote="git@example.test:sat.git", managed=1)
        self.connection.execute("UPDATE repo SET lane_host = 'work' WHERE path = '/repos/sat'")
        for payload in ({"title": "No repo"}, {"title": "Unmanaged", "repo": "/repos/off"},
                        {"title": "No remote", "repo": "/repos/bare"}, {"title": "Satellite", "repo": "/repos/sat"}):
            with self.subTest(payload=payload):
                status, _, result = self.post("/api/items", payload)
                self.assertEqual((status, result["item"]["status"]), (201, "planning"))
        self.assertEqual(self.drafts(), [])

    def test_a_followup_capture_queues_no_draft(self):
        upsert_repo(self.connection, "/repos/one", remote="git@example.test:one.git", managed=1)
        status, _, result = self.post("/api/items", {"title": "Later", "kind": "followup", "repo": "/repos/one"})
        self.assertEqual((status, result["item"]["kind"]), (201, "followup"))
        self.assertEqual(self.drafts(), [])

    def test_capture_and_draft_queue_in_one_transaction(self):
        """Failure table, Capture: a failure after the item is written rolls back both; no item lacks its draft."""
        from sd_dashboard import server
        from sd_db import draft

        upsert_repo(self.connection, "/repos/one", remote="git@example.test:one.git", managed=1)
        before = self.snapshot()
        with patch.object(draft, "add_note", side_effect=RuntimeError("killed in the transaction")), \
                self.assertRaisesRegex(RuntimeError, "killed"):
            server.capture_drafted(self.connection, lambda: workflow.capture_task(
                self.connection, title="Half", repo="/repos/one", who="dashboard"), who="dashboard")
        self.assertEqual(self.snapshot(), before)
        state = server.capture_drafted(self.connection, lambda: workflow.capture_task(
            self.connection, title="Whole", repo="/repos/one", who="dashboard"), who="dashboard")
        self.assertEqual(self.drafts(state["item"]["id"]), [(state["item"]["id"], "queued", "draft")])
