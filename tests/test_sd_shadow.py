"""`sd shadow sync` writes the tracker's open work as rows and closes nothing.

`gh` here is a recorder on `PATH` rather than `sd_db.testing`'s
`GitHubDouble`: the double serves no issues. The recorder logs one argv per
line, so "the fixture saw no close call" is an assertion about a list rather
than about a mock's call count.
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parents[1]

#: A `gh` that records every argv and answers the four routes this criterion
#: reaches. It never leaves the machine, and it exits 0 for `auth status` so
#: `available()` and `gh_authenticated` both see a usable credential.
GH_RECORDER = """#!/usr/bin/env python3
import json, os, sys

argv = sys.argv[1:]
with open(os.environ["GH_CALLS"], "a", encoding="utf-8") as log:
    log.write(json.dumps(argv) + "\\n")
if argv[:1] == ["auth"]:
    sys.exit(int(os.environ.get("GH_AUTH_CODE", "0")))
if "graphql" in argv:
    mine = os.environ.get("GH_SEARCH_OTHERS") and any("author:@me" in word for word in argv)
    print(os.environ["GH_SEARCH_OTHERS"] if mine else os.environ.get("GH_SEARCH", "{}"))
    sys.exit(0)
if "--method" in argv:
    if "--input" in argv:
        with open(os.environ["GH_CALLS"] + ".bodies", "a", encoding="utf-8") as log:
            log.write(sys.stdin.read() + "\\n")
    if "PATCH" in argv and int(os.environ.get("GH_PATCH_CODE", "0")):
        sys.stderr.write("HTTP 502: Bad Gateway\\n")
        sys.exit(int(os.environ["GH_PATCH_CODE"]))
    print(json.dumps({"html_url": "https://github.com/o/r/issues/9", "state": "closed"}))
    sys.exit(0)
if argv == ["api", "user"]:
    print(json.dumps({"login": "operator"}))
    sys.exit(0)
if os.environ.get("GH_ISSUE") and argv[:1] == ["api"] and "/issues/" in argv[1] and argv[1].rsplit("/", 1)[1].isdigit():
    print(json.dumps({**json.loads(os.environ["GH_ISSUE"]), "number": int(argv[1].rsplit("/", 1)[1]),
                      "html_url": "https://github.com/" + argv[1].split("/", 1)[1]}))
    sys.exit(0)
code = int(os.environ.get("GH_LIST_CODE", "0"))
if code:
    sys.stderr.write("the list call failed\\n")
    sys.exit(code)
print(os.environ.get("GH_OPEN_ISSUES", "[]"))
"""

#: An hour ago, to the second: a fixed date fell out of the collector's 90-day first-run window on
#: 2026-12-05 and failed every test that syncs without `--since` (sd:12384).
_RECENT = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=2)

#: Two open issues, in the shape `sd_db.shadow_sync.QUERY` asks for. The same
#: page answers all four buckets, so the union by url is what makes the row
#: count two rather than eight -- which is the collector's contract, restated
#: here only because a fixture that returned different nodes per bucket would
#: have tested the fixture instead.
TWO_OPEN_ISSUES = {
    "data": {
        "search": {
            "issueCount": 2,
            "pageInfo": {"hasNextPage": False, "endCursor": None},
            "nodes": [
                {
                    "__typename": "Issue",
                    "number": 11,
                    "title": "the installer leaves a stale lock",
                    "url": "https://github.com/o/r/issues/11",
                    "state": "OPEN",
                    "updatedAt": _RECENT.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "author": {"login": "example"},
                    "repository": {"nameWithOwner": "o/r"},
                },
                {
                    "__typename": "Issue",
                    "number": 12,
                    "title": "the dashboard counts a retired item",
                    "url": "https://github.com/o/r/issues/12",
                    "state": "OPEN",
                    "updatedAt": (_RECENT + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "author": {"login": "example"},
                    "repository": {"nameWithOwner": "o/r"},
                },
            ],
        }
    }
}


#: The same two issues on a fixed past day, for the tests that sync an explicit window around it.
HISTORICAL_ISSUES = json.loads(json.dumps(TWO_OPEN_ISSUES))
for _node, _hour in zip(HISTORICAL_ISSUES["data"]["search"]["nodes"], (10, 11), strict=True):
    _node["updatedAt"] = f"2026-09-06T{_hour}:00:00Z"


def load(name: str, filename: str | None = None):
    """Import a `bin/` module by path -- `bin/` is not a package.

    A module already in `sys.modules` from that same file is handed back
    rather than executed again; see the same helper in
    `tests/test_sd_handoff_rows.py` for what re-executing `sd_lib` did to
    every other module in a `unittest discover` process.
    """
    # A command in `bin/`, a helper module in `lib/sd_pack/` (sd:11310).
    path = str(next(path for folder in ("bin", "lib/sd_pack")
                    if (path := REPO_ROOT / folder / (filename or f"{name}.py")).is_file()))
    already = sys.modules.get(name)
    if already is not None and getattr(already, "__file__", None) == path:
        return already
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_file_location(name, path, loader=loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


if str(REPO_ROOT / "bin") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "bin"))
    sys.path.insert(1, str(REPO_ROOT / "lib" / "sd_pack"))

sd_lib = load("sd_lib")
sd_handoff_rows = load("sd_handoff_rows")
sd_shadow = load("sd_shadow")

import sd_db  # noqa: E402 - after the path juggling above
import sd_db.database  # noqa: E402
import sd_db.remote  # noqa: E402


class Args:
    """A namespace the verbs read, built per call rather than parsed."""

    def __init__(self, **fields):
        self.__dict__.update(fields)


class ShadowCase(unittest.TestCase):
    """A scratch home with a real database, a checkout, and a recording `gh`."""

    def setUp(self) -> None:
        self._scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self._scratch.cleanup)
        self.home = Path(self._scratch.name).resolve()
        # `HOME` before any row is written: a row's `repo` is its `~/...` key
        # (sd:1439), and a fixture written under the real home would hold a
        # key that `publish`, reading under this one, can never match.
        self.environment(HOME=str(self.home))
        sd_db.initialise(home=self.home)

        self.root = self.home / "checkout"
        item_dir = self.root / sd_lib.WORK_DIR / "an-item"
        item_dir.mkdir(parents=True)
        (item_dir / "prd.md").write_text("# an item\n", encoding="utf-8")
        for args in (["init", "-q"], ["config", "user.email", "t@example.invalid"],
                     ["config", "user.name", "Test"], ["add", "-A"],
                     ["commit", "-qm", "first"]):
            subprocess.run(["git", "-C", str(self.root), *args], check=True,
                           capture_output=True)
        self.root = self.root.resolve()
        self.item_dir = self.root / sd_lib.WORK_DIR / "an-item"

        self.connection = sd_db.connect(sd_db.default_path(self.home), write=True)
        self.addCleanup(self.connection.close)
        self.repo = sd_lib.stored_repo(self.root)
        sd_db.writes.upsert_repo(self.connection, self.repo)
        self.item = sd_db.writes.create_item(
            self.connection,
            kind="task",
            title="an item",
            status="in_progress",
            repo=self.repo,
            source=sd_lib.ITEM_ROW_SOURCE,
            external_id=sd_lib.external_id(self.root, self.item_dir),
        )

        self.calls = self.home / "gh-calls"
        fake_bin = self.home / "fake-bin"
        fake_bin.mkdir()
        gh = fake_bin / "gh"
        gh.write_text(GH_RECORDER, encoding="utf-8")
        gh.chmod(0o755)
        self.environment(
            GH_CALLS=str(self.calls),
            PATH=f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
        )
        # `sd shadow sync` runs every tracker in `sd_db.TRACKERS`, and the
        # Jira path reads its host and credential from the environment. On a
        # machine whose shell exports them, a test that left them in place
        # would send the operator's token to the operator's Jira. Unset, the
        # library answers `configured=False` before any request.
        self.unset_environment("JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN", "JIRA_JQL")
        previous = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)

    def environment(self, **values: str) -> None:
        """Set env vars for this test and put back what was there."""
        for key, value in values.items():
            was = os.environ.get(key)
            os.environ[key] = value
            self.addCleanup(lambda k=key, v=was: os.environ.__setitem__(k, v) if v is not None
                            else os.environ.pop(k, None))

    def unset_environment(self, *keys: str) -> None:
        """Remove env vars for this test and put back what was there."""
        for key in keys:
            was = os.environ.pop(key, None)
            if was is not None:
                self.addCleanup(os.environ.__setitem__, key, was)

    def run_verb(self, handler, **fields) -> tuple[int, str]:
        """One verb, with its printed lines captured."""
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = handler(Args(**fields))
        return code, buffer.getvalue()

    def gh_calls(self) -> list[list[str]]:
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def shadow_rows(self) -> list[dict]:
        rows = self.connection.execute(
            "SELECT url, kind, state, title, repo FROM shadow ORDER BY url")
        return [dict(row) for row in rows]



class EnvironmentHelperTests(unittest.TestCase):
    """sd:1002: the fixture's own environment helpers put back exactly what was there."""

    def test_a_value_that_was_empty_comes_back_empty_and_an_absent_one_absent(self) -> None:
        with patch.dict(os.environ, {"SD_SHADOW_PROBE_EMPTY": ""}):
            os.environ.pop("SD_SHADOW_PROBE_ABSENT", None)
            probe = ShadowCase("environment")  # setUp is not run, so only the helper's cleanups are registered
            probe.environment(SD_SHADOW_PROBE_EMPTY="x", SD_SHADOW_PROBE_ABSENT="y")
            probe.doCleanups()
            self.assertEqual(os.environ.get("SD_SHADOW_PROBE_EMPTY"), "")
            self.assertIsNone(os.environ.get("SD_SHADOW_PROBE_ABSENT"))

