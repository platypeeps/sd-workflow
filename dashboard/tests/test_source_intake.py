"""sd:5112: sources pasted or dropped on the research plugin's Sources tab land as ledger rows through the lane.

A research checkout with a bare origin stands in for `research/reading`; `sd` and `sd-ship` are stubs on PATH, and the
title fetch is the source review's `_fetch`, patched, so nothing leaves the machine. Each case checks the operator's
checkout is left as it was: its HEAD, its working tree and its ledger.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest.mock import patch

from sd_dashboard import pack_module, source_intake
from sd_dashboard.v2.pages import Upload
from sd_db import workflow, writes
from sd_db.testing import patience
from test_workflow_actions import BrowserSession

LEDGER = """# Source Registry

| Grade | Source | Read | Status |
| --- | --- | --- | --- |
| A | [The old spec](https://example.test/old) | 2026-10-01 | read in full |

## Corrections on record

None yet.
"""
IDS = """# Sources

| ID | Source | Reviewed | Grade |
| --- | --- | --- | --- |
| S1 | [One](https://example.test/one) | 2026-10-01 | A |
| S3 | [Three](https://example.test/three) | 2026-10-02 | B |
"""
SD_SHIP = """#!/bin/sh
printf '%s\\n' "$@" > "$FIXTURE_SHIP_ARGV"
[ -n "$FIXTURE_SHIP_FAIL" ] && { echo '{"ok": false, "error": "the hub did not answer"}'; exit 4; }
echo '{"ok": true}'
"""
TITLED = "Fetched https://example.test/spec: HTTP 200, text/html, 120 bytes.\nIts title: The Spec | v2.\n\nThe text.\n"


def git(directory, *args):
    return subprocess.run(["git", "-C", str(directory), *args], capture_output=True, text=True, check=True,
                          timeout=30).stdout.strip()


class SourceIntake(BrowserSession):
    #: An intake runs git steps of up to GIT_SECONDS each: a 5 s request timed out in recv_into at gate load 40
    #: while the server still worked (pack sd:6739).
    http_timeout = source_intake.GIT_SECONDS + 10

    def setUp(self):
        super().setUp()
        root = Path(self.tmp.name).resolve()
        self.root, self.home, bin_ = root, root / "home", root / "bin"
        for folder in (self.home, bin_):
            folder.mkdir()
        for name, text in (("sd", "#!/bin/sh\nexit 1\n"), ("sd-ship", SD_SHIP)):
            (bin_ / name).write_text(text)
            (bin_ / name).chmod(0o755)
        self.ship = root / "ship.argv"
        environment = patch.dict(os.environ, {
            "PATH": f"{bin_}{os.pathsep}{os.environ.get('PATH', '')}", "HOME": str(self.home),
            "REPO_ROOT": str(root / "repos"), "XDG_STATE_HOME": str(root / "state"), "XDG_CONFIG_HOME": str(root / "config"),
            "FIXTURE_SHIP_ARGV": str(self.ship),
            "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.test", "GIT_COMMITTER_NAME": "Fixture",
            "GIT_COMMITTER_EMAIL": "fixture@example.test", "GIT_CONFIG_GLOBAL": os.devnull})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("FIXTURE_SHIP_FAIL", None)
        fetch = patch("sd_dashboard.adversarial._fetch", return_value=TITLED)
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)
        # The research plugin's page declares the upload (sd:13594); the intake itself is core's.
        upload = Upload("/api/research/intake/file", source_intake.SUFFIXES, source_intake.STAGE_BYTES)
        self.enterContext(patch("sd_dashboard.v2.upload", lambda path: upload if path == upload.path else None))
        self.origin = root / "origin.git"
        git(root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.reading = root / "repos" / "research" / "reading"
        git(root, "clone", "-q", str(self.origin), str(self.reading))
        (self.reading / "research.conf.py").write_text("DOCS = []\n")
        self.publish(LEDGER)
        self.repo(str(self.reading))

    def publish(self, ledger, *extra):
        """Commit `ledger` (and `extra` (path, bytes) files) in the checkout and push it, as origin/main."""
        (self.reading / "10-sources").mkdir(exist_ok=True)
        (self.reading / "10-sources" / "registry.md").write_text(ledger)
        for path, data in extra:
            (self.reading / path).parent.mkdir(parents=True, exist_ok=True)
            (self.reading / path).write_bytes(data)
        git(self.reading, "add", "-A")
        git(self.reading, "commit", "-q", "-m", "ledger")
        git(self.reading, "push", "-q", "origin", "main")
        self.before = (git(self.reading, "rev-parse", "HEAD"), (self.reading / "10-sources" / "registry.md").read_text())

    def bulk_root(self) -> Path:
        """`sd.bulk_storage_root` as this machine's config holds it."""
        config = pack_module("sd_lib").machine_config_path()
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"config": {"sd": {"bulk_storage_root": str(self.root / "bulk")}}}))
        return self.root / "bulk"

    def assertCheckoutUntouched(self):
        self.assertEqual(git(self.reading, "status", "--porcelain"), "")
        self.assertEqual((git(self.reading, "rev-parse", "HEAD"), (self.reading / "10-sources" / "registry.md").read_text()),
                         self.before)
        self.assertEqual(git(self.reading, "branch", "--show-current"), "main")

    def assertNothingLeft(self):
        self.assertEqual(git(self.reading, "branch", "--list", "source-intake/*"), "")
        self.assertFalse(list((self.home / "worktrees").glob("*")) if (self.home / "worktrees").exists() else [])
        self.assertFalse(self.ship.exists())

    def intake(self, **payload):
        return self.post("/api/research/intake", {"target": "research/reading", **payload})

    def drop(self, name, data):
        request = urllib.request.Request(self.base + "/api/research/intake/file", data=data, method="POST", headers={
            "Content-Type": "application/octet-stream", "Origin": self.base, "Cookie": self.cookie,
            "X-SD-CSRF": self.csrf, "Sec-Fetch-Site": "same-origin", "X-SD-File-Name": urllib.parse.quote(name)})
        try:
            answer = urllib.request.urlopen(request, timeout=patience(self.http_timeout))
        except urllib.error.HTTPError as error:
            answer = error
        with answer:
            return answer.status, json.loads(answer.read())

    def added(self, answer):
        work = Path(answer["worktree"])
        return work, (work / "10-sources" / "registry.md").read_text().splitlines()

    def day(self, answer):
        stamp = answer["branch"].split("/")[1]
        return f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}"

    def test_a_pasted_url_is_a_grade_u_row_on_a_fresh_branch_and_enqueued(self):
        status, _, answer = self.intake(urls=["https://example.test/spec"])
        self.assertEqual(status, 200, answer)
        work, lines = self.added(answer)
        day = self.day(answer)
        self.assertIn(f"| U | [The Spec - v2](https://example.test/spec) | — | added {day}, not yet read |", lines)
        # The row is the table's: after its last row, before the next section.
        self.assertEqual(lines.index("## Corrections on record") - 2, lines.index(next(line for line in lines if "The Spec" in line)))
        self.assertTrue(work.is_relative_to(self.home / "worktrees"), work)
        self.assertEqual(git(work, "branch", "--show-current"), answer["branch"])
        self.assertEqual(git(work, "rev-parse", "HEAD^"), self.before[0])
        self.assertIn("Authored-with: script", git(work, "log", "-1", "--format=%B").splitlines())
        item = writes.item_by_external(self.connection, "task-ref", f"source-intake:{answer['branch'].split('/')[1]}")
        self.assertEqual(item["id"], answer["item"])
        self.assertEqual(item["repo"], str(self.reading))
        argv = self.ship.read_text().splitlines()
        self.assertEqual(argv[:4], ["-C", str(work), "lane", "enqueue"])
        self.assertEqual(argv[argv.index("--item") + 1], str(answer["item"]))
        # Lane enqueue refuses a title that is not a Conventional Commits header (pack sd:6059).
        self.assertRegex(argv[argv.index("--title") + 1], r"^docs\(sources\): add 1 source to research/reading$")
        self.assertIn("--deliver", argv)
        self.assertIn(f"sd:{answer['item']}", Path(argv[argv.index("--body-file") + 1]).read_text())
        self.assertTrue(answer["enqueued"])
        self.assertEqual(answer["added"], [{"kind": "url", "title": "The Spec - v2", "key": "https://example.test/spec"}])
        self.assertCheckoutUntouched()

    def test_a_long_title_still_passes_the_lane_line_check(self):
        """sd:11631: a 120-character title made a 139-character body line and a 101-character commit line, so
        `lane enqueue` refused every add. Title, commit and body now fit; the commit closes its item."""
        long = " ".join(["Benchmark"] * 12)[:120]
        self.fetch.return_value = TITLED.replace("The Spec | v2", long)
        status, _, answer = self.intake(urls=["https://example.test/spec"])
        self.assertEqual(status, 200, answer)
        argv = self.ship.read_text().splitlines()
        title = argv[argv.index("--title") + 1]
        self.assertEqual(title, "docs(sources): add 1 source to research/reading")
        message = git(Path(answer["worktree"]), "log", "-1", "--format=%B")
        self.assertEqual(message.splitlines()[0], title)
        self.assertIn(f"Closes: sd:{answer['item']}", message.splitlines())
        body = Path(argv[argv.index("--body-file") + 1]).read_text()
        for text in (message, body):
            self.assertEqual([line for line in text.splitlines() if len(line) > 72], [])
        self.assertIn("Benchmark", body)

    def test_a_failed_commit_after_the_filing_notes_the_item_and_leaves_nothing(self):
        """sd:11631: the item is filed before the commit its trailer names; a failed commit says so on it."""
        real = source_intake._git

        def failing(directory, *args):
            if args[:1] == ("commit",):
                raise workflow.WorkflowError("commit refused")
            return real(directory, *args)

        with patch("sd_dashboard.source_intake._git", side_effect=failing):
            status, _, answer = self.intake(urls=["https://example.test/spec"])
        self.assertEqual(status, 400, answer)
        filed = self.connection.execute("SELECT id FROM item WHERE external_id LIKE 'source-intake:%'").fetchone()
        notes = [note["body"] for note in workflow.item_state(self.connection, filed["id"])["notes"]
                 if note["kind"] == "comment"]
        self.assertTrue(any(note.startswith("Not committed:") for note in notes), notes)
        self.assertNothingLeft()
        self.assertCheckoutUntouched()

    def test_a_page_without_a_title_is_named_by_its_host_and_path(self):
        self.fetch.return_value = "Not fetched: URLError: refused. Whether the page is still there is not known.\n"
        status, _, answer = self.intake(urls=["https://example.test/docs/limits/"])
        self.assertEqual(status, 200, answer)
        self.assertIn("| U | [example.test/docs/limits](https://example.test/docs/limits/) |", "\n".join(self.added(answer)[1]))

    def test_an_id_column_takes_the_next_free_s_id(self):
        self.publish(IDS)
        status, _, answer = self.intake(urls=["https://example.test/a", "https://example.test/b"])
        self.assertEqual(status, 200, answer)
        lines, day = self.added(answer)[1], self.day(answer)
        # No Status or Note column: the notes go in the last free one.
        self.assertEqual(lines[-2:], [f"| S4 | [The Spec - v2](https://example.test/a) | added {day}, not yet read | U |",
                                      f"| S5 | [The Spec - v2](https://example.test/b) | added {day}, not yet read | U |"])
        self.assertEqual([one["key"] for one in answer["added"]], ["https://example.test/a", "https://example.test/b"])

    def test_a_small_dropped_file_is_committed_under_10_sources_files(self):
        status, staged = self.drop("Vendor note (draft).PDF", b"%PDF-1.4 small")
        self.assertEqual(status, 200, staged)
        self.assertEqual(staged["name"], "Vendor-note-draft.pdf")
        status, _, answer = self.intake(files=[staged])
        self.assertEqual(status, 200, answer)
        work, lines = self.added(answer)
        self.assertEqual((work / "10-sources" / "files" / "Vendor-note-draft.pdf").read_bytes(), b"%PDF-1.4 small")
        self.assertIn("| U | [Vendor-note-draft.pdf](files/Vendor-note-draft.pdf) | — |", "\n".join(lines))
        self.assertEqual(git(work, "show", "--name-only", "--format=", "HEAD").splitlines(),
                         ["10-sources/files/Vendor-note-draft.pdf", "10-sources/registry.md"])
        # The research plugin's page keys the row by the file it links, so the source review can name it.
        self.assertEqual(answer["added"][0]["key"], "file:10-sources/files/Vendor-note-draft.pdf")
        self.assertFalse(list((self.root / "state" / "system" / "source-intake" / "staged").iterdir()))
        self.assertCheckoutUntouched()

    def test_a_large_dropped_file_goes_under_the_bulk_root_and_the_row_links_it(self):
        bulk = self.bulk_root()
        with patch("sd_dashboard.source_intake.FILE_BYTES", 8):
            status, staged = self.drop("big.txt", b"more than eight bytes")
            status, _, answer = self.intake(files=[staged])
        self.assertEqual(status, 200, answer)
        work, lines = self.added(answer)
        stored = bulk / "reading" / "sources" / "big.txt"
        self.assertEqual(stored.read_bytes(), b"more than eight bytes")
        self.assertIn(f"| U | [big.txt]({stored}) | — |", "\n".join(lines))
        self.assertEqual(git(work, "show", "--name-only", "--format=", "HEAD").splitlines(), ["10-sources/registry.md"])
        self.assertTrue(answer["added"][0]["bulk"])

    def test_a_large_file_with_no_bulk_root_is_refused_and_nothing_is_left(self):
        with patch("sd_dashboard.source_intake.FILE_BYTES", 8):
            _, staged = self.drop("big.txt", b"more than eight bytes")
            status, _, answer = self.intake(files=[staged])
        self.assertEqual(status, 400, answer)
        self.assertIn("big.txt is over", answer["error"])
        self.assertNothingLeft()
        self.assertCheckoutUntouched()

    def test_a_failure_after_the_bulk_copy_and_commit_undoes_both(self):
        bulk = self.bulk_root()
        with patch("sd_dashboard.source_intake.FILE_BYTES", 8), \
                patch("sd_dashboard.server.capture_ref", side_effect=workflow.WorkflowError("the item was not filed")):
            _, staged = self.drop("big.txt", b"more than eight bytes")
            status, _, answer = self.intake(files=[staged], urls=["https://example.test/spec"])
        self.assertEqual(status, 400, answer)
        self.assertIn("the item was not filed", answer["error"])
        self.assertEqual(list((bulk / "reading" / "sources").iterdir()), [])
        self.assertNothingLeft()
        self.assertCheckoutUntouched()
        # The staged file stays, so the same drop can be added again.
        self.assertTrue((self.root / "state" / "system" / "source-intake" / "staged" / staged["sha256"]).is_file())

    def test_a_request_outwaits_the_git_bound(self):
        """pack sd:6739: a request that waits less than the git step it runs gives up first under load."""
        self.assertGreater(self.http_timeout, source_intake.GIT_SECONDS)

    def test_a_duplicate_url_or_file_is_refused_by_name_and_nothing_is_written(self):
        self.publish(LEDGER, ("10-sources/files/kept.md", b"# kept\n"))
        _, same = self.drop("again.md", b"# kept\n")
        for payload, said in (({"urls": ["https://example.test/old/"]}, "https://example.test/old/"),
                              ({"files": [same]}, "again.md (the same file as kept.md)"),
                              ({"urls": ["https://example.test/new", "https://example.test/new#top"]},
                               "https://example.test/new#top")):
            with self.subTest(payload=payload):
                status, _, answer = self.intake(**payload)
                self.assertEqual(status, 400, answer)
                self.assertIn("Not added, and nothing was written", answer["error"])
                self.assertIn(said, answer["error"])
                self.assertNothingLeft()
                self.assertCheckoutUntouched()
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM item WHERE external_id LIKE 'source-intake:%'")
                         .fetchone()[0], 0)

    def test_a_url_a_ledger_names_outside_its_tables_is_not_held(self):
        """sd:15370: any line with a pipe and a URL read as a row, so a URL only prose or a fence names was refused."""
        self.publish("Provenance: ours | [prose](https://example.test/prose)\n\n" + LEDGER +
                     "\nAlso | see [stray](https://example.test/stray)\n\n~~~~md\n~~~\n| Grade | Source |\n"
                     "| --- | --- |\n| A | [Fenced](https://example.test/fenced) |\n~~~~\n\n"
                     "Grade | Source\n--- | ---\nA | [Bare](https://example.test/bare)\n")
        status, _, answer = self.intake(urls=["https://example.test/old", "https://example.test/bare"])
        self.assertEqual(status, 400, answer)
        for held in ("old", "bare"):
            self.assertIn(f"https://example.test/{held} (already in 10-sources/registry.md)", answer["error"])
        status, _, answer = self.intake(urls=[f"https://example.test/{name}" for name in ("prose", "stray", "fenced")])
        self.assertEqual(status, 200, answer)
        self.assertEqual(len(answer["added"]), 3)

    def test_a_new_row_goes_under_the_ledger_not_a_fenced_example_of_one(self):
        """Review of build/sd-4731: the fenced example's URL was accepted, and its row written inside the example."""
        example = ("# How to add a row\n\n```md\n| Grade | Source |\n| --- | --- |\n"
                   "| A | [Example](https://example.test/example) |\n```\n\n")
        self.publish(example + LEDGER)
        status, _, answer = self.intake(urls=["https://example.test/example"])
        self.assertEqual(status, 200, answer)
        text = "\n".join(self.added(answer)[1])
        self.assertTrue(text.startswith(example), text)
        self.assertIn("| U | [The Spec - v2](https://example.test/example) | — |", text[len(example):])

    def test_sources_in_one_batch_that_repeat_each_other_are_refused_before_any_write(self):
        # Round 1 class: each source was checked against the checkout, not against the others in its batch.
        bulk = self.bulk_root()
        with patch("sd_dashboard.source_intake.FILE_BYTES", 8):
            first, second = self.drop("report?.txt", b"one"), self.drop("report!.txt", b"two")
            self.assertEqual((first[1]["name"], second[1]["name"]), ("report.txt", "report.txt"))
            cases = (
                ([first[1], second[1]], "report.txt (another file dropped with it is stored under that name)"),
                # A case-insensitive disk holds these as one file.
                ([self.drop("Notes.md", b"upper")[1], self.drop("notes.md", b"lower")[1]],
                 "notes.md (another file dropped with it is stored under that name)"),
                ([self.drop("same.md", b"same")[1], self.drop("same.md", b"same")[1]],
                 "same.md (the same file as same.md, dropped with it)"),
                # One copy would go to the checkout and one under the bulk root; the name is one in the ledger.
                ([self.drop("scan.pdf", b"small")[1], self.drop("scan!.pdf", b"over eight bytes")[1]],
                 "scan.pdf (another file dropped with it is stored under that name)"))
            for files, said in cases:
                with self.subTest(said=said):
                    status, _, answer = self.intake(files=files)
                    self.assertEqual(status, 400, answer)
                    self.assertIn(said, answer["error"])
                    self.assertNothingLeft()
                    self.assertCheckoutUntouched()
                    self.assertFalse((bulk / "reading" / "sources").exists() and
                                     list((bulk / "reading" / "sources").iterdir()))
                    for one in files:
                        self.assertTrue((self.root / "state" / "system" / "source-intake" / "staged" /
                                         one["sha256"]).is_file())

    def test_a_url_or_s_id_another_ledger_of_the_checkout_holds_is_taken(self):
        # The rows go in registry.md, but SOURCES.md is a ledger of the same checkout and the claim map reads both.
        self.publish(IDS, ("SOURCES.md", b"# Older\n\n| ID | Source | Note |\n| --- | --- | --- |\n"
                                         b"| S7 | [Elsewhere](https://example.test/elsewhere) | kept |\n"))
        status, _, answer = self.intake(urls=["https://example.test/elsewhere"])
        self.assertEqual(status, 400, answer)
        self.assertIn("https://example.test/elsewhere (already in SOURCES.md)", answer["error"])
        self.assertNothingLeft()
        status, _, answer = self.intake(urls=["https://example.test/a"])
        self.assertEqual(status, 200, answer)
        self.assertTrue(self.added(answer)[1][-1].startswith("| S8 | [The Spec - v2](https://example.test/a) |"),
                        self.added(answer)[1][-1])

    def test_an_upload_that_drips_is_stopped_at_its_whole_bound(self):
        # Round 2 class: each wait on the socket is bounded, so a drip never trips it; the upload as a whole is bounded.
        host, port = urllib.parse.urlsplit(self.base).hostname, urllib.parse.urlsplit(self.base).port
        with patch("sd_dashboard.source_intake.STAGE_SECONDS", 1, create=True), socket.create_connection((host, port), 10) as raw:
            raw.sendall((f"POST /api/research/intake/file HTTP/1.1\r\nHost: {host}:{port}\r\nOrigin: {self.base}\r\n"
                         f"Cookie: {self.cookie}\r\nX-SD-CSRF: {self.csrf}\r\nSec-Fetch-Site: same-origin\r\n"
                         f"Content-Type: application/octet-stream\r\nX-SD-File-Name: slow.txt\r\n"
                         f"Content-Length: 200\r\n\r\n").encode())
            started = time.monotonic()

            def drip():
                try:
                    for _ in range(200):
                        raw.sendall(b"x")
                        time.sleep(0.05)
                except OSError:
                    pass
            threading.Thread(target=drip, daemon=True).start()
            response = http.client.HTTPResponse(raw)
            response.begin()
            status, answer = response.status, response.read().decode()
            # The whole drip takes 10 s at the least; cut at 1 s, the rest is slack for a loaded gate (sd:6468).
            self.assertLess(time.monotonic() - started, 8, answer)
        self.assertEqual(status, 503, answer)
        self.assertIn("took longer than 1 s", answer)
        self.assertFalse(list((self.root / "state" / "system" / "source-intake" / "staged").glob("*")))

    def test_the_title_fetches_of_one_request_share_one_bound(self):
        asked = []

        def slow(url, seconds):
            asked.append(seconds)
            time.sleep(0.6)
            return TITLED

        self.fetch.side_effect = slow
        with patch("sd_dashboard.source_intake.TITLES_SECONDS", 1.5, create=True):
            status, _, answer = self.intake(urls=["https://example.test/a", "https://example.test/b/c"])
        self.assertEqual(status, 200, answer)
        self.assertEqual(len(asked), 1, asked)
        self.assertLessEqual(asked[0], 1.5)
        self.assertEqual([one["title"] for one in answer["added"]], ["The Spec - v2", "example.test/b/c"])

    def test_a_failed_enqueue_keeps_the_commit_and_notes_the_line_that_retries(self):
        os.environ["FIXTURE_SHIP_FAIL"] = "1"
        status, _, answer = self.intake(urls=["https://example.test/spec"])
        self.assertEqual(status, 200, answer)
        self.assertFalse(answer["enqueued"])
        self.assertIn("the hub did not answer", answer["error"])
        self.assertTrue(Path(answer["worktree"]).is_dir())
        notes = [note["body"] for note in workflow.item_state(self.connection, answer["item"])["notes"]
                 if note["kind"] == "comment"]
        self.assertEqual(len(notes), 1, notes)
        self.assertIn("lane enqueue --item", notes[0])
        self.assertCheckoutUntouched()

    def test_an_unregistered_checkout_another_suffix_or_shape_is_refused(self):
        status, answer = self.drop("tool.exe", b"MZ")
        self.assertEqual(status, 400, answer)
        self.assertIn("tool.exe is not one of", answer["error"])
        self.connection.execute("DELETE FROM repo WHERE path = ?", (str(self.reading),))
        self.connection.commit()
        for payload, said in (({"urls": ["https://example.test/x"]}, "research/reading is not a registered repository"),
                              ({"urls": ["ftp://example.test/x"]}, "is not an http or https address"),
                              ({"urls": []}, "Paste a URL or drop a file"),
                              ({"urls": ["https://example.test/x"], "grade": "A"}, "and nothing else")):
            with self.subTest(payload=payload):
                status, _, answer = self.intake(**payload)
                self.assertEqual(status, 400, answer)
                self.assertIn(said, answer["error"])
        self.assertNothingLeft()

    def test_no_target_means_the_reading_checkout(self):
        status, _, answer = self.post("/api/research/intake", {"urls": ["https://example.test/spec"]})
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer["repo"], str(self.reading))


