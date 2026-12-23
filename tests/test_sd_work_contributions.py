"""Contribution CLI delegates durable state and validation to the shared core."""

import argparse
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import sd_db

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(1, str(ROOT / "lib" / "sd_pack"))
import sd_work  # noqa: E402


def parser():
    result = argparse.ArgumentParser()
    groups = result.add_subparsers(dest="group", required=True)
    store = groups.add_parser("store").add_subparsers(dest="verb", required=True)
    sd_work.register(groups, store)
    return result


class ContributionAdapter(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        self.file = self.home / "changes.json"
        self.changes = {"pull_url": "https://github.com/example/project/pull/7"}
        self.file.write_text(json.dumps(self.changes))
        self.connection = mock.Mock()
        self.core = mock.Mock()
        self.core.capture.return_value = {"item": {"id": 42}, "revision": "item-revision"}
        self.core.configure.return_value = self.core.capture.return_value
        self.row = {"key": "item:42", "lane": "awaiting_you", "title": "Upstream fix",
                    "local_status": "planning", "external_state": "open", "freshness": "current",
                    "event_ids": ["review:7"], "reasons": ["changes requested"]}
        self.core.projection.return_value = [self.row]
        self.state = {"key": "item:42", "revision": "checkpoint-revision", "observation": {},
                      "attention": {"events": ["review:7"]}, "notifications": {}}
        self.core.snapshot.return_value = self.state
        self.core.acknowledge.return_value = {**self.state, "revision": "ack-revision"}
        for target, value in [("_contribution_library", (sd_db, self.core))]:
            patch = mock.patch.object(sd_work, target, return_value=value)
            patch.start()
            self.addCleanup(patch.stop)
        patch = mock.patch.object(sd_work.sd_handoff_rows, "connect", return_value=self.connection)
        self.connect = patch.start()
        self.addCleanup(patch.stop)
        # The verbs open their connection through `Patient` (sd:15239); these assert the one `connect` gave.
        patch = mock.patch("sd_db.database.Patient", side_effect=lambda connection: connection)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(sd_work.getpass, "getuser", return_value="operator")
        patch.start()
        self.addCleanup(patch.stop)

    def call(self, *arguments):
        args = parser().parse_args(["task", "contribution", *map(str, arguments)])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(args.handler(args), 0)
        return output.getvalue()

    def test_add_and_edit_delegate_exact_typed_payload_and_item_revision(self):
        self.call("add", "Upstream fix", "--file", self.file, "--json")
        self.core.capture.assert_called_once_with(
            self.connection, title="Upstream fix", changes=self.changes, who="operator")
        self.call("edit", 42, "--file", self.file, "--if-revision", "old-item", "--json")
        self.core.configure.assert_called_once_with(
            self.connection, 42, self.changes, who="operator", expected_revision="old-item")
        self.assertEqual(self.connect.call_args_list, [mock.call(sd_db, write=True)] * 2)
        self.assertEqual(self.connection.close.call_count, 2)

    def test_list_and_show_preserve_core_projection_and_open_readonly(self):
        self.assertEqual(json.loads(self.call("list", "--json")), [self.row])
        shown = json.loads(self.call("show", "item:42", "--json"))
        self.assertEqual(shown, {**self.state, "contribution": self.row})
        self.core.snapshot.assert_called_once_with(self.connection, "item:42")
        self.assertEqual(self.connect.call_args_list, [mock.call(sd_db, write=False)] * 2)
        text = self.call("show", "item:42")
        for value in ("awaiting_you", "Upstream fix", "review:7", "checkpoint-revision"):
            self.assertIn(value, text)
        self.assertIn("evidence_verified: false", text)

    def test_ack_requires_explicit_events_and_checkpoint_revision(self):
        self.call("ack", "item:42", "--event", "review:7", "--event", "comment:8",
                  "--if-revision", "checkpoint-revision", "--json")
        self.core.acknowledge.assert_called_once_with(
            self.connection, "item:42", ["review:7", "comment:8"], who="operator",
            expected_revision="checkpoint-revision")
        for arguments in (["ack", "item:42", "--event", "review:7"],
                          ["ack", "item:42", "--if-revision", "rev"]):
            with self.subTest(arguments=arguments), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    self.call(*arguments)
                self.assertEqual(raised.exception.code, 2)
        self.assertEqual(self.core.acknowledge.call_count, 1)

    def test_dismiss_requires_a_checkpoint_revision_and_delegates_it(self):
        url_key = "github:https://github.com/example/project/pull/7"
        self.row["key"] = url_key
        self.core.dismiss.return_value = {**self.state, "key": url_key, "revision": "dismissed-revision"}
        shown = json.loads(self.call("dismiss", url_key, "--if-revision", "checkpoint-revision", "--json"))
        self.core.dismiss.assert_called_once_with(
            self.connection, url_key, who="operator", expected_revision="checkpoint-revision")
        self.assertEqual(shown["contribution"], self.row)
        self.connect.assert_called_once_with(sd_db, write=True)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as raised:
            self.call("dismiss", url_key)
        self.assertEqual(raised.exception.code, 2)
        self.assertEqual(self.core.dismiss.call_count, 1)

    def test_show_joins_registered_item_and_separate_pull_attention_source(self):
        url_key = "github:https://github.com/example/project/pull/7"
        self.row.update({"item_id": 42, "attention_sources": [
            {"key": url_key, "revision": "pull-revision", "event_ids": ["review:7"]}]})
        self.core.snapshot.return_value = {**self.state, "key": url_key, "revision": "pull-revision"}
        shown = json.loads(self.call("show", url_key, "--json"))
        self.assertEqual(shown["contribution"], self.row)
        self.assertEqual(shown["revision"], "pull-revision")
        self.row["key"] = url_key
        self.core.snapshot.return_value = self.state
        self.assertEqual(json.loads(self.call("show", "item:42", "--json"))["contribution"], self.row)

    def test_empty_projection_is_visible_without_writing(self):
        self.core.projection.return_value = []
        self.assertEqual(self.call("list"), "No contributions.\n")
        self.connect.assert_called_once_with(sd_db, write=False)

    def test_invalid_json_refuses_before_database_or_shared_validation(self):
        invalid = [b"[]", b"{", b"{\"pull_url\":1,\"pull_url\":2}", b"{\"x\":NaN}",
                   b"{\"x\":Infinity}", b"\xff", b" " * 65537, b"[" * 1500]
        for raw in invalid:
            with self.subTest(raw=raw[:30]):
                self.file.write_bytes(raw)
                with self.assertRaises(sd_work.WorkRefusal):
                    self.call("add", "Bad input", "--file", self.file, "--json")
        self.connect.assert_not_called()
        self.core.capture.assert_not_called()

    def test_file_boundary_refuses_missing_directory_and_fifo_without_waiting(self):
        fifo = self.home / "fifo"
        os.mkfifo(fifo)
        for path in (self.home / "missing", self.home, fifo):
            with self.subTest(path=path), self.assertRaises(sd_work.WorkRefusal):
                self.call("edit", 42, "--file", path, "--json")
        self.connect.assert_not_called()

    def test_json_limit_and_stored_argv_are_data_only(self):
        marker = self.home / "must-not-exist"
        changes = {"evidence": [{"argv": ["touch", str(marker)]}]}
        raw = json.dumps(changes).encode()
        self.file.write_bytes(raw + b" " * (65536 - len(raw)))
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("must not execute")):
            self.call("edit", 42, "--file", self.file, "--json")
        self.assertEqual(self.core.configure.call_args.args[2], changes)
        self.assertFalse(marker.exists())

    def test_core_refusal_closes_connection_and_does_not_retry(self):
        self.core.configure.side_effect = sd_db.SdDbError("stale item revision")
        with self.assertRaisesRegex(sd_work.WorkRefusal, "stale item revision"):
            self.call("edit", 42, "--file", self.file, "--json")
        self.core.configure.assert_called_once()
        self.connection.close.assert_called_once()


