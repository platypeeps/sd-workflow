"""Real HTTP controls, with disposable registry/files and no provider processes."""
import json
from pathlib import Path
from unittest.mock import patch

from sd_dashboard.reports_screen import _reports
from sd_db import (
    provider_controls,
    registry,
    reporting,
    skills_catalog,
    workflow,
)
from sd_db.writes import add_note
from support import with_built_ins  # type: ignore[import-not-found]

from .test_workflow_actions import BrowserSession

REGISTRY = """bills:
  a: {cost: subscription}
  b: {cost: subscription}
  c: {cost: plan}
providers:
  claude: {start: "claude -p", vendor: anthropic, bill: a, roles: [author, reviewer], reader: claude-json}
  codex: {start: "codex exec", vendor: openai, bill: b, roles: [author, reviewer], reader: codex-json}
  minimax: {url: "https://example.invalid/v1", model: fixture, vendor: minimax, bill: c, roles: [reviewer]}
roles:
  author: [claude, codex]
  reviewer: [codex, claude, minimax]
"""

class WorkflowControls(BrowserSession):
    def setUp(self):
        super().setUp()
        with_built_ins(self)  # the Skills and Metrics pages are plugins (sd:16356)
        root = Path(self.tmp.name).resolve()
        provider_file = root / "providers.yaml"
        provider_file.write_text(REGISTRY)
        original = registry.read
        replacement = patch.object(registry, "read", side_effect=lambda path=None, **kw: original(path or provider_file, **kw))
        replacement.start()
        self.addCleanup(replacement.stop)
        self.pack = root / "pack"
        (self.pack / "skills").mkdir(parents=True)
        (self.pack / "skills/paths.json").write_text(json.dumps({"paths": {"build": {"skills": []}}}))
        (self.pack / "contrib/sd-fixture").mkdir(parents=True)
        (self.pack / "contrib/sd-fixture/SKILL.md").write_text("---\nname: sd-fixture\ndescription: A fixture skill.\n---\nUse for testing.\n")
        replacement = patch.object(skills_catalog, "location", return_value=(self.pack, {}))
        replacement.start()
        self.addCleanup(replacement.stop)

    def test_every_new_route_refuses_bad_session_before_work(self):
        before = self.snapshot()
        for path in ("/api/metrics/providers", "/api/metrics/cap", "/api/skills/request", "/api/skill-reviews/1/apply", "/api/reports/1/acknowledge"):
            self.assertEqual(self.post(path, {}, **{"X-SD-CSRF": "0" * 64})[0], 403, path)
            self.assertEqual(self.request(path)[0], 404, path)
        self.assertEqual(before, self.snapshot())

    def test_provider_atomic_valid_alternate_and_stale_refusal(self):
        state = provider_controls.snapshot(self.connection)
        enabled = {entry["name"]: entry["enabled"] for entry in state["providers"]}
        enabled["codex"] = False
        payload = {"revision": state["revision"], "enabled": enabled, "orders": state["orders"]}
        before = self.snapshot()
        self.assertEqual(self.post("/api/metrics/providers", payload)[0], 400)
        self.assertEqual(before, self.snapshot())
        payload["orders"]["reviewer"] = ["minimax", "codex", "claude"]
        self.assertEqual(self.post("/api/metrics/providers", payload)[0], 200)
        before = self.snapshot()
        self.assertEqual(self.post("/api/metrics/providers", payload)[0], 409)
        self.assertEqual(before, self.snapshot())

    def test_provider_subset_round_trips_without_disabling_explicit_provider(self):
        state = provider_controls.snapshot(self.connection)
        payload = {"revision": state["revision"],
            "enabled": {entry["name"]: entry["enabled"] for entry in state["providers"]},
            "orders": {**state["orders"], "reviewer": ["codex", "claude"]}}
        status, _, result = self.post("/api/metrics/providers", payload)
        self.assertEqual(status, 200)
        self.assertEqual(result["orders"], payload["orders"])
        minimax = next(entry for entry in result["providers"] if entry["name"] == "minimax")
        self.assertTrue(minimax["enabled"])
        self.assertEqual(minimax["roles"], ["reviewer"])
        self.assertEqual(minimax["ranks"], {})
        self.assertEqual(provider_controls.snapshot(self.connection), result)
        before = self.snapshot()
        self.assertEqual(self.post("/api/metrics/providers", payload)[0], 409)
        self.assertEqual(self.snapshot(), before)

    START_BILL_SENTENCE = "provider 'claude' is a 'start' entry on the capped bill 'a'"

    def cap_of(self, state, name):
        return next(bill["cap_usd_month"] for bill in state["bills"] if bill["name"] == name)

    def test_a_cap_posted_on_a_bill_is_the_row_and_null_clears_it(self):
        """Slice 12b (sd:234): the route writes through `set_cap` with the
        dashboard's name; the answer is the snapshot, the row carries the
        number, the file's hash is unchanged, and `null` clears it."""
        state = provider_controls.snapshot(self.connection)
        self.assertIsNone(self.cap_of(state, "c"))
        status, _, result = self.post("/api/metrics/cap", {"bill": "c", "revision": state["revision"], "cap_usd_month": 12.5})
        self.assertEqual(status, 200)
        self.assertEqual(self.cap_of(result, "c"), 12.5)
        current = provider_controls.snapshot(self.connection)
        self.assertEqual(self.cap_of(current, "c"), 12.5)
        self.assertEqual(current["revision"], result["revision"])
        self.assertEqual(current["configuration_sha256"], state["configuration_sha256"])
        self.assertEqual(self.connection.execute("SELECT cap_usd_month FROM bill WHERE name='c'").fetchone()[0], 12.5)
        status, _, result = self.post("/api/metrics/cap", {"bill": "c", "revision": current["revision"], "cap_usd_month": None})
        self.assertEqual(status, 200)
        self.assertIsNone(self.cap_of(result, "c"))
        self.assertIsNone(self.connection.execute("SELECT cap_usd_month FROM bill WHERE name='c'").fetchone()[0])

    def test_a_cap_on_a_start_bill_is_the_readers_refusal_and_writes_nothing(self):
        """Clause 15.15 over HTTP: 400, the reader's sentence in the body,
        the snapshot's revision unmoved."""
        state = provider_controls.snapshot(self.connection)
        before = self.snapshot()
        status, _, result = self.post("/api/metrics/cap", {"bill": "a", "revision": state["revision"], "cap_usd_month": 5.0})
        self.assertEqual(status, 400)
        self.assertIn(self.START_BILL_SENTENCE, result["error"])
        self.assertIn("nothing enforces", result["error"])
        self.assertEqual(provider_controls.snapshot(self.connection)["revision"], state["revision"])
        self.assertEqual(before, self.snapshot())

    def test_a_stale_revision_an_unknown_bill_and_a_bad_number_are_refused_by_status(self):
        state = provider_controls.snapshot(self.connection)
        self.assertEqual(self.post("/api/metrics/cap", {"bill": "c", "revision": state["revision"], "cap_usd_month": 1.0})[0], 200)
        before = self.snapshot()
        status, _, result = self.post("/api/metrics/cap", {"bill": "c", "revision": state["revision"], "cap_usd_month": 2.0})
        self.assertEqual(status, 409)
        self.assertTrue(result["reload"])
        current = provider_controls.snapshot(self.connection)
        status, _, result = self.post("/api/metrics/cap", {"bill": "d", "revision": current["revision"], "cap_usd_month": 2.0})
        self.assertEqual(status, 400)
        self.assertIn("no bill 'd'", result["error"])
        for bad in (-1.0, "12", True, {"usd": 1}):
            status, _, result = self.post("/api/metrics/cap", {"bill": "c", "revision": current["revision"], "cap_usd_month": bad})
            self.assertEqual(status, 400, bad)
            self.assertIn("finite, non-negative number", result["error"])
        self.assertEqual(self.post("/api/metrics/cap", {"bill": "c", "revision": current["revision"]})[0], 400)
        self.assertEqual(self.post("/api/metrics/cap", {"bill": "c", "revision": current["revision"], "cap_usd_month": 2.0, "who": "x"})[0], 400)
        self.assertEqual(self.post("/api/metrics/cap", {"bill": "c/../x", "revision": current["revision"], "cap_usd_month": 2.0})[0], 400)
        # The bound is the services route's, 200 characters (#435's verification
        # round): at it the name reaches the library, which has no such bill;
        # past it the route refuses it before any connection is opened.
        status, _, result = self.post("/api/metrics/cap", {"bill": "x" * 200, "revision": current["revision"], "cap_usd_month": 2.0})
        self.assertEqual(status, 400)
        self.assertIn("no bill 'xxx", result["error"])
        self.assertEqual(self.post("/api/metrics/cap", {"bill": "x" * 201, "revision": current["revision"], "cap_usd_month": 2.0})[0], 400)
        self.assertEqual(before, self.snapshot())

    def test_a_string_cap_is_the_ledgers_refusal_and_the_cap_stays(self):
        """The route hands a string straight to `set_cap`, and `ledger._money`
        refuses it with 400; nothing is cleared."""
        state = provider_controls.snapshot(self.connection)
        self.assertEqual(self.post("/api/metrics/cap", {"bill": "c", "revision": state["revision"], "cap_usd_month": 12.5})[0], 200)
        current = provider_controls.snapshot(self.connection)
        before = self.snapshot()
        status, _, result = self.post("/api/metrics/cap", {"bill": "c", "revision": current["revision"], "cap_usd_month": "abc"})
        self.assertEqual(status, 400)
        self.assertEqual(result["error"], "a cap must be a finite, non-negative number; bill 'c' was given 'abc'")
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.cap_of(provider_controls.snapshot(self.connection), "c"), 12.5)

    def test_the_stopped_runners_routes_are_gone(self):
        """sd:3041: the runner stopped, so its run, prepare and control routes answer 404 and write nothing."""
        self.repo()
        item = self.item("Ready", kind="task", repo="/repos/system", branch="task/ready", status="ready")
        revision = workflow.item_state(self.connection, item)["revision"]
        before = self.snapshot()
        for path, body in (("/api/run", {"items": [item], "revisions": {str(item): revision}}),
                           (f"/api/items/{item}/prepare", {"revision": revision, "repo": "/repos/system", "branch": "x"}),
                           ("/api/runner/1/cancel", {"revision": "0" * 64}), ("/api/runner/1/requeue", {"revision": "0" * 64}),
                           ("/api/runner/1/resume", {"revision": "0" * 64}),
                           ("/api/runner/1/restore", {"revision": "0" * 64, "destination": "/tmp/x"})):
            with self.subTest(path=path):
                self.assertEqual(self.post(path, body)[0], 404)
        self.assertEqual(before, self.snapshot())

    def test_catalog_and_new_operations_reads_do_not_write(self):
        before = self.snapshot()
        with patch("subprocess.run", side_effect=AssertionError("catalog invoked a process")):
            self.assertEqual(self.request("/api/skills", headers={"Cookie": self.cookie})[0], 200)
        self.assertEqual(self.request("/static/icon.svg")[0], 200)
        self.assertEqual(before, self.snapshot())
        skill = skills_catalog.catalog(self.connection)["skills"][0]
        # sd:13637: the trial route is gone and writes nothing.
        self.assertEqual(self.post("/api/skills/sd-fixture/try", {"revision": skill["revision"]})[0], 404)
        self.assertEqual(before, self.snapshot())

    def test_report_followups_gate_acknowledgement(self):
        """A followup a person wrote still refuses the dashboard's acknowledge, named in the error, and the
        ingest's own followup stays open with it (sd:3533, sd:4755). The pack's `resolve_actions` would close
        both, so the one-click route checks first and never resolves a person's work."""
        state = reporting.ingest(self.connection, job="fixture", run_id="one", started="2026-09-08T00:00:00Z", ended="2026-09-08T00:01:00Z", exit_code=1, text="Failed", source_path="/fixture/log", attention=True)
        item = state["item"]["id"]
        person = add_note(self.connection, item, "action", "look at this first", session="operator")
        # Another subject: `session` alone is not the ingest's mark, so a note that only claims "cron" refuses too.
        forged = add_note(self.connection, item, "action", "claims the ingest's session", session="cron")
        state = workflow.item_state(self.connection, item)
        before = self.snapshot()
        status, _, body = self.post(f"/api/reports/{item}/acknowledge", {"revision": state["revision"]})
        self.assertEqual(status, 400)
        self.assertIn(f"resolve action {person}", json.dumps(body))
        self.assertIn(f"resolve action {forged}", json.dumps(body))
        self.assertEqual(before, self.snapshot())

    def test_acknowledge_finishes_a_failure_report_and_its_ingest_followup(self):
        """sd:3533: every failure report is born with the ingest's followup, so
        a route that leaves it open can finish none of them."""
        state = reporting.ingest(self.connection, job="fixture", run_id="one", started="2026-09-08T00:00:00Z", ended="2026-09-08T00:01:00Z", exit_code=1, text="Failed", source_path="/fixture/log", attention=True)
        item = state["item"]["id"]
        self.assertEqual(self.post(f"/api/reports/{item}/acknowledge", {"revision": state["revision"]})[0], 200)
        after = workflow.item_state(self.connection, item)
        self.assertEqual(after["item"]["status"], "done")
        self.assertEqual([note["resolved_at"] is not None for note in after["notes"] if note["kind"] == "action"], [True])

    def report(self, item):
        """The v2 Reports read of one report (sd:13654: the item page's Report source went)."""
        return next(one for one in _reports(self.connection) if one["id"] == item)

    def test_a_folded_report_shows_its_repeats_and_a_single_one_does_not(self):
        """sd:920 -- the count and the last run are what the operator needs
        from a job that fails the same way on a schedule; `repeats` only
        when `fields.repeats` exists."""
        runs = dict(started="2026-09-08T00:00:00Z", exit_code=1, text="Failed", source_path="/fixture/log", attention=True)
        state = reporting.ingest(self.connection, job="fixture", run_id="one", ended="2026-09-08T00:01:00Z", **runs)
        item = state["item"]["id"]
        self.assertIsNone(self.report(item)["repeats"])
        for run, ended in (("two", "2026-09-08T00:16:00Z"), ("three", "2026-09-08T00:31:00Z")):
            self.assertEqual(reporting.ingest(self.connection, job="fixture", run_id=run, ended=ended, **runs)["item"]["id"], item)
        report = self.report(item)
        self.assertEqual(report["repeats"], {"count": 3, "last": "2026-09-08T00:31:00+00:00"})
        self.assertEqual(report["ended"], "2026-09-08T00:01:00+00:00")

    def test_absent_empty_and_malformed_fields_read_as_unreadable_alike(self):
        """sd:775, sd:873 -- one meaning for a `fields` that cannot say the
        report is clean: NULL, '' and `{not json` are one case, here as at
        retention, the bulk clean and the backlog (`reporting.UNREADABLE_FIELDS`).
        The Reports read says `fields_read: false`, and report-details.js then
        withholds Acknowledge and names `sd reports acknowledge`, whose
        acknowledge never parses `fields`.

        `NaN` and `{"a": Infinity}`: `json.loads` accepts those constants and
        SQLite's `json_valid` does not. The two nested arrays: SQLite's
        `json_valid` stops at its depth limit, Python's decoder reads on to
        its own recursion limit, so 10000 deep a parse raised `RecursionError`
        past `do_GET`. The read asks SQLite first, so its verdict is theirs.
        """
        for index, value in enumerate((None, "", "{not json", "NaN", '{"a": Infinity}',
                                       "[" * 1100 + "]" * 1100, "[" * 10000 + "]" * 10000)):
            with self.subTest(fields=value[:24] if isinstance(value, str) else value):
                state = reporting.ingest(self.connection, job="fixture", run_id=f"absent-{index}",
                                         started="2026-09-08T00:00:00Z", ended="2026-09-08T00:01:00Z",
                                         exit_code=0, text="Fine", source_path="/fixture/log")
                item = state["item"]["id"]
                self.connection.execute("UPDATE item SET fields=? WHERE id=?", (value, item))
                self.connection.commit()
                report = self.report(item)
                self.assertFalse(report["fields_read"])
                self.assertIsNone(report["job"])
                revision = workflow.item_state(self.connection, item)["revision"]
                finished = reporting.acknowledge(self.connection, item, expected_revision=revision, who="fixture")
                self.assertEqual(finished["item"]["status"], "done")