class TheRows(ShadowCase):
    """What one sync writes, and what it never asks for."""

    def test_shadow_sync_writes_the_open_issues_and_closes_nothing(self):
        """Two open issues in, two rows out, and no call that would close one."""
        self.environment(GH_SEARCH=json.dumps(TWO_OPEN_ISSUES))
        code, out = self.run_verb(sd_shadow.shadow_sync, strict=True)

        self.assertEqual(0, code)
        self.assertIn("wrote 2 shadow row(s)", out)
        self.assertEqual(
            ["https://github.com/o/r/issues/11", "https://github.com/o/r/issues/12"],
            [row["url"] for row in self.shadow_rows()])
        self.assertEqual(["open", "open"], [row["state"] for row in self.shadow_rows()])
        # The clause, as a fact about the argv list rather than about a mock:
        # nothing was asked to write, at all, anywhere.
        for call in self.gh_calls():
            self.assertNotIn("--method", call, call)
            self.assertNotIn("close", call, call)


class TheIssueLoop(ShadowCase):
    """Pack sd:15778: after the syncs, an ordinary run files each new outside issue of a `file` repository as one
    planning item, and closes the issue of each such item that is done. The `gh` here is the recorder."""

    def setUp(self) -> None:
        super().setUp()
        self.policy("file")
        self.connection.execute("UPDATE repo SET remote = 'https://github.com/o/r' WHERE path = ?", (self.repo,))
        self.unset_environment("LEAK_GUARD_PATTERNS")  # the operator's override names their own pattern file
        # The two issues are someone else's: the `author:@me` search finds none (`GH_SEARCH_OTHERS` answers it).
        # No pattern file under this home: the privacy-pattern scan cannot pass, whatever the machine holds.
        nothing = {"data": {"search": {"issueCount": 0, "pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []}}}
        self.environment(GH_SEARCH=json.dumps(TWO_OPEN_ISSUES), SYSTEM_TOOLS_CONFIG=str(self.home / "no-config"),
                         GH_SEARCH_OTHERS=json.dumps(nothing),
                         GH_ISSUE=json.dumps({"title": "the installer leaves a stale lock", "body": "steps", "state": "open"}))

    def policy(self, word: str) -> None:
        self.connection.execute("UPDATE repo SET declarations = ? WHERE path = ?",
                                (json.dumps({"policy": {"issues": word}}), self.repo))

    def filed(self) -> dict[str, dict]:
        return {row["external_id"]: dict(row) for row in self.connection.execute(
            "SELECT id, status, external_id FROM item WHERE source = 'task-ref' ORDER BY id")}

    def writes(self) -> list[list[str]]:
        return [call for call in self.gh_calls() if "--method" in call]

    def bodies(self) -> list[dict]:
        log = Path(str(self.calls) + ".bodies")
        return [json.loads(line) for line in log.read_text().splitlines() if line] if log.exists() else []

    def lines(self, out: str) -> list[str]:
        return [line for line in out.splitlines() if line.startswith("shadow sync[issue loop]: ")]

    def test_each_new_issue_becomes_one_planning_item_and_a_second_run_files_none(self):
        code, out = self.run_verb(sd_shadow.shadow_sync, strict=True)
        self.assertEqual(code, 0, out)
        self.assertEqual({ref: row["status"] for ref, row in self.filed().items()},
                         {"github:o/r#11": "planning", "github:o/r#12": "planning"})
        self.assertIn("shadow sync[issue loop]: filed 2 item(s), closed 0 issue(s)", out)
        code, out = self.run_verb(sd_shadow.shadow_sync, strict=True)
        self.assertEqual((code, self.lines(out), len(self.filed()), self.writes()), (0, [], 2, []))

    def test_issues_the_operator_opened_are_not_filed(self):
        """Review of sd:15778: every search answers the two issues, `author:@me` too, so the store marks them the
        operator's own. Nothing is filed, nothing is read and nothing is written."""
        self.environment(GH_SEARCH_OTHERS="")
        code, out = self.run_verb(sd_shadow.shadow_sync, strict=True)
        self.assertEqual((code, self.lines(out), self.filed(), self.writes()), (0, [], {}, []))
        self.assertEqual([call for call in self.gh_calls() if call[:1] == ["api"] and "graphql" not in call], [])

    def test_a_read_repository_and_a_recovery_run_file_nothing_and_say_nothing(self):
        self.policy("read")
        code, out = self.run_verb(sd_shadow.shadow_sync, strict=True)
        self.assertEqual((code, self.lines(out), self.filed()), (0, [], {}))
        self.policy("file")
        code, out = self.run_verb(sd_shadow.shadow_sync, since=_RECENT - timedelta(hours=1))
        self.assertEqual((self.lines(out), self.filed()), ([], {}))

    def test_a_done_item_closes_its_issue_and_an_unchecked_text_is_the_neutral_line(self):
        self.run_verb(sd_shadow.shadow_sync, strict=True)
        item = self.filed()["github:o/r#11"]["id"]
        sd_db.writes.transition(self.connection, item, "done", who="operator", reason="fixed the stale lock")
        code, out = self.run_verb(sd_shadow.shadow_sync, strict=True)
        self.assertEqual(code, 0, out)
        self.assertEqual([call[1:4] for call in self.writes()],
                         [["--method", "POST", "repos/o/r/issues/11/comments"], ["--method", "PATCH", "repos/o/r/issues/11"]])
        comment, close = self.bodies()
        self.assertIn(sd_db.forge.NEUTRAL, comment["body"])
        self.assertNotIn("fixed the stale lock", comment["body"])
        self.assertEqual(close, {"state": "closed", "state_reason": "completed"})
        self.assertIn(f"shadow sync[issue loop]: closed: github:o/r#11 (sd:{item})", out)
        self.assertIn(f"shadow sync[issue loop]: held: github:o/r#11 (sd:{item}): the comment is the neutral line: "
                      "the check found ", out)
        note = self.connection.execute("SELECT body FROM note WHERE item = ? ORDER BY id DESC LIMIT 1", (item,)).fetchone()
        self.assertIn("the comment is the neutral line", note["body"])  # the hold, where the operator reads the item
        self.run_verb(sd_shadow.shadow_sync, strict=True)
        self.assertEqual(len(self.writes()), 2)  # once

    def test_an_issue_another_person_holds_is_named_when_the_run_did_nothing_else(self):
        """Pack sd:15875, slice 3: the run's only line is the lost take, so the verb has to print for it alone."""
        self.run_verb(sd_shadow.shadow_sync, strict=True)
        item = self.filed()["github:o/r#11"]["id"]
        self.connection.execute("UPDATE item SET status = 'in_progress' WHERE id = ?", (item,))
        sd_db.writes.set_setting(self.connection, "sd.ticket_guard", "on")
        self.environment(GH_ISSUE=json.dumps({"state": "open", "assignees": [{"login": "example"}]}))
        code, out = self.run_verb(sd_shadow.shadow_sync, strict=True)
        self.assertEqual((code, self.writes()), (0, []), out)
        self.assertIn(f"shadow sync[issue loop]: taken: github:o/r#11 (sd:{item}): example", self.lines(out))

    def test_a_text_the_check_passes_is_posted_with_the_reason(self):
        self.run_verb(sd_shadow.shadow_sync, strict=True)
        item = self.filed()["github:o/r#11"]["id"]
        sd_db.writes.transition(self.connection, item, "done", who="operator", reason="fixed the stale lock")
        with patch.object(sd_shadow, "public_check", return_value=lambda slug, text: []):
            self.run_verb(sd_shadow.shadow_sync, strict=True)
        self.assertIn("Closed as completed.\n\nReason: fixed the stale lock", self.bodies()[0]["body"])

    def test_the_check_is_file_issues_and_reads_the_comment_for_its_repository(self):
        check = sd_shadow.public_check(self.connection)
        found = check("o/r", "Closed as completed.\n\nReason: see sd:12 on build.internal")
        self.assertIn("item reference", found)
        self.assertIn("host name", found)
        self.assertTrue(any("privacy-pattern" in line for line in check("o/r", "Closed as completed.")), "no scan, no pass")

    def test_a_failed_close_fails_a_strict_run_and_the_next_run_closes_without_a_second_comment(self):
        self.run_verb(sd_shadow.shadow_sync, strict=True)
        item = self.filed()["github:o/r#12"]["id"]
        sd_db.writes.transition(self.connection, item, "done", who="operator", reason="fixed")
        self.environment(GH_PATCH_CODE="1")
        code, out = self.run_verb(sd_shadow.shadow_sync, strict=True)
        self.assertEqual(code, 1, out)
        self.assertIn(f"shadow sync[issue loop]: not done, retried next run: github:o/r#12 (sd:{item}): the close failed, "
                      "the issue is not recorded closed: HTTP 502: Bad Gateway", out)
        self.assertEqual(self.run_verb(sd_shadow.shadow_sync)[0], 0)  # not strict: named, not failed
        self.environment(GH_PATCH_CODE="0")
        code, out = self.run_verb(sd_shadow.shadow_sync, strict=True)
        self.assertEqual(code, 0, out)
        self.assertEqual([call[2] for call in self.writes()], ["POST", "PATCH", "PATCH", "PATCH"])

    def test_a_broken_owner_preset_stops_neither_the_sync_nor_the_loop(self):
        """sd:15833: the sync read every repository's policy too, so the verb ended before the loop began."""
        sd_db.writes.upsert_repo(self.connection, "/srv/example/broken", remote="https://github.com/broken-org/tool")
        sd_db.writes.set_setting(self.connection, "policy.owner.broken_org", "{not json")
        _code, out = self.run_verb(sd_shadow.shadow_sync, strict=True)
        self.assertEqual(len(self.filed()), 2, out)
        self.assertIn("broken: its policy does not read", out)

    def test_the_loop_takes_the_verbs_budgets(self):
        """sd:15827: the pass ran on its own, whatever the operator asked."""
        for given in ({"max_requests": 7, "max_seconds": 9.5}, {}):
            with self.subTest(given), patch.object(sd_db, "issue_loop", return_value=sd_db.forge.Looped()) as loop:
                self.run_verb(sd_shadow.shadow_sync, **given)
                options = loop.call_args.kwargs
                self.assertEqual({name: value for name, value in options.items() if name != "check"}, given)

    def test_a_held_lock_is_named_and_is_no_failure(self):
        with patch.object(sd_db, "issue_loop", side_effect=sd_db.shadow_sync.SyncBusy("another shadow sync is already running")):
            code, out = self.run_verb(sd_shadow.shadow_sync, strict=True)
        self.assertEqual((code, self.lines(out)),
                         (0, ["shadow sync[issue loop]: not run: another shadow sync is already running"]))


class TheMentionWindow(unittest.TestCase):
    """sd:8200: a Jira run reads mentions inside `sd.jira_recent_days`; unset is the library's 30."""

    def test_the_jira_run_is_given_the_configured_days(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "sd-ai-command-pack" / "config.json"
            path.parent.mkdir(parents=True)
            asked = []
            library = MagicMock(TRACKERS=("github", "jira"))
            library.sync_shadow.side_effect = lambda _connection, **options: asked.append(options)
            rows = MagicMock(library=lambda: library)
            for written, days in (({"jira_recent_days": "7"}, 7), ({}, "absent")):
                with self.subTest(days=days), patch.dict(os.environ, {"XDG_CONFIG_HOME": home}), \
                        patch.object(sd_shadow, "_rows", return_value=rows), \
                        patch.object(sd_shadow, "report_sync", return_value=0), \
                        patch.object(sd_shadow.importlib.util, "find_spec", return_value=True):
                    path.write_text(json.dumps({"config": {"sd": written}}), encoding="utf-8")
                    asked.clear()
                    sd_shadow.shadow_sync(MagicMock(since=None, until=None, max_requests=None,
                                                    max_seconds=None, strict=False))
                    self.assertEqual([options.get("mention_days", "absent") for options in asked],
                                     ["absent", days])


class TheShadowSync(ShadowCase):
    """The verb over `sd_db.sync_shadow`: what it reports and what it returns."""

    def test_a_held_cursor_is_reported_and_the_rows_are_still_written(self):
        """The collector writes rows on a partial collect; the verb says both."""
        self.environment(GH_AUTH_CODE="1")
        code, out = self.run_verb(sd_shadow.shadow_sync, strict=False)
        self.assertEqual(0, code)
        self.assertIn("cursor held", out)
        self.assertNotIn("cursor moved", out)

    def test_strict_turns_a_held_cursor_into_a_non_zero_exit(self):
        """The same run, for a caller that schedules it and wants to be told."""
        self.environment(GH_AUTH_CODE="1")
        code, _ = self.run_verb(sd_shadow.shadow_sync, strict=True)
        self.assertEqual(1, code)

    def test_a_successful_collect_moves_the_cursor_and_says_from_where(self):
        self.environment(GH_SEARCH=json.dumps(TWO_OPEN_ISSUES))
        _, out = self.run_verb(sd_shadow.shadow_sync, strict=True)
        self.assertIn("cursor moved to cover from", out)

    def test_the_four_buckets_are_all_asked_and_the_union_is_by_url(self):
        """Four searches, one page each, two rows: the union is the collector's."""
        self.environment(GH_SEARCH=json.dumps(TWO_OPEN_ISSUES))
        self.run_verb(sd_shadow.shadow_sync, strict=True)
        searches = [call for call in self.gh_calls() if "graphql" in call]
        # The four buckets, then the three pull request alert searches: author and requested (sd:6712), and
        # mentioned (sd:8142), then the issue mention search (sd:8142).
        self.assertEqual(8, len(searches))
        self.assertEqual(2, len(self.shadow_rows()))

    def test_a_second_run_updates_the_rows_rather_than_duplicating_them(self):
        """`shadow` is keyed by url, and a mirror that grew every run is a log."""
        self.environment(GH_SEARCH=json.dumps(TWO_OPEN_ISSUES))
        self.run_verb(sd_shadow.shadow_sync, strict=True)
        # sd:12408: the second run must itself write its rows; a run that
        # rejected the fixture left the first run's two rows and passed.
        # The first run moved the cursor past the fixture's dates, so the
        # second reads them back through a recovery window.
        code, out = self.run_verb(sd_shadow.shadow_sync, strict=True,
                                  since=_RECENT - timedelta(hours=1))
        self.assertEqual(0, code, out)
        self.assertIn("wrote 2 shadow row(s)", out)
        self.assertEqual(2, len(self.shadow_rows()))


class TheShadowSyncWaitsOutALock(unittest.TestCase):
    """sd:8721: a write lock held past one `busy_timeout` delays the sync, not fails it."""

    def test_a_lock_released_after_two_seconds_lets_the_sync_write(self):
        import sqlite3
        import threading

        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / "sd.db"
            sqlite3.connect(path).execute("CREATE TABLE marks (id INTEGER)").connection.close()
            holder = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
            holder.execute("BEGIN IMMEDIATE")
            release = threading.Timer(2, holder.execute, ("COMMIT",))

            def sync_shadow(connection, **_options):
                with sd_db.transaction(connection):
                    connection.execute("INSERT INTO marks VALUES (1)")
                return TheShadowSyncOverTrackers.Synced()

            library = MagicMock(TRACKERS=("github",), sync_shadow=sync_shadow)
            # A 100 ms busy_timeout stands in for the 5 s one the lock outlasts.
            opened = sqlite3.connect(path, isolation_level=None, timeout=0.1)
            release.start()
            try:
                with patch.object(sd_handoff_rows, "library", return_value=library), \
                        patch.object(sd_handoff_rows, "connect", return_value=opened), \
                        contextlib.redirect_stdout(io.StringIO()):
                    code = sd_shadow.shadow_sync(Args(strict=True))
            finally:
                release.join()
                holder.close()
            self.assertEqual(0, code)
            with contextlib.closing(sqlite3.connect(path)) as check:
                self.assertEqual([(1,)], check.execute("SELECT id FROM marks").fetchall())


class TheShadowSyncStaysHubOnly(unittest.TestCase):
    """sd:8721 review: the `Patient` wrap must not hide a hub connection from `HubOnly`."""

    class HubConnection(sd_db.remote.Connection):
        """A `remote.Connection` that reached no hub: the refusal must come first."""

        def __init__(self):  # noqa: D107 - no socket
            self.host, self.port = "hub.example.test", 8769

        def execute(self, sql, parameters=()):
            raise AssertionError(f"a satellite sync sent {sql!r}")

        def close(self):
            pass

    def test_served_by_sees_the_hub_through_a_patient(self):
        wrapped = sd_db.database.Patient(self.HubConnection())
        self.assertEqual("hub.example.test:8769", sd_db.database.served_by(wrapped))

    def test_a_satellite_sync_exits_hub_only(self):
        with patch.object(sd_handoff_rows, "connect", return_value=self.HubConnection()), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = sd_shadow.shadow_sync(Args(strict=True))
        self.assertEqual(sd_shadow.EXIT_HUB_ONLY, code)


class TheShadowSyncOverTrackers(unittest.TestCase):
    """sd:361 step 6: the verb runs every tracker the library names.

    The library is a fake here on purpose. The pinned `sd_db` may or may not
    export `TRACKERS`, and the Jira branches -- the `not collected` line, the
    strict exit that a failed configured collect earns, the recovery skip --
    are the verb's to prove whatever the pin holds. The one control that the
    pin can lag is `TheShadowSync` above, on the real library.
    """

    class Synced:
        """`Synced`-shaped, with `report()` under this test's control."""

        def __init__(self, *, ok=True, reason="", configured=True, lines=()):
            self.written, self.window_start = 0, "2026-09-06T10:00:00Z"
            self.watermark_moved, self.ok = ok, ok
            self.reason, self.truncated, self.configured = reason, [], configured
            self._lines = list(lines)

        def report(self):
            return ["shadow sync: 0 row(s), watermark moved", *self._lines]

    class Library:
        """The two names the verb reads off `sd_db`, and the calls it made.

        `trackers=None` leaves `TRACKERS` unset altogether, as a pin before
        system #338 does.
        """

        def __init__(self, answers, trackers=("github", "jira")):
            self.answers, self.calls = answers, []
            if trackers is not None:
                self.TRACKERS = trackers

        def sync_shadow(self, connection, **options):
            # Defaulted as the library defaults it, so a verb that never
            # passes `tracker` fails these tests on their assertions rather
            # than on a `KeyError` in the fake.
            self.calls.append(options)
            return self.answers[options.get("tracker", "github")]

    def sync(self, answers, trackers=("github", "jira"), **fields):
        library = self.Library(answers, trackers)
        output = io.StringIO()
        with patch.object(sd_handoff_rows, "library", return_value=library), \
                patch.object(sd_handoff_rows, "connect", return_value=MagicMock()), \
                contextlib.redirect_stdout(output):
            code = sd_shadow.shadow_sync(Args(**fields))
        return code, output.getvalue().splitlines(), library.calls

    def test_an_unconfigured_tracker_is_one_line_and_does_not_fail_strict(self):
        """The item's second acceptance line: unconfigured Jira is not a failure."""
        code, lines, calls = self.sync({
            "github": self.Synced(lines=["shadow sync: contribution detail backlog: 3 queued"]),
            "jira": self.Synced(ok=False, configured=False,
                                reason="JIRA_BASE_URL and JIRA_EMAIL not set"),
        }, strict=True)
        self.assertEqual(0, code, lines)
        self.assertIn("shadow sync[jira]: not collected (JIRA_BASE_URL and JIRA_EMAIL not set)",
                      lines)
        self.assertEqual(1, len([line for line in lines if "[jira]" in line]), lines)
        self.assertEqual(["github", "jira"], [call.get("tracker") for call in calls])

    def test_a_forwarded_line_loses_the_library_head_before_gaining_the_verbs(self):
        """`Synced.report` writes `shadow sync: ` on every line; the verb must
        not stack its own head on top of it."""
        _, lines, _ = self.sync({
            "github": self.Synced(lines=["shadow sync: contribution detail backlog: 3 queued",
                                         "a line without the head"]),
            "jira": self.Synced(ok=False, configured=False, reason="JIRA_BASE_URL not set"),
        })
        self.assertIn("shadow sync[github]: contribution detail backlog: 3 queued", lines)
        self.assertIn("shadow sync[github]: a line without the head", lines)
        self.assertEqual([], [line for line in lines if "shadow sync[github]: shadow sync:" in line])
        self.assertTrue(all(line.startswith("shadow sync[") for line in lines), lines)

    def test_a_configured_tracker_that_fails_still_fails_strict(self):
        """CONTROL for the line above: `configured` is what earns the pass,
        not the tracker's name."""
        reason = ("Jira rejected the credentials (401 Unauthorized); "
                  "check JIRA_EMAIL and JIRA_API_TOKEN")
        code, lines, _ = self.sync({
            "github": self.Synced(),
            "jira": self.Synced(ok=False, configured=True, reason=reason),
        }, strict=True)
        self.assertEqual(1, code, lines)
        self.assertIn(f"shadow sync[jira]: cursor held: {reason}", lines)
        self.assertEqual(f"shadow sync[jira]: cursor held: {reason}", lines[3], lines)

    def test_an_unwindowed_custom_query_says_it_covered_no_window(self):
        """pack sd:5376: a `JIRA_JQL` run succeeds with no window and holds the cursor."""
        custom = self.Synced()
        custom.window_start, custom.watermark_moved = "", False
        code, lines, _ = self.sync({"github": self.Synced(), "jira": custom}, strict=True)
        self.assertEqual(0, code, lines)
        self.assertIn("shadow sync[jira]: custom JIRA_JQL ran unwindowed; cursor held", lines)
        self.assertEqual([], [line for line in lines if "from ;" in line or "from  " in line], lines)

    def test_a_bounded_run_is_githubs_alone_and_says_so_for_the_rest(self):
        """The 2026-09-12 decision: the recovery flags cannot reach Jira."""
        code, lines, calls = self.sync({
            "github": self.Synced(),
            "jira": self.Synced(ok=False, configured=True, reason="never asked"),
        }, since=datetime(2026, 9, 6, 10, tzinfo=timezone.utc))
        self.assertEqual(0, code, lines)
        self.assertEqual(["github"], [call.get("tracker") for call in calls])
        self.assertIn("shadow sync[jira]: skipped (recovery window is GitHub's)", lines)

    def test_off_the_verb_names_no_such_tracker(self):
        """sd:16365: Jira is a built-in plugin; off, it is not synced and has no line, on a recovery run either."""
        for fields in ({}, {"since": datetime(2026, 9, 6, 10, tzinfo=timezone.utc)}):
            with self.subTest(fields=fields), patch("sd_lib.machine_config", return_value={"plugins_off": ["jira"]}):
                code, lines, calls = self.sync({"github": self.Synced()}, **fields)
                self.assertEqual((0, ["github"]), (code, [call.get("tracker") for call in calls]))
                self.assertEqual([], [line for line in lines if "jira" in line.lower()], lines)

    def test_a_config_that_does_not_read_refuses_before_any_sync(self):
        import sd_lib
        import sd_main_base

        for config, refusal in (({"plugins_off": "jira"}, sd_main_base.Refusal), (sd_lib.ConfigError("bad file"), sd_lib.ConfigError)):
            library = self.Library({}, ("github", "jira"))
            with self.subTest(config=config), patch("sd_lib.machine_config", side_effect=[config]), \
                    patch.object(sd_handoff_rows, "library", return_value=library), \
                    patch.object(sd_handoff_rows, "connect") as connect, self.assertRaises(refusal):
                sd_shadow.shadow_sync(Args())
            self.assertEqual([], library.calls)
            connect.assert_not_called()

    def test_a_pin_without_the_export_runs_github_alone(self):
        """The `getattr` default, so the verb's tests pass at either pin."""
        self.assertFalse(hasattr(self.Library({}, None), "TRACKERS"))
        code, lines, calls = self.sync({"github": self.Synced()}, trackers=None)
        self.assertEqual(0, code, lines)
        self.assertEqual(["github"], [call.get("tracker") for call in calls])
        self.assertEqual([], [line for line in lines if "[jira]" in line], lines)


class TheShadowRecoveryArguments(unittest.TestCase):
    """Bad recovery bounds must stop before the library or database is opened."""

    @classmethod
    def setUpClass(cls):
        cls.command = load("sd_main")

    def refuse_before_database(self, *options):
        error = io.StringIO()
        with patch.object(sd_handoff_rows, "library") as library, \
                patch.object(sd_handoff_rows, "connect") as connect, \
                contextlib.redirect_stderr(error):
            code = self.command.main(["shadow", "sync", *options])
        self.assertNotEqual(0, code, options)
        self.assertNotIn("Traceback", error.getvalue())
        library.assert_not_called()
        connect.assert_not_called()
        return error.getvalue()

    def test_invalid_or_naive_timestamps_refuse_before_database_access(self):
        for flag in ("--since", "--until"):
            for value in ("2026-09-06", "2026-09-06T10:00:00", "2026-09-06 10:00:00Z",
                          "2026-02-30T10:00:00Z", "2026-09-06T25:00:00Z",
                          "2026-09-06T10:00:00+01:60", "2026-09-06T10:00:00+25:00",
                          "not-a-time"):
                with self.subTest(flag=flag, value=value):
                    self.assertIn("timestamp", self.refuse_before_database(flag, value))

    def test_invalid_limits_refuse_before_database_access(self):
        cases = {
            "--max-requests": ("0", "-1", "1.5", "nan", "inf", "bad"),
            "--max-seconds": ("0", "-1", "nan", "inf", "-inf", "1e999", "bad"),
        }
        for flag, values in cases.items():
            for value in values:
                with self.subTest(flag=flag, value=value):
                    self.assertIn("positive", self.refuse_before_database(f"{flag}={value}"))

    def test_reversed_and_future_windows_refuse_before_database_access(self):
        for options in (
            ("--since", "2026-09-07T00:00:00Z", "--until", "2026-09-06T00:00:00Z"),
            ("--since", "9999-01-01T00:00:00Z"),
            ("--until", "9999-01-01T00:00:00Z"),
        ):
            with self.subTest(options=options):
                self.refuse_before_database(*options)


class TheShadowSyncRefusals(unittest.TestCase):
    """sd:2898: the library's two refusals are one stderr line and an exit code each.

    Since system #199 `sync_shadow` raises `SyncBusy` while another sync holds
    the lock, and `HubOnly` on a satellite. The real classes are raised here,
    so the verb is proven against the pinned library's types, not stand-ins.
    """

    @classmethod
    def setUpClass(cls):
        cls.command = load("sd_main")

    def refused(self, error):
        library = MagicMock(TRACKERS=("github", "jira"))
        library.sync_shadow.side_effect = error
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sd_handoff_rows, "library", return_value=library), \
                patch.object(sd_handoff_rows, "connect", return_value=MagicMock()) as connect, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.command.main(["shadow", "sync", "--strict"])
        connect.return_value.close.assert_called_once()
        self.assertEqual("", out.getvalue())
        return code, err.getvalue().splitlines()

    def test_a_held_lock_is_one_line_and_the_busy_code(self):
        from sd_db.shadow_sync import SyncBusy

        code, lines = self.refused(SyncBusy("another shadow sync is already running"))
        self.assertEqual(sd_shadow.EXIT_BUSY, code)
        self.assertEqual(["sd: another shadow sync is already running"], lines)

    def test_a_satellite_is_one_line_and_the_hub_only_code(self):
        from sd_db.remote import HubOnly

        code, lines = self.refused(HubOnly("shadow sync", "hub.example.test"))
        self.assertEqual(sd_shadow.EXIT_HUB_ONLY, code)
        self.assertEqual(1, len(lines), lines)
        self.assertTrue(lines[0].startswith("sd: shadow sync runs on the sd hub only;"), lines)

    def test_the_two_codes_differ_from_each_other_and_from_strict(self):
        self.assertEqual(4, len({0, 1, sd_shadow.EXIT_BUSY, sd_shadow.EXIT_HUB_ONLY}))

    def test_a_library_without_sync_busy_still_maps_hub_only(self):
        """A library older than system #199 has no `SyncBusy`; the verb still runs there."""
        from sd_db import remote

        older = MagicMock(spec=[])
        real = importlib.import_module
        with patch.object(sd_shadow.importlib, "import_module",
                          side_effect=lambda name: older if name == "sd_db.shadow_sync" else real(name)):
            self.assertEqual({remote.HubOnly: sd_shadow.EXIT_HUB_ONLY}, sd_shadow.refusals())

    def test_the_help_names_both_codes(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(0, self.command.main(["shadow", "sync", "--help"]))
        text = " ".join(out.getvalue().split())
        self.assertIn(f"{sd_shadow.EXIT_HUB_ONLY} on a satellite", text)
        self.assertIn(f"{sd_shadow.EXIT_BUSY} while another shadow sync holds the lock", text)


class TheShadowSyncLock(ShadowCase):
    """CONTROL for the refusals above, on the real library: a held lock reaches the CLI as exit 4."""

    def test_a_sync_under_a_held_lock_is_refused_in_one_line(self):
        from sd_db.shadow_sync import sync_lock

        command = load("sd_main")
        out, err = io.StringIO(), io.StringIO()
        with sync_lock(self.connection), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = command.main(["shadow", "sync", "--strict"])
        self.assertEqual(sd_shadow.EXIT_BUSY, code, err.getvalue())
        self.assertEqual(1, len(err.getvalue().splitlines()), err.getvalue())
        self.assertIn("another shadow sync is already running", err.getvalue())
        self.assertEqual([], self.shadow_rows())


class TheShadowRecoveryWindow(ShadowCase):
    """The real collector receives explicit controls and preserves its cursor contract."""

    @classmethod
    def setUpClass(cls):
        cls.command = load("sd_main")

    def command_sync(self, *options):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = self.command.main(["shadow", "sync", *options])
        return code, output.getvalue()

    def test_ordinary_sync_keeps_the_library_defaults(self):
        self.environment(GH_SEARCH=json.dumps(TWO_OPEN_ISSUES))
        with patch.object(sd_db, "sync_shadow", wraps=sd_db.sync_shadow) as sync:
            code, _ = self.command_sync("--strict")
        self.assertEqual(0, code)
        # One call per tracker the library names, in its order, carrying the
        # tracker and nothing else: the limits stay the library's defaults.
        # A scheduled run also files alerts: GitHub's pull request and issue alerts (sd:6712), Jira's issue
        # alerts (sd:8142).
        self.assertEqual([{"tracker": name, "alerts": True} for name in sd_db.TRACKERS],
                         [call.kwargs for call in sync.call_args_list])
        self.assertEqual(2, len(self.shadow_rows()))

    def test_explicit_bounds_and_limits_reach_the_real_library(self):
        self.environment(GH_SEARCH=json.dumps(HISTORICAL_ISSUES))
        with patch.object(sd_db, "sync_shadow", wraps=sd_db.sync_shadow) as sync:
            code, _ = self.command_sync(
                "--strict", "--since", "2026-09-06T12:00:00.750+02:00",
                "--until", "2026-09-06T11:00:00.250Z",
                "--max-requests", "4", "--max-seconds", "15.5")
        self.assertEqual(0, code)
        # Bounded, so GitHub's call is the only one; the flags are its.
        self.assertEqual([{
            "tracker": "github",
            "since": datetime(2026, 9, 6, 10, tzinfo=timezone.utc),
            "now": datetime(2026, 9, 6, 11, tzinfo=timezone.utc),
            "max_requests": 4, "max_seconds": 15.5,
        }], [call.kwargs for call in sync.call_args_list])
        self.assertEqual(2, len(self.shadow_rows()))

    def test_one_optional_limit_does_not_override_other_defaults(self):
        self.environment(GH_SEARCH=json.dumps(TWO_OPEN_ISSUES))
        with patch.object(sd_db, "sync_shadow", wraps=sd_db.sync_shadow) as sync:
            code, _ = self.command_sync("--strict", "--max-requests", "4")
        self.assertEqual(0, code)
        self.assertEqual([{"tracker": name, "max_requests": 4, "alerts": True} for name in sd_db.TRACKERS],
                         [call.kwargs for call in sync.call_args_list])

    def synced(self, **fields):
        """A real `Synced`, so `report()` is the library's and not a stand-in."""
        from sd_db.shadow_sync import Synced

        defaults = {"ok": True, "reason": "", "written": 0, "truncated": [],
                    "window_start": "2026-09-06T10:00:00Z", "watermark_moved": True}
        return Synced(**{**defaults, **fields})

    def sync_returning(self, result, *options):
        """`result` is GitHub's answer. Every other tracker answers unconfigured,
        so the lines under test are one block and the counts below stay
        counts of one report rather than of one per tracker."""
        unconfigured = self.synced(ok=False, reason="JIRA_BASE_URL not set",
                                   watermark_moved=False, configured=False)

        def sync(connection, *, tracker, **_):
            return result if tracker == "github" else unconfigured

        with patch.object(sd_db, "sync_shadow", side_effect=sync):
            return self.command_sync(*options)

    def test_a_moved_cursor_says_moved_even_when_the_collect_failed(self):
        """sd:614. `ok` is the search's success; `watermark_moved` is the cursor's.

        Two nights of logs said the cursor was held when it had in fact moved,
        because one incomplete contribution observation made `ok` false while
        the search itself had advanced. Reading the cursor line off `ok` is
        what produced that, so it is read off the cursor.
        """
        code, output = self.sync_returning(
            self.synced(ok=False, reason="one observation incomplete",
                        watermark_moved=True), "--strict")
        self.assertIn("cursor moved", output)
        self.assertNotIn("cursor held", output)
        self.assertIn("one observation incomplete", output)
        self.assertEqual(1, code, output)

    def test_a_held_cursor_on_a_failed_collect_still_says_held(self):
        """CONTROL. The case the existing tests cover must not change."""
        code, output = self.sync_returning(
            self.synced(ok=False, reason="request budget spent",
                        watermark_moved=False), "--strict")
        self.assertIn("cursor held: request budget spent", output)
        self.assertNotIn("cursor moved", output)
        self.assertEqual(1, code, output)

    def test_a_held_cursor_on_a_good_collect_is_not_a_failure(self):
        """CONTROL. Complete coverage of an old window keeps the later cursor."""
        code, output = self.sync_returning(
            self.synced(watermark_moved=False), "--strict")
        self.assertIn("existing cursor retained", output)
        self.assertNotIn("cursor held", output)
        self.assertEqual(0, code, output)

    class Reporting:
        """A `Synced`-shaped result whose `report()` this test controls.

        NOT a convenience, and no longer a workaround either. It was written
        when CI pinned a commit predating `queued` and `incomplete`, so
        `Synced(queued=3)` raised `TypeError` there while passing on every
        local venv; the pin has since moved past #301 and that asymmetry is
        gone. The stub stays for the reason that outlives the pin: naming the
        library's newer fields would make this test assert the library's
        schema, and what is under test is the VERB's forwarding, which must
        hold whatever `report()` returns -- including a line the library
        learns to emit after this test was written.
        """

        def __init__(self, lines, *, ok=True, reason="", truncated=()):
            self.written, self.window_start = 0, "2026-09-06T10:00:00Z"
            self.watermark_moved, self.ok = True, ok
            self.reason, self.truncated = reason, list(truncated)
            self._lines = list(lines)

        def report(self):
            return ["shadow sync: 0 row(s), watermark moved", *self._lines]

    def report(self, result, *, strict=False):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = self.command.sd_shadow.report_sync(result, name="github", strict=strict)
        return code, output.getvalue()

    def test_the_backlog_and_the_incomplete_observations_reach_the_log(self):
        """sd:614. The verb printed neither, so a growing queue was invisible.

        The 213-deep backlog of 2026-09-12 showed only in the contribution-sync
        heartbeat; the nightly log said nothing.
        """
        code, output = self.report(self.Reporting([
            "shadow sync: contribution observation incomplete: item:42: rate limited",
            "shadow sync: contribution detail backlog: 3 queued",
        ]))
        self.assertIn("contribution detail backlog: 3 queued", output)
        self.assertIn("contribution observation incomplete: item:42: rate limited", output)
        self.assertEqual(0, code, output)

    def test_a_line_the_library_learns_to_emit_needs_no_edit_here(self):
        """The property, not the two lines that prompted it.

        A verb that named the fields it forwards would drop the next one in
        silence -- which is sd:602, in the file that just fixed sd:602.
        """
        _, output = self.report(self.Reporting(["shadow sync: something new: 4"]))
        self.assertIn("shadow sync[github]: something new: 4", output)
        self.assertNotIn("shadow sync[github]: shadow sync:", output)

    def test_the_library_line_the_verb_already_said_is_not_repeated(self):
        """CONTROL. Forwarding wholesale duplicates the truncation and reason."""
        _, output = self.report(
            self.Reporting(["shadow sync: truncated buckets: issues",
                            "shadow sync: request budget spent",
                            "shadow sync: contribution detail backlog: 3 queued"],
                           ok=False, reason="request budget spent",
                           truncated=["issues"]),
            strict=True)
        self.assertEqual(1, output.count("request budget spent"), output)
        self.assertNotIn("truncated buckets", output)
        self.assertIn("contribution detail backlog: 3 queued", output)

    def test_the_verb_does_not_say_the_same_thing_twice(self):
        """CONTROL. Forwarding the report wholesale would duplicate three lines."""
        _, output = self.sync_returning(
            self.synced(ok=False, reason="request budget spent",
                        truncated=["issues"], watermark_moved=False), "--strict")
        self.assertEqual(1, output.count("request budget spent"), output)
        self.assertEqual(1, len([line for line in output.splitlines()
                                 if "truncated" in line or "coverage is incomplete" in line]),
                         output)

    def test_saturated_single_second_window_fails_strict_and_holds_cursor(self):
        from sd_db.shadow_sync import read_watermark

        page = json.loads(json.dumps(TWO_OPEN_ISSUES))
        page["data"]["search"]["issueCount"] = 1001
        for node in page["data"]["search"]["nodes"]:
            node["updatedAt"] = "2026-09-06T10:00:00Z"
        self.environment(GH_SEARCH=json.dumps(page))
        code, output = self.command_sync(
            "--strict", "--since", "2026-09-06T10:00:00Z",
            "--until", "2026-09-06T10:00:00Z")
        self.assertEqual(1, code, output)
        self.assertIn("coverage is incomplete", output)
        self.assertIn("cursor held", output)
        self.assertIsNone(read_watermark(self.connection))
        self.assertEqual(2, len(self.shadow_rows()))

    def test_request_exhaustion_fails_strict_and_keeps_partial_rows(self):
        from sd_db.shadow_sync import read_watermark

        self.environment(GH_SEARCH=json.dumps(TWO_OPEN_ISSUES))
        code, output = self.command_sync("--strict", "--max-requests", "1")
        self.assertEqual(1, code, output)
        self.assertIn("cursor held", output)
        self.assertIsNone(read_watermark(self.connection))
        self.assertEqual(2, len(self.shadow_rows()))
        self.assertEqual(1, len([call for call in self.gh_calls() if "graphql" in call]))

    def test_time_exhaustion_fails_strict_without_moving_cursor(self):
        from sd_db.shadow_sync import read_watermark

        self.environment(GH_SEARCH=json.dumps(TWO_OPEN_ISSUES))
        code, output = self.command_sync("--strict", "--max-seconds", "0.000000001")
        self.assertEqual(1, code, output)
        self.assertIn("cursor held", output)
        self.assertIsNone(read_watermark(self.connection))
        self.assertEqual([], [call for call in self.gh_calls() if "graphql" in call])

    def test_complete_historical_window_retains_the_later_cursor(self):
        from sd_db.shadow_sync import read_watermark

        self.environment(GH_SEARCH=json.dumps(TWO_OPEN_ISSUES))
        code, _ = self.command_sync("--strict")
        self.assertEqual(0, code)
        previous = read_watermark(self.connection)
        self.environment(GH_SEARCH=json.dumps(HISTORICAL_ISSUES))
        code, output = self.command_sync(
            "--strict", "--since", "2026-09-06T10:00:00Z",
            "--until", "2026-09-06T11:00:00Z")
        self.assertEqual(0, code, output)
        self.assertIn("coverage completed", output)
        self.assertIn("existing cursor retained", output)
        self.assertNotIn("cursor moved", output)
        self.assertEqual(previous, read_watermark(self.connection))

    def test_complete_later_window_does_not_skip_an_uncovered_gap(self):
        from sd_db.shadow_sync import read_watermark

        page = json.loads(json.dumps(TWO_OPEN_ISSUES))
        for node in page["data"]["search"]["nodes"]:
            node["updatedAt"] = "2026-09-06T10:00:00Z"
        self.environment(GH_SEARCH=json.dumps(page))
        code, _ = self.command_sync(
            "--strict", "--since", "2026-09-06T10:00:00Z",
            "--until", "2026-09-06T10:00:00Z")
        self.assertEqual(0, code)
        previous = read_watermark(self.connection)
        for node in page["data"]["search"]["nodes"]:
            node["updatedAt"] = "2026-09-06T11:00:00Z"
        self.environment(GH_SEARCH=json.dumps(page))
        code, output = self.command_sync(
            "--strict", "--since", "2026-09-06T11:00:00Z",
            "--until", "2026-09-06T11:00:00Z")
        self.assertEqual(0, code, output)
        self.assertIn("existing cursor retained", output)
        self.assertEqual(previous, read_watermark(self.connection))


class TheModuleLoader(unittest.TestCase):
    """The same guard as `tests/test_sd_handoff_rows.py`, on this copy.

    Two files carry this helper and either one re-executing `sd_lib` is
    enough to split the module in two, so each carries its own check. This
    was the copy that actually produced the failure: it sorts after
    `test_sd_lib` and so replaced the module that file had already bound.
    """

    def test_a_module_already_imported_is_not_executed_again(self) -> None:
        self.assertIs(load("sd_lib"), sys.modules["sd_lib"])
        self.assertIs(load("sd_lib"), sd_lib)

    def test_it_still_executes_a_module_that_is_not_imported_yet(self) -> None:
        """The control: a guard returning early for everything would pass the
        test above while loading nothing at all."""

        name = "sd_lib_under_another_name"
        sys.modules.pop(name, None)
        self.addCleanup(sys.modules.pop, name, None)
        fresh = load(name, "sd_lib.py")
        self.assertIs(sys.modules[name], fresh)
        self.assertIsNot(fresh, sd_lib)
        self.assertTrue(callable(fresh.parse_frontmatter))


if __name__ == "__main__":
    unittest.main()