class ContributionStoreCLI(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.home = Path(scratch.name)
        sd_db.initialise(home=self.home)
        self.environment = {**os.environ, "HOME": str(self.home),
                            "XDG_CONFIG_HOME": str(self.home / "config"),
                            "XDG_DATA_HOME": str(self.home / "data")}
        self.file = self.home / "changes.json"

    def call(self, *arguments, code=0):
        result = subprocess.run(
            [sys.executable, str(ROOT / "bin/sd"), "task", "contribution", *map(str, arguments)],
            cwd=self.home, env=self.environment, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result

    def test_local_registration_filing_preserves_identity_and_stale_edit_refuses(self):
        clone = self.home / "clone"
        clone.mkdir()
        for arguments in (["init", "-b", "contribution"], ["config", "user.name", "Fixture"],
                          ["config", "user.email", "fixture@example.invalid"]):
            subprocess.run(["git", "-C", str(clone), *arguments], check=True, capture_output=True)
        (clone / "source.txt").write_text("source\n")
        subprocess.run(["git", "-C", str(clone), "add", "source.txt"], check=True)
        subprocess.run(["git", "-C", str(clone), "commit", "-m", "fixture"],
                       check=True, capture_output=True)
        head = subprocess.check_output(["git", "-C", str(clone), "rev-parse", "HEAD"], text=True).strip()
        evidence = self.home / "tests.log"
        evidence.write_text("fixture result\n")
        marker = self.home / "not-executed"
        changes = {"local_clone": str(clone), "local_branch": "contribution", "tested_commit": head,
                   "evidence": [{"argv": ["touch", str(marker)], "cwd": str(clone), "exit_code": 0,
                                 "commit": head, "artifact": str(evidence),
                                 "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest()}],
                   "blocked_on": "Waiting for a release", "depends_on": []}
        self.file.write_text(json.dumps(changes))
        added = json.loads(self.call("add", "Unfiled contribution", "--file", self.file, "--json").stdout)
        item = added["item"]["id"]
        rows = json.loads(self.call("list", "--json").stdout)
        self.assertEqual([row["item_id"] for row in rows], [item])
        self.assertEqual(rows[0]["local_branch"], "contribution")
        pull = "https://github.com/example/project/pull/7"
        self.file.write_text(json.dumps({"pull_url": pull}))
        filed = json.loads(self.call("edit", item, "--file", self.file,
                                    "--if-revision", added["revision"], "--json").stdout)
        self.assertEqual(filed["item"]["id"], item)
        shown = json.loads(self.call("show", f"item:{item}", "--json").stdout)
        self.assertEqual(shown["contribution"]["url"], pull)
        self.assertEqual(shown["contribution"]["evidence"], changes["evidence"])
        self.call("edit", item, "--file", self.file, "--if-revision", added["revision"], code=1)
        self.assertEqual(json.loads(self.call("show", f"item:{item}", "--json").stdout), shown)
        self.assertFalse(marker.exists())

    def test_acknowledgement_uses_actual_event_and_refuses_stale_checkpoint(self):
        from sd_db import contributions

        pull = "https://github.com/example/project/pull/7"
        key = f"github:{pull}"
        self.file.write_text(json.dumps({"pull_url": pull}))
        added = json.loads(self.call("add", "Filed contribution", "--file", self.file, "--json").stdout)
        observation = {
            "complete": True, "observed_at": "2026-09-09T01:00:00+00:00",
            "operator": {"id": "1", "login": "operator"},
            "author": {"id": "1", "login": "operator"}, "repo": "example/project",
            "title": "Filed contribution", "state": "open", "head": "a" * 40, "base": "b" * 40,
            "draft": False, "mergeable": "mergeable", "ci": "success", "ci_head": "a" * 40,
            "ci_ids": ["check-run:10"], "why": ["author"], "blocking_labels": [],
            "reviews": [], "events": [],
        }
        with sd_db.connect(sd_db.default_path(self.home)) as connection:
            before = contributions.snapshot(connection, key)
            baseline = contributions.observe_pull(connection, pull, observation,
                                                  expected_revision=before["revision"])
            observation["observed_at"] = "2026-09-09T02:00:00+00:00"
            observation["reviews"] = [{"id": "review:77", "actor_id": "2", "state": "CHANGES_REQUESTED",
                                       "at": "2026-09-09T01:30:00+00:00"}]
            contributions.observe_pull(connection, pull, observation, expected_revision=baseline["revision"])
        shown = json.loads(self.call("show", key, "--json").stdout)
        row = shown["contribution"]
        self.assertEqual(row["item_id"], added["item"]["id"])
        self.assertTrue(row["needs_you"])
        source = next(source for source in row["attention_sources"] if source["key"] == key)
        self.assertTrue(source["event_ids"])
        arguments = ["ack", key, "--if-revision", shown["revision"], "--json"]
        for event in source["event_ids"]:
            arguments.extend(["--event", event])
        acknowledged = json.loads(self.call(*arguments).stdout)
        self.assertFalse(acknowledged["contribution"]["needs_you"])
        self.assertEqual(acknowledged["contribution"]["local_status"], "planning")
        self.call(*arguments, code=1)
        self.assertEqual(json.loads(self.call("show", key, "--json").stdout), acknowledged)

    def test_ack_of_a_followup_note_answers_its_event_even_once_closed(self):
        """Lead review of build/sd-13732-only at 15c58d143: the dashboard named `sd note resolve` as Resolve's CLI,
        which records no answer; `ack --note` runs the same answer, on an open or a closed followup."""
        from sd_db import contributions
        from sd_db.writes import resolve_note

        pull = "https://github.com/example/project/pull/7"
        key = f"github:{pull}"
        self.file.write_text(json.dumps({"pull_url": pull}))
        self.call("add", "Filed contribution", "--file", self.file, "--json")
        observation = {
            "complete": True, "observed_at": "2026-09-09T01:00:00+00:00",
            "operator": {"id": "1", "login": "operator"},
            "author": {"id": "1", "login": "operator"}, "repo": "example/project",
            "title": "Filed contribution", "state": "open", "head": "a" * 40, "base": "b" * 40,
            "draft": False, "mergeable": "mergeable", "ci": "success", "ci_head": "a" * 40,
            "ci_ids": ["check-run:10"], "why": ["author"], "blocking_labels": [],
            "reviews": [{"id": "review:77", "actor_id": "2", "state": "CHANGES_REQUESTED",
                         "at": "2026-09-09T00:30:00+00:00"}], "events": [],
        }
        with sd_db.connect(sd_db.default_path(self.home)) as connection:
            state = contributions.observe_pull(connection, pull, observation,
                                               expected_revision=contributions.snapshot(connection, key)["revision"])
            note = state["notifications"]["review:review:77"]["note_id"]
            resolve_note(connection, note)  # `sd note resolve`: closed, and still on the operator
        shown = json.loads(self.call("show", key, "--json").stdout)
        self.assertTrue(shown["contribution"]["needs_you"])
        answered = json.loads(self.call("ack", "--note", note, "--json").stdout)
        self.assertEqual(answered["answered"], ["review:review:77"])
        self.assertFalse(json.loads(self.call("show", key, "--json").stdout)["contribution"]["needs_you"])
        self.call("ack", "--note", note, code=1)
        for value in ("9223372036854775808", "0", "-3"):
            with self.subTest(value=value):
                refused = self.call("ack", "--note", value, code=2)
                self.assertIn("--note", refused.stderr)

    def test_dismiss_closes_an_observed_row_with_no_item_and_refuses_a_stale_checkpoint(self):
        from sd_db import contributions

        pull = "https://github.com/example/project/pull/8"
        key = f"github:{pull}"
        observation = {
            "complete": True, "observed_at": "2026-09-09T01:00:00+00:00",
            "operator": {"id": "1", "login": "operator"},
            "author": {"id": "1", "login": "operator"}, "repo": "example/project",
            "title": "Observed contribution", "state": "open", "head": "a" * 40, "base": "b" * 40,
            "draft": False, "mergeable": "mergeable", "ci": "success", "ci_head": "a" * 40,
            "ci_ids": ["check-run:10"], "why": ["author"], "blocking_labels": [],
            "reviews": [], "events": [],
        }
        with sd_db.connect(sd_db.default_path(self.home)) as connection:
            contributions.observe_pull(connection, pull, observation,
                                       expected_revision=contributions.snapshot(connection, key)["revision"])
        shown = json.loads(self.call("show", key, "--json").stdout)
        self.assertEqual(shown["contribution"]["lane"], "awaiting_them")
        arguments = ["dismiss", key, "--if-revision", shown["revision"], "--json"]
        dismissed = json.loads(self.call(*arguments).stdout)
        self.assertEqual(dismissed["contribution"]["lane"], "closed")
        self.assertEqual(dismissed["dismissed"]["state"], "open")
        self.call(*arguments, code=1)
        self.assertEqual(json.loads(self.call("show", key, "--json").stdout), dismissed)


class ContributionRendering(unittest.TestCase):
    """sd:602. The text renderer printed a hand-written tuple, not the row."""

    def render(self, row):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            sd_work._emit_contributions([row], machine=False)
        return output.getvalue()

    def test_a_projected_field_the_renderer_does_not_name_is_printed(self):
        """Measured before the fix: seven live keys never reached the reader.

        `blocking_labels`, `item_id`, `needs_you`, `notification_state`,
        `observed_at`, `repo` and `revision` were all in the projection and
        in no tuple, so `sd task contribution list` dropped them in silence.
        """
        text = self.render({"key": "item:42", "lane": "awaiting_you", "title": "Fix",
                            "blocking_labels": ["needs-rebase"], "repo": "acme/widget",
                            "a_field_invented_after_this_test": "surfaced"})
        for field in ("blocking_labels", "repo", "a_field_invented_after_this_test"):
            self.assertIn(f"  {field}: ", text)
        self.assertIn("needs-rebase", text)

    def test_the_named_fields_still_lead_in_the_order_the_tuple_gives(self):
        """The control: order is still CONTRIBUTION_ORDER, unknown keys follow."""
        text = self.render({"key": "item:42", "lane": "awaiting_you", "title": "Fix",
                            "reasons": ["changes requested"], "event_ids": ["review:7"],
                            "zzz_unknown": "last"})
        self.assertLess(text.index("  reasons:"), text.index("  event_ids:"))
        self.assertLess(text.index("  event_ids:"), text.index("  zzz_unknown:"))

    def test_a_row_of_only_known_fields_renders_exactly_as_before(self):
        """The second control: an ordinary row gains no line from the fix."""
        text = self.render({"key": "item:42", "lane": "merged", "title": "Fix",
                            "local_status": "done", "external_state": "merged",
                            "freshness": "current", "reasons": ["landed"]})
        printed = [line.strip().split(":")[0]
                   for line in text.splitlines() if line.startswith("  ")]
        self.assertEqual(["local", "evidence_verified", "reasons"], printed)

    def test_a_snapshot_prints_its_revision_once(self):
        """The `show` trailer prints `revision`; the loop must not repeat it.

        `revision` is in the projection and was in neither tuple, so it first
        reached the loop when membership stopped being the tuple -- and a
        snapshot then carried the same value on two lines.
        """
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            sd_work._emit_contributions(
                {"key": "item:42", "revision": "r7", "attention": {}, "notifications": {},
                 "contribution": {"key": "item:42", "lane": "merged", "title": "Fix",
                                  "revision": "r7", "repo": "acme/widget"}},
                machine=False)
        text = output.getvalue()
        self.assertEqual(1, len([line for line in text.splitlines()
                                 if line.strip().startswith("revision:")]), text)
        self.assertIn("repo", text)

    def test_a_field_the_header_already_printed_is_not_repeated(self):
        """`lane` and `title` are on the first line; a repeat would be a bug."""
        text = self.render({"key": "item:42", "lane": "awaiting_you", "title": "Fix",
                            "local_status": "planning"})
        self.assertNotIn("  lane:", text)
        self.assertNotIn("  title:", text)
        self.assertNotIn("  local_status:", text)


if __name__ == "__main__":
    unittest.main()