BUILT = "docs/dashboard/deck.pptx"


def checkout(root, key):
    """A research checkout under `root`, as the two download routes find one."""
    repo = root / key
    repo.mkdir(parents=True)
    (repo / "research.conf.py").write_text("DOCS = []\n", encoding="utf-8")
    return repo


class TheDownload(BrowserSession):
    """`/research/deck/<key>`: the built deck as an attachment, for a page's session only, from a served checkout only."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"REPO_ROOT": str(self.root)}))
        super().setUp()
        repo = checkout(self.root, "research/alpha")
        (repo / "docs" / "dashboard").mkdir(parents=True)
        (repo / BUILT).write_bytes(b"pptx")

    def test_the_built_deck_downloads_with_a_session(self):
        status, headers, body = self.request("/research/deck/research/alpha", headers={"Cookie": self.cookie})
        self.assertEqual((status, body), (200, "pptx"))
        self.assertEqual(headers["Content-Type"], "application/vnd.openxmlformats-officedocument.presentationml.presentation")
        self.assertEqual(headers["Content-Disposition"], 'attachment; filename="research-alpha-deck.pptx"')

    def test_no_session_no_deck_and_no_checkout_are_refused(self):
        self.assertEqual(self.request("/research/deck/research/alpha")[0], 403)
        linked = checkout(self.root, "research/beta") / BUILT
        linked.parent.mkdir(parents=True)
        (self.root / "outside.pptx").write_bytes(b"outside")
        linked.symlink_to(self.root / "outside.pptx")
        for path in ("/research/deck/research/beta", "/research/deck/research/gone", "/research/deck/..%2Fetc"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path, headers={"Cookie": self.cookie})[0], 404)


class TheStoredSource(BrowserSession):
    """`/research/source/<key>?file=`: a ledger row's stored file, from the checkout or `<bulk>/<checkout>/`, nowhere
    else (sd:11630). A stored HTML page is someone else's markup, so it runs sandboxed."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.bulk = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, {"REPO_ROOT": str(self.root)}))
        self.enterContext(patch("sd_dashboard.source_intake._bulk_root", return_value=self.bulk))
        super().setUp()
        repo = checkout(self.root, "research/alpha")
        (repo / "10-sources" / "files").mkdir(parents=True)
        (repo / "10-sources" / "files" / "note x&y.pdf").write_bytes(b"%PDF-1.4 note")
        (repo / "10-sources" / "files" / "page.html").write_text("<script>alert(1)</script>", encoding="utf-8")
        (repo / "10-sources" / "files" / "tool.sh").write_text("echo", encoding="utf-8")
        (repo / "10-sources" / "files" / "out.pdf").symlink_to(self.root / "outside.pdf")
        (self.root / "outside.pdf").write_bytes(b"%PDF outside")
        (self.bulk / "alpha" / "sources").mkdir(parents=True)
        (self.bulk / "alpha" / "sources" / "big.pdf").write_bytes(b"%PDF-1.4 big")
        (self.bulk / "other.pdf").write_bytes(b"%PDF other")

    def get(self, key, file, cookie=True):
        return self.request(f"/research/source/{key}?file={urllib.parse.quote(file, safe='')}",
                            headers={"Cookie": self.cookie} if cookie else None)

    def test_a_checkout_file_and_a_bulk_file_open_inline(self):
        status, headers, body = self.get("research/alpha", "10-sources/files/note x&y.pdf")
        self.assertEqual((status, body, headers["Content-Type"]), (200, "%PDF-1.4 note", "application/pdf"))
        self.assertNotIn("attachment", headers.get("Content-Disposition") or "")
        status, _, body = self.get("research/alpha", str(self.bulk / "alpha" / "sources" / "big.pdf"))
        self.assertEqual((status, body), (200, "%PDF-1.4 big"))

    def test_a_config_that_does_not_read_is_a_503_with_its_reason(self):
        with patch("sd_dashboard.source_intake._bulk_root", side_effect=ValueError("config.json is not valid JSON")):
            status, _, body = self.get("research/alpha", str(self.bulk / "alpha" / "sources" / "big.pdf"))
        self.assertEqual(status, 503)
        self.assertIn("config.json is not valid JSON", body)

    def test_a_stored_page_runs_sandboxed(self):
        status, headers, _ = self.get("research/alpha", "10-sources/files/page.html")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Security-Policy"].startswith("sandbox; default-src 'none'"))

    def test_no_session_and_every_path_outside_the_two_roots_are_refused(self):
        self.assertEqual(self.get("research/alpha", "10-sources/files/note x&y.pdf", cookie=False)[0], 403)
        for key, file in (("research/alpha", "../../outside.pdf"), ("research/alpha", str(self.root / "outside.pdf")),
                          ("research/alpha", str(self.bulk / "other.pdf")), ("research/alpha", "10-sources/files/out.pdf"),
                          ("research/alpha", "10-sources/files/tool.sh"), ("research/alpha", "10-sources/files/gone.pdf"),
                          ("research/alpha", ""), ("research/gone", "10-sources/files/note x&y.pdf"),
                          ("research/alpha", "research.conf.py")):
            with self.subTest(file=file, key=key):
                self.assertEqual(self.get(key, file)[0], 404)