class HostileItemStorage(BrowserSession):
    """sd:870 and sd:874 -- the item read survives what the store permits.

    `item.body` and `item.fields` are plain `TEXT` with no `json_valid` check
    (`sd_db/schema/050_baseline.sql:66-67`), so a row neither column can be read
    from is a row the store accepts. sd:775 guarded `fields` on the report
    panel; the server-drawn item page (gone in sd:13654) read `body` the same
    way unguarded, and `workflow.item_state` hashes the whole row before any
    reader runs.

    The consequence each time is worse than an error page. `do_GET`
    (`source:dashboard/sd_dashboard/server.py::do_GET`) catches `MissingItem`, `NotFound`, `SdDbError` and
    `sqlite3.Error`. `json.JSONDecodeError` and `TypeError` are none of those,
    so the failure raised through the handler and the reader got no response at
    all -- `RemoteDisconnected`, with the traceback on the server's stderr.
    """

    def details(self, item):
        """The v2 item page's read, `/api/tasks/<id>`, which must answer whatever the row holds."""
        status, _, body = self.request(f"/api/tasks/{item}", headers={"Cookie": self.cookie})
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def unreadable(self, kind="task"):
        item = self.item("Unreadable", kind=kind, body={"text": "was readable once"})
        self.connection.execute("UPDATE item SET body = ? WHERE id = ?", ("{not json", item))
        self.connection.commit()
        return item

    def test_an_item_whose_body_is_not_json_answers_instead_of_dropping_the_reader(self):
        """sd:870 -- a read of `body` with no guard dropped the connection."""
        for kind in ("task", "followup"):
            with self.subTest(kind=kind):
                item = self.unreadable(kind)
                self.assertEqual(self.details(item)["item"]["body"], "{not json")

    def test_a_save_beside_an_unreadable_body_leaves_the_stored_body_alone(self):
        """The withheld field is not a silent clear: the stored bytes stay."""
        item = self.unreadable()
        revision = workflow.item_state(self.connection, item)["revision"]
        status, _, state = self.post(f"/api/items/{item}", {"revision": revision, "title": "Renamed"})
        self.assertEqual((status, state["item"]["title"]), (200, "Renamed"))
        self.assertEqual(state["item"]["body"], "{not json")

    def test_a_blob_in_fields_answers_the_item_read(self):
        """sd:874 -- TEXT affinity converts every numeric storage class to text,
        so `json.loads` never sees an `int` from these columns. BLOB is the one
        class affinity leaves alone: it comes back as `bytes`, and
        `workflow.item_state` json.dumps-es the row to compute the revision.
        Valid JSON in the BLOB dies there too, so this is a type the revision
        computation cannot serialise, not malformed data.
        """
        item = self.binary()
        self.assertEqual(self.details(item)["item"]["title"], "Binary fields")

    def binary(self):
        item = self.item("Binary fields", kind="task")
        self.connection.execute("UPDATE item SET fields = ? WHERE id = ?", (b'{"report": {}}', item))
        self.connection.commit()
        return item

    def test_a_post_on_a_blob_backed_item_answers_instead_of_dropping_the_reader(self):
        """sd:874 again, on the other verb. `item_state` is what every mutation
        returns and `server.Dashboard._json` dumps that whole state, so making
        the revision hash survive a BLOB only moved the `TypeError` from the
        GET to the POST beside it -- `do_POST` names no more of them than
        `do_GET` does, and the reader lost the connection either way. The
        encoding the hash uses is the encoding the response uses.
        """
        item = self.binary()
        revision = workflow.item_state(self.connection, item)["revision"]
        status, _, state = self.post(f"/api/items/{item}/status",
                                     {"revision": revision, "status": "ready"})
        self.assertEqual((status, state["item"]["status"]), (200, "ready"))
        self.assertEqual(state["item"]["fields"], {"sd_db_bytes_hex": b'{"report": {}}'.hex()})


class BulkAcknowledgeRetired(BrowserSession):
    def test_the_clean_preview_and_the_batch_routes_are_gone(self):
        """A clean run files no report since the quiet-run rule, so the Reports page lost its clean preview and
        batch; `sd reports acknowledge --all-clean` stays the CLI verb. Both routes answer 404 and write nothing."""
        before = self.snapshot()
        body = {"before": "2026-09-10T00:00:00+00:00", "plan": "0" * 64, "who": "operator"}
        self.assertEqual(self.post("/api/reports/acknowledge-clean", body)[0], 404)
        self.assertEqual(self.request("/api/reports/clean?before=2026-09-10", headers={"Cookie": self.cookie})[0], 404)
        self.assertEqual(before, self.snapshot())
